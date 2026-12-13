"""Purchase orders and labeled mismatch scenarios.

Each mismatch is created from a SCENARIO (what the customer or the Cleo map did wrong); the label
records that scenario. Labels are never derived by re-running a calculator on the output.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from synthgen.core import CENT, RECOMMENDED_ACTION, GenConfig, daterange, money
from synthgen.master import Master
from synthgen.pricing import PriceBook, Segment, net_and_waterfall

ALLOWANCE_CODES = ("C310", "A260", "D240")


@dataclass
class Line:
    line_no: int
    material: str
    qty: int
    truth: Segment | None
    expected_net: Decimal | None = None
    expected_wf: dict | None = None
    sap_seg: Segment | None = None
    sap_net: Decimal | None = None
    # what the customer sends
    uom_sent: str = "CA"
    unit_price_sent: Decimal | None = None
    allowances_sent: list[tuple[str, Decimal]] = field(default_factory=list)   # (condition, rate per CA)
    customer_net: Decimal | None = None
    # what the Cleo map produces
    map_defect: str | None = None          # DROP_ALLOWANCE | UOM_CONVERSION
    idoc_price: Decimal | None = None
    idoc_uom: str = "CS"
    # scenario
    categories: list[str] = field(default_factory=list)
    subtype: str | None = None
    evidence: list[str] = field(default_factory=list)
    near_miss: bool = False
    escalate: str | None = None            # NO_PRICE_ROW
    blocked: bool = False


@dataclass
class PO:
    po_number: str
    version: int
    customer_id: str
    ship_to_id: str
    pickup: bool
    po_date: date
    received_at: datetime
    order_created_at: datetime
    requested_ship_date: date
    lines: list[Line]
    sales_order: str | None = None
    unknown_ship_to_duns: str | None = None   # escalation: DUNS not in EDPAR
    file_name: str = ""
    duplicate_of: str | None = None

    @property
    def escalate(self) -> str | None:
        if self.unknown_ship_to_duns:
            return "UNKNOWN_PARTY"
        return "NO_PRICE_ROW" if any(ln.escalate for ln in self.lines) else None


class ScenarioBuilder:
    def __init__(self, cfg: GenConfig, master: Master, book: PriceBook, rng: random.Random):
        self.cfg, self.m, self.book, self.rng = cfg, master, book, rng
        self.pos: list[PO] = []
        self._so = 3000000000
        self._po_seq: dict[str, int] = {}

    # ------------------------------------------------------------------ POs
    def _po_number(self, pid: str) -> str:
        n = self._po_seq.get(pid, 0) + 1
        self._po_seq[pid] = n
        prefix = {"northstar": "NS", "loneprairie": "LP", "gulfcoast": "GC", "redriver": "RR",
                  "hillcountry": "HC"}.get(pid)
        if prefix:
            return f"{prefix}{700000 + n}"
        return str({"bayou": 4500000000, "metrofs": 4600000000, "summit": 4700000000}.get(pid, 4800000000) + n)

    def generate_pos(self) -> None:
        rng, m = self.rng, self.m
        cust_ids = sorted(m.customers)
        weights = [len(m.customers[c].ship_tos) for c in cust_ids]
        for d in daterange(self.cfg.start, self.cfg.end):
            n = rng.randint(int(self.cfg.pos_per_day * 0.8), int(self.cfg.pos_per_day * 1.2))
            for _ in range(n):
                cid = rng.choices(cust_ids, weights)[0]
                cust = m.customers[cid]
                st = rng.choice(cust.ship_tos)
                pickup = cust.pickup_program and st.pickup_capable and rng.random() < 0.5
                received = datetime(d.year, d.month, d.day, rng.randint(12, 22), rng.randint(0, 59))
                mats = rng.sample(cust.assortment, rng.randint(3, 8))
                lines = []
                for i, mat in enumerate(mats, start=1):
                    lines.append(Line(i, mat, rng.randint(5, 120), self.book.truth(cid, st.ship_to_id, mat, d)))
                po = PO(self._po_number(cust.partner_id), 1, cid, st.ship_to_id, pickup, d, received,
                        received + timedelta(minutes=rng.randint(2, 10)), d + timedelta(days=rng.randint(3, 7)),
                        lines)
                if rng.random() < self.cfg.escalation_po_rate:
                    if rng.random() < 0.5:
                        po.unknown_ship_to_duns = "0" + "".join(str(rng.randint(0, 9)) for _ in range(8))
                    else:
                        outside = sorted(set(m.materials) - set(cust.assortment))
                        bad = Line(len(lines) + 1, rng.choice(outside), rng.randint(5, 60), None)
                        bad.escalate = "NO_PRICE_ROW"
                        lines.append(bad)
                self.pos.append(po)

    # ------------------------------------------------------------- pricing
    def price_lines(self) -> None:
        for po in self.pos:
            for ln in po.lines:
                if ln.truth is not None:
                    ln.expected_net, ln.expected_wf = net_and_waterfall(ln.truth.conditions, po.pickup)
                    ln.sap_seg = self.book.known(po.customer_id, po.ship_to_id, ln.material, po.po_date,
                                                 po.order_created_at.date())
                    ln.sap_net = net_and_waterfall(ln.sap_seg.conditions, po.pickup)[0] if ln.sap_seg else None

    # --------------------------------------------------------- eligibility
    def _expired_window(self, po: PO, ln: Line):
        for ev in self.book.events:
            if ev.kind in ("C310", "A260") and ev.applies(po.customer_id) and ln.material in ev.amounts:
                if ev.valid_to and timedelta(days=1) <= po.po_date - ev.valid_to <= timedelta(days=21):
                    return ev
        return None

    def _eligible(self, cat: str, po: PO, ln: Line) -> bool:
        c = ln.truth.conditions
        pack = self.m.materials[ln.material].pack
        if cat == "UOM_MISMATCH" or cat == "MAPPING_ERROR_OTHER" or cat == "CUSTOMER_ERROR":
            return pack > 1
        if cat == "MISSING_TARIFF":
            return c["ZOKT"] > 0
        if cat == "EXPIRED_OR_MISSING_ALLOWANCE":
            return (c["C310"] + c["A260"] == 0 and self._expired_window(po, ln) is not None) or c["C310"] > 0
        if cat == "ALLOWANCE_APPLICABILITY":
            return bool(self.m.customers[po.customer_id].f340) and not po.pickup
        if cat == "ALLOWANCE_DROPPED_IN_MAPPING":
            return any(c[k] > 0 for k in ALLOWANCE_CODES)
        if cat == "ROUNDING":
            each = (ln.expected_net / pack).quantize(CENT, rounding=ROUND_HALF_UP)
            return abs(each * pack - ln.expected_net) > self.cfg.tolerance
        if cat == "PRICE_MAINTAINED_AFTER_ORDER":
            return self._late_window(po, ln)
        raise ValueError(cat)

    def _late_window(self, po: PO, ln: Line) -> bool:
        t = ln.truth
        return bool(t.late and ln.sap_seg is not None and ln.sap_seg is not t
                    and po.order_created_at.date() < t.maintained_on and ln.sap_net != ln.expected_net)

    # ---------------------------------------------------------- allocation
    def allocate(self) -> None:
        rng, cfg = self.rng, self.cfg
        normal = [(po, ln) for po in self.pos if po.unknown_ship_to_duns is None
                  for ln in po.lines if ln.truth is not None and ln.sap_seg is not None]
        n_mis = round(cfg.mismatch_rate * len(normal))
        # Late-maintained prices: every order in the window carries the customer's old price.
        late = [(po, ln) for po, ln in normal if self._late_window(po, ln)]
        for _, ln in late:
            ln.categories = ["PRICE_MAINTAINED_AFTER_ORDER"]
        taken = {id(ln) for _, ln in late}
        others = {k: v for k, v in cfg.mix.items() if k != "PRICE_MAINTAINED_AFTER_ORDER"}
        remaining = max(0, n_mis - len(late))
        total_w = sum(others.values())
        targets = {k: round(remaining * w / total_w) for k, w in others.items()}
        pools = {k: [(po, ln) for po, ln in normal if id(ln) not in taken and self._eligible(k, po, ln)]
                 for k in targets}
        for cat in sorted(targets, key=lambda k: len(pools[k]) / max(1, targets[k])):
            pool = [x for x in pools[cat] if id(x[1]) not in taken]
            for _po, ln in rng.sample(pool, min(targets[cat], len(pool))):
                ln.categories = [cat]
                taken.add(id(ln))
        # second causes (multi-cause share)
        n_multi = round(cfg.multi_cause_share * n_mis)
        cands = [ln for po, ln in normal if ln.categories in (["MISSING_TARIFF"], ["EXPIRED_OR_MISSING_ALLOWANCE"])]
        rng.shuffle(cands)
        added = 0
        for ln in cands:
            if added >= n_multi:
                break
            if ln.categories == ["MISSING_TARIFF"]:
                ln.categories.append("UOM_MISMATCH")
                added += 1
            elif ln.truth.conditions["ZOKT"] > 0:
                ln.categories.append("MISSING_TARIFF")
                added += 1
        for _po, ln in normal:
            if not ln.categories and rng.random() < cfg.near_miss_rate:
                ln.near_miss = True

    # ------------------------------------------------- customer + Cleo side
    def apply(self) -> None:
        for po in self.pos:
            pid = self.m.customers[po.customer_id].partner_id
            for ln in po.lines:
                self._customer_side(po, pid, ln)
                self._cleo_map(ln)
                self._sap_block(ln)
            po.sales_order = None if po.unknown_ship_to_duns else self._next_so()

    def _next_so(self) -> str:
        self._so += 1
        return str(self._so)

    def _customer_side(self, po: PO, pid: str, ln: Line) -> None:
        rng = self.rng
        if ln.truth is None:                         # unpriced material: customer guesses a price
            ln.unit_price_sent = money(self.m.materials[ln.material].base_price * Decimal("1.02"))
            ln.customer_net = ln.unit_price_sent
            return
        net, c = ln.expected_net, ln.truth.conditions
        pack = self.m.materials[ln.material].pack
        ln.unit_price_sent, ln.customer_net = net, net
        cats = ln.categories
        primary = cats[0] if cats else None
        price = net
        if primary == "MISSING_TARIFF":
            price = net - c["ZOKT"]
            ln.evidence = [self._tariff_doc(ln)]
        elif primary == "EXPIRED_OR_MISSING_ALLOWANCE":
            ev = self._expired_window(po, ln) if c["C310"] + c["A260"] == 0 else None
            if ev is not None:
                price = net - ev.amounts[ln.material]
                ln.subtype, ln.evidence = f"EXPIRED_{ev.kind}", [ev.key]
            else:
                price = net + c["C310"]
                ln.subtype, ln.evidence = "C310_NOT_TAKEN", [self._active_deal(po, ln, "C310")]
        elif primary == "ALLOWANCE_APPLICABILITY":
            f340 = self.m.customers[po.customer_id].f340
            ln.allowances_sent = [("F340", f340)]
            price = net - f340
            ln.subtype, ln.evidence = "PICKUP_ALLOWANCE_ON_DELIVERED", [f"AGR-{po.customer_id}"]
        elif primary == "ALLOWANCE_DROPPED_IN_MAPPING":
            code = next(k for k in ALLOWANCE_CODES if c[k] > 0)
            ln.allowances_sent = [(code, c[code])]
            ln.unit_price_sent = net + c[code]          # gross price + allowance line: customer is right
            ln.customer_net = net
            ln.map_defect = "DROP_ALLOWANCE"
            ln.subtype = f"DROPPED_{code}"
            ln.evidence = [f"GUIDE-{pid}-{po.customer_id}"] + (
                [self._active_deal(po, ln, code)] if code in ("C310", "A260") else [f"AGR-{po.customer_id}"])
            return
        elif primary == "MAPPING_ERROR_OTHER":
            ln.map_defect = "UOM_CONVERSION"
            ln.subtype = "CA_TREATED_AS_EACH_IN_MAP"
            ln.evidence = [f"GUIDE-{pid}-{po.customer_id}"]
            return
        elif primary == "ROUNDING":
            each = (net / pack).quantize(CENT, rounding=ROUND_HALF_UP)
            price = each * pack
            ln.subtype, ln.evidence = "EACH_PRICE_ROUNDED", ["DOC-POLICY"]
        elif primary == "PRICE_MAINTAINED_AFTER_ORDER":
            price = ln.sap_net
            ln.evidence = [ln.truth.event_key]
        elif primary == "CUSTOMER_ERROR":
            other = [s for s in self.m.customers[po.customer_id].ship_tos if s.ship_to_id != po.ship_to_id]
            alt = None
            if other and rng.random() < 0.3:
                s = rng.choice(other)
                seg = self.book.truth(po.customer_id, s.ship_to_id, ln.material, po.po_date)
                if seg is not None:
                    alt = net_and_waterfall(seg.conditions, po.pickup)[0]
            if alt is not None and abs(alt - net) > Decimal("0.05"):
                price, ln.subtype = alt, "WRONG_SHIP_TO_PRICE"
                changed = any(e.kind == "FREIGHT" and po.customer_id in (e.customers or [])
                              and e.valid_from <= po.po_date for e in self.book.events)
                ln.evidence = [f"DOC-FREIGHT-{po.customer_id}"] + (
                    [f"DOC-FREIGHT-CHANGE-{po.customer_id}"] if changed else [])
            else:
                lookalikes = {net + v for v in c.values()} | {net - v for v in c.values()}
                while True:
                    factor = Decimal(str(round(rng.choice([-1, 1]) * rng.uniform(0.03, 0.15), 3)))
                    price = money(net * (1 + factor))
                    if all(abs(price - x) > CENT for x in lookalikes):
                        break
                ln.subtype = "WRONG_PRICE"
                ln.evidence = [f"AGR-{po.customer_id}"]
        if "MISSING_TARIFF" in cats[1:]:
            if price - c["ZOKT"] == net:              # causes would cancel out: keep a single cause
                cats.remove("MISSING_TARIFF")
            else:
                price -= c["ZOKT"]
                ln.evidence.append(self._tariff_doc(ln))
        price = money(price)
        ln.customer_net = price
        if ln.allowances_sent:                       # customer sends gross + allowance line
            ln.unit_price_sent = price + sum(r for _, r in ln.allowances_sent)
        else:
            ln.unit_price_sent = price
        if "UOM_MISMATCH" in cats:                   # priced per each but sent with the case UOM
            each = (price / pack).quantize(CENT, rounding=ROUND_HALF_UP)
            ln.unit_price_sent, ln.customer_net = each, each
            if primary == "UOM_MISMATCH":
                ln.subtype, ln.evidence = "EACH_PRICE_ON_CASE_UOM", [f"AGR-{po.customer_id}"]
            else:
                ln.evidence.append(f"AGR-{po.customer_id}")
        if ln.near_miss:
            ln.unit_price_sent = ln.customer_net = net + self.rng.choice([-CENT, CENT])

    def _tariff_doc(self, ln: Line) -> str:
        evs = [e for e in self.book.events if e.kind == "TARIFF" and ln.material in e.amounts
               and e.valid_from <= ln.truth.valid_from]
        return max(evs, key=lambda e: e.valid_from).key

    def _active_deal(self, po: PO, ln: Line, code: str) -> str:
        for ev in self.book.events:
            if (ev.kind == code and ev.applies(po.customer_id) and ln.material in ev.amounts
                    and ev.valid_from <= po.po_date <= ev.valid_to):
                return ev.key
        return f"AGR-{po.customer_id}"

    def _cleo_map(self, ln: Line) -> None:
        pack = self.m.materials[ln.material].pack
        allowances = Decimal("0") if ln.map_defect == "DROP_ALLOWANCE" else sum(
            (r for _, r in ln.allowances_sent), Decimal("0"))
        price = ln.unit_price_sent - allowances
        if ln.map_defect == "UOM_CONVERSION":
            price, ln.idoc_uom = (price / pack).quantize(CENT, rounding=ROUND_HALF_UP), "EA"
        ln.idoc_price = money(price)

    def _sap_block(self, ln: Line) -> None:
        if ln.truth is None:
            ln.blocked = True                         # no price in SAP: incomplete order is blocked
            return
        ln.blocked = ln.sap_net is not None and abs(ln.idoc_price - ln.sap_net) > self.cfg.tolerance

    # -------------------------------------------------------------- noise
    def add_revisions(self) -> None:
        rng = self.rng
        extra = []
        for po in self.pos:
            if po.unknown_ship_to_duns is None and rng.random() < self.cfg.revised_po_rate:
                lines = [Line(**{**ln.__dict__, "qty": max(1, ln.qty + rng.randint(-5, 10)),
                                 "categories": list(ln.categories), "evidence": list(ln.evidence),
                                 "allowances_sent": list(ln.allowances_sent)}) for ln in po.lines]
                v2 = PO(po.po_number, 2, po.customer_id, po.ship_to_id, po.pickup, po.po_date,
                        po.received_at + timedelta(days=1), po.order_created_at + timedelta(days=1),
                        po.requested_ship_date, lines, po.sales_order)
                for ln in lines:      # SAP re-prices the changed order with what it knows now
                    if ln.truth is not None:
                        ln.sap_seg = self.book.known(v2.customer_id, v2.ship_to_id, ln.material, v2.po_date,
                                                     v2.order_created_at.date())
                        ln.sap_net = net_and_waterfall(ln.sap_seg.conditions, v2.pickup)[0] if ln.sap_seg else None
                    if ln.categories[:1] == ["PRICE_MAINTAINED_AFTER_ORDER"] and \
                            v2.order_created_at.date() >= ln.truth.maintained_on:
                        ln.categories, ln.subtype = ["CUSTOMER_ERROR"], "OLD_PRICE_ON_REVISION"
                    self._sap_block(ln)
                extra.append(v2)
        self.pos.extend(extra)

    # -------------------------------------------------------------- labels
    def labels(self) -> list[dict]:
        out = []
        for po in self.pos:
            pid = self.m.customers[po.customer_id].partner_id
            base = {"customer_id": po.customer_id, "partner_id": pid, "ship_to_id": po.ship_to_id,
                    "po_number": po.po_number, "po_version": po.version, "po_date": po.po_date.isoformat(),
                    "pickup": po.pickup}
            if po.unknown_ship_to_duns:
                out.append({**base, "case_key": f"{po.customer_id}|{po.po_number}|{po.version}|*",
                            "line_no": None, "categories": [], "should_escalate": True,
                            "escalation_trigger": "UNKNOWN_PARTY", "unknown_duns": po.unknown_ship_to_duns,
                            "expected_stage": "EARLY_WARNING", "expected_email": False})
                continue
            for ln in po.lines:
                if not ln.categories and not ln.escalate:
                    continue
                rec = {**base, "case_key": f"{po.customer_id}|{po.po_number}|{po.version}|{ln.line_no}",
                       "line_no": ln.line_no, "material": ln.material,
                       "categories": list(ln.categories), "subtype": ln.subtype,
                       "should_escalate": bool(ln.escalate), "escalation_trigger": ln.escalate,
                       "expected_net": str(ln.expected_net) if ln.expected_net is not None else None,
                       "expected_waterfall": {k: str(v) for k, v in (ln.expected_wf or {}).items()},
                       "customer_net": str(ln.customer_net), "customer_uom_sent": ln.uom_sent,
                       "idoc_price": str(ln.idoc_price), "sap_net": str(ln.sap_net) if ln.sap_net else None,
                       "blocked_in_sap": ln.blocked,
                       "price_row_valid_from": ln.truth.valid_from.isoformat() if ln.truth else None,
                       "expected_evidence": list(dict.fromkeys(ln.evidence)),
                       "recommended_action": RECOMMENDED_ACTION[ln.categories[0]] if ln.categories else "ESCALATE",
                       "expected_email": bool(ln.categories) and RECOMMENDED_ACTION[ln.categories[0]] == "CONTACT_CUSTOMER",
                       "expected_stage": self._stage(ln)}
                out.append(rec)
        return out

    @staticmethod
    def _stage(ln: Line) -> str:
        if ln.escalate:
            return "BLOCKED_ORDER"
        if ln.categories and ln.categories[0] == "PRICE_MAINTAINED_AFTER_ORDER":
            return "EARLY_WARNING"      # SAP had the customer's (old) price: no block
        return "BLOCKED_ORDER"
