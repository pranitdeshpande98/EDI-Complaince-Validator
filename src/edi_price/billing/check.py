"""Pre-invoice billing check (A4): flag lines SAP is about to bill above the customer's price.

SAP writes a billing-ready export at :45; the billing job runs at :00. For each line about to be billed the
check compares SAP's billed net price with the customer's net price from their raw EDI, and scores the
deduction risk with plain rules:

    expected deduction ($) = variance ($) x customer deduction rate x block factor

- variance: (billed net price - customer net price) x billed quantity, only when SAP bills above the customer
- customer deduction rate: the share of this customer's earlier over-billed lines that were deducted, smoothed
  toward a prior, using only deductions dated before this billing run (no future data)
- block factor: lines that went through the price block and were released by Sales are deducted less often;
  learned from the same history (no fixed number), 1.0 until there is enough history

Every over-billed line is flagged (the score ranks them; it does not hide any). Lines billed below the Excel
price are reported separately as price not collected. Code does all the arithmetic; no LLM is involved.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from edi_price.ingest.sap_exports import ARDeduction, BillingLine, read_ar_deductions, read_billing
from edi_price.pipeline.early_warning import LineResult, Pipeline

CENT = Decimal("0.01")
DEDUCTION_LAG_DAYS = 45            # an invoice older than this has had its chance to be deducted
PRIOR_RATE, PRIOR_WEIGHT = 0.5, 4  # smoothing toward 50% with the weight of 4 invoices
MIN_HISTORY_FOR_FACTOR = 30        # blocked/unblocked lines needed before the block factor is learned


def money(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class BillingFlag:
    """One line the reviewer should look at before the :00 billing job."""
    customer_id: str
    customer_po: str
    po_version: int | None
    line_no: int
    sales_order: str
    item: str
    material: str | None
    kind: str                               # OVERBILLED | UNDERBILLED | CANNOT_COMPARE
    billed_net_price: Decimal
    customer_net: Decimal | None
    expected_net: Decimal | None
    billed_qty: Decimal
    variance_usd: Decimal                   # money at risk (over) or not collected (under)
    customer_rate: float | None = None
    block_factor: float | None = None
    rule_score_usd: Decimal | None = None   # expected deduction in dollars
    priority: str = "NORMAL"                # HIGH when the score reaches the review amount
    was_blocked: bool = False
    deadline: datetime | None = None        # the billing job this check must beat
    case_action: str = "NEW_CASE"           # MOVE_TO_BILLING_STAGE | FOLLOW_UP | NEW_CASE
    features: dict = field(default_factory=dict)

    @property
    def key(self) -> tuple:
        return (self.customer_id, self.customer_po, self.sales_order, self.item)


@dataclass
class _History:
    """What the check has seen so far: flagged over-billed lines and the deductions that followed."""
    flagged: list[tuple[date, str, bool, tuple]] = field(default_factory=list)   # invoice date, cust, blocked, key
    deducted: dict[tuple, date] = field(default_factory=dict)                   # key -> deduction date

    def rates(self, as_of: date) -> tuple[dict[str, float], float]:
        """Customer deduction rates and the block factor, from invoices old enough to have been deducted."""
        cutoff = as_of - timedelta(days=DEDUCTION_LAG_DAYS)
        n, d = defaultdict(int), defaultdict(int)
        by_block = {True: [0, 0], False: [0, 0]}
        for inv, cust, blocked, key in self.flagged:
            seen = self.deducted.get(key)
            was_deducted = seen is not None and seen < as_of
            if inv <= cutoff or was_deducted:
                n[cust] += 1
                d[cust] += was_deducted
                by_block[blocked][0] += 1
                by_block[blocked][1] += was_deducted
        rates = {c: (d[c] + PRIOR_RATE * PRIOR_WEIGHT) / (n[c] + PRIOR_WEIGHT) for c in n}
        (nb, db), (nu, du) = by_block[True], by_block[False]
        factor = 1.0
        if nb >= MIN_HISTORY_FOR_FACTOR and nu >= MIN_HISTORY_FOR_FACTOR and du:
            factor = min(1.0, ((db + 1) / (nb + 2)) / ((du + 1) / (nu + 2)))
        return rates, factor


class BillingChecker:
    """Runs over billing-ready exports in time order, like the hourly job would."""

    def __init__(self, pipeline: Pipeline, early: list[LineResult] | None = None,
                 review_amount_usd: Decimal = Decimal("250"),
                 open_cases: set[tuple] | None = None, closed_cases: set[tuple] | None = None):
        self.pipe = pipeline
        self.review_amount = review_amount_usd
        self.open_cases = open_cases or set()          # (customer_id, po_number, po_version)
        self.closed_cases = closed_cases or set()
        self.history = _History()
        self.ar: list[ARDeduction] = []
        ar_dir = pipeline.data / "inbox" / "sap_exports"
        for f in sorted(ar_dir.glob("ar_deductions_*.csv")):
            self.ar.extend(read_ar_deductions(f))
        self._ar_by_key = {(a.customer_id, a.customer_po, a.sales_order, a.item): a for a in self.ar}
        self._lines: dict[tuple, LineResult] = {}
        for r in (early if early is not None else pipeline.run()["early"]):
            self._lines[r.key] = r
        self._latest: dict[tuple, int] = {}
        for (cid, po, v) in pipeline.by_key:
            self._latest[(cid, po)] = max(v, self._latest.get((cid, po), 0))

    def files(self) -> list[Path]:
        return sorted((self.pipe.data / "inbox" / "sap_exports").glob("billing_ready_*.csv"))

    def run_all(self) -> list[BillingFlag]:
        out: list[BillingFlag] = []
        for f in self.files():
            out.extend(self.check_file(f))
        return out

    def check_file(self, path: Path) -> list[BillingFlag]:
        stamp = datetime.strptime(path.stem.split("_", 2)[2], "%Y%m%d_%H%M")
        deadline = (stamp + timedelta(hours=1)).replace(minute=0)    # export at :45, billing job at the next :00
        as_of = stamp.date()
        self._observe_deductions(as_of)
        rates, factor = self.history.rates(as_of)
        out = []
        for b in read_billing(path):
            flag = self.check_line(b, rates, factor, deadline)
            if flag is None:
                continue
            out.append(flag)
            if flag.kind == "OVERBILLED":
                self.history.flagged.append((b.goods_issue_date + timedelta(days=1), b.sold_to, b.was_blocked,
                                             flag.key))
        return out

    def _observe_deductions(self, as_of: date) -> None:
        for key, a in self._ar_by_key.items():
            if a.deduction_date < as_of and key not in self.history.deducted:
                self.history.deducted[key] = a.deduction_date

    def check_line(self, b: BillingLine, rates: dict[str, float], factor: float,
                   deadline: datetime | None) -> BillingFlag | None:
        version = self._latest.get((b.sold_to, b.customer_po))
        line_no = int(b.item) // 10
        res = self._lines.get((b.sold_to, b.customer_po, version, line_no)) if version else None
        base = dict(customer_id=b.sold_to, customer_po=b.customer_po, po_version=version, line_no=line_no,
                    sales_order=b.sales_order, item=b.item, material=res.material if res else None,
                    billed_net_price=b.billed_net_price, billed_qty=b.billed_qty, was_blocked=b.was_blocked,
                    deadline=deadline, case_action=self._case_action(b.sold_to, b.customer_po, version))
        if res is None or res.customer_net is None:
            # no EDI line or no customer price (partner sends none, or the line escalated): a person decides
            if res is not None and res.escalate is None and res.customer_net is None and not res.flagged:
                return None                     # e.g. PRICE_NOT_SENT lines that were never in question
            return BillingFlag(**base, kind="CANNOT_COMPARE", customer_net=None,
                               expected_net=res.expected_net if res else None, variance_usd=Decimal("0"))
        over = b.billed_net_price - res.customer_net
        if over > CENT:
            variance = money(over * b.billed_qty)
            rate = rates.get(b.sold_to, PRIOR_RATE)
            has_history = b.sold_to in rates
            f = factor if b.was_blocked else 1.0
            score = money(variance * Decimal(str(round(rate * f, 4))))
            return BillingFlag(**base, kind="OVERBILLED", customer_net=res.customer_net,
                               expected_net=res.expected_net, variance_usd=variance, customer_rate=round(rate, 4),
                               block_factor=round(f, 4), rule_score_usd=score,
                               priority="HIGH" if score >= self.review_amount else "NORMAL",
                               features={**_features(b, res, variance, rate), "has_history": has_history})
        if res.expected_net is not None and res.expected_net - b.billed_net_price > CENT:
            return BillingFlag(**base, kind="UNDERBILLED", customer_net=res.customer_net,
                               expected_net=res.expected_net,
                               variance_usd=money((res.expected_net - b.billed_net_price) * b.billed_qty))
        return None

    def _case_action(self, cid: str, po: str, version: int | None) -> str:
        key = (cid, po, version)
        if key in self.open_cases:
            return "MOVE_TO_BILLING_STAGE"     # same case, next stage
        if key in self.closed_cases:
            return "FOLLOW_UP"                 # linked follow-up; the closed decision stays unchanged
        return "NEW_CASE"


def _features(b: BillingLine, res: LineResult, variance: Decimal, rate: float) -> dict:
    """Inputs for the ML model shown beside the rule score."""
    pct = float((b.billed_net_price - res.customer_net) / b.billed_net_price) if b.billed_net_price else 0.0
    return {"variance_usd": float(variance), "variance_pct": round(pct, 4), "customer_rate": rate,
            "was_blocked": int(b.was_blocked), "billed_qty": float(b.billed_qty),
            "billed_value_usd": float(b.billed_net_value)}
