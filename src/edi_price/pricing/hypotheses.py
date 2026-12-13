"""Hypothesis tester: which explanation reproduces the customer's price? Tested in code, exactly.

The root-cause agent reasons over the candidates that match; it never recomputes them.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations

from edi_price.domain.tools import PriceCandidate
from edi_price.ingest.price_sheets import PriceSheetRow
from edi_price.ingest.x12 import ParsedLine
from edi_price.pricing.calculator import CENT, Calculator, money
from edi_price.pricing.store import PriceStore

ALLOWANCES = ("F340", "C310", "A260", "D240")
PROMO = ("C310", "A260")

# Which root cause each matching hypothesis points to (a hint for the agent and for tool evals).
HYPOTHESIS_CAUSE = {
    "UOM_CONVERTED": "UOM_MISMATCH",
    "EACH_PRICE_ROUNDED": "ROUNDING",
    "WITHOUT_TARIFF": "MISSING_TARIFF",
    "WITH_EXPIRED_ALLOWANCE": "EXPIRED_OR_MISSING_ALLOWANCE",
    "WITHOUT_ALLOWANCE": "EXPIRED_OR_MISSING_ALLOWANCE",
    "PICKUP_ALLOWANCE_ON_DELIVERED": "ALLOWANCE_APPLICABILITY",
    "ALLOWANCE_IN_EDI_NOT_IN_SAP": "ALLOWANCE_DROPPED_IN_MAPPING",
    "MAP_UOM_CONVERSION": "MAPPING_ERROR_OTHER",
    "OTHER_SHIP_TO_PRICE": "CUSTOMER_ERROR",
    "NO_EXPLANATION": "CUSTOMER_ERROR",
}


def cause_of(c: PriceCandidate) -> list[str]:
    if c.hypothesis == "PREVIOUS_SHEET_VERSION":
        changed = set(c.detail.get("changed_conditions", []))
        if c.detail.get("maintained_after_order"):
            return ["PRICE_MAINTAINED_AFTER_ORDER"]
        if changed == {"ZOKT"}:
            return ["MISSING_TARIFF"]                 # the only change was the tariff
        if changed and changed <= set(PROMO):
            return ["EXPIRED_OR_MISSING_ALLOWANCE"]   # the only change was a deal ending or starting
        return ["CUSTOMER_ERROR"]                     # customer still on an older price
    if c.hypothesis == "COMBINED":
        return list(c.detail["causes"])
    return [HYPOTHESIS_CAUSE[c.hypothesis]] if c.hypothesis in HYPOTHESIS_CAUSE else []


@dataclass
class LineContext:
    customer_id: str
    ship_to_id: str | None
    material: str
    pricing_date: date
    order_received_on: date
    pickup: bool
    pack: Decimal                         # EA per CS, from SAP MARM
    raw_line: ParsedLine
    customer_net: Decimal                 # per CS, from the raw EDI
    row: PriceSheetRow
    ship_to_specific: bool
    idoc_price: Decimal | None = None     # price the IDoc carried after the Cleo map (blocked export)
    tolerance: Decimal = CENT
    extra: dict = field(default_factory=dict)


def _each(x: Decimal, pack: Decimal) -> Decimal:
    return (x / pack).quantize(CENT, rounding=ROUND_HALF_UP)


def test_price_hypotheses(ctx: LineContext, store: PriceStore, calc: Calculator) -> list[PriceCandidate]:
    wf = calc.waterfall(ctx.row, ctx.ship_to_specific, ctx.pickup)
    expected = wf.expected_net
    cust = ctx.customer_net
    cond = {ln.condition_code: ln for ln in wf.lines}
    out: list[PriceCandidate] = []

    def add(name: str, implied: Decimal, **detail) -> None:
        implied = money(implied)
        out.append(PriceCandidate(hypothesis=name, matches=implied == cust, implied_net=implied,
                                  delta_to_customer=cust - implied, detail=detail))

    add("EXACT_MATCH", expected)
    diff = cust - expected
    if diff != 0 and abs(diff) <= ctx.tolerance:
        out.append(PriceCandidate(hypothesis="WITHIN_ROUNDING", matches=True, implied_net=expected,
                                  delta_to_customer=diff, detail={"tolerance": str(ctx.tolerance)}))

    # Mapping hypotheses: the raw EDI is right, the IDoc is not
    if ctx.idoc_price is not None and abs(diff) <= ctx.tolerance and abs(ctx.idoc_price - expected) > ctx.tolerance:
        gross = money(ctx.raw_line.unit_price)
        if ctx.raw_line.allowances:
            out.append(PriceCandidate(
                hypothesis="ALLOWANCE_IN_EDI_NOT_IN_SAP", matches=ctx.idoc_price == gross, implied_net=gross,
                delta_to_customer=ctx.idoc_price - gross,
                detail={"compared": "idoc_price", "allowances": [a.condition_code or a.partner_code
                                                                for a in ctx.raw_line.allowances]}))
        each = _each(cust, ctx.pack)
        out.append(PriceCandidate(hypothesis="MAP_UOM_CONVERSION", matches=ctx.idoc_price == each, implied_net=each,
                                  delta_to_customer=ctx.idoc_price - each,
                                  detail={"compared": "idoc_price", "pack": str(ctx.pack)}))

    if abs(diff) > ctx.tolerance:
        if ctx.pack > 1:
            add("UOM_CONVERTED", _each(expected, ctx.pack), pack=str(ctx.pack))
            rounded = _each(expected, ctx.pack) * ctx.pack
            if money(rounded) != expected:
                add("EACH_PRICE_ROUNDED", rounded, pack=str(ctx.pack))
        zokt = cond["ZOKT"].amount if cond["ZOKT"].applied else Decimal("0")
        if zokt > 0:
            add("WITHOUT_TARIFF", expected - zokt, ZOKT=str(zokt))
            if ctx.pack > 1:
                add("COMBINED", _each(expected - zokt, ctx.pack), causes=["MISSING_TARIFF", "UOM_MISMATCH"],
                    ZOKT=str(zokt), pack=str(ctx.pack))
        for old in store.recently_ended(ctx.row, ctx.pricing_date):
            for code in PROMO:
                amt = old.conditions.get(code, Decimal("0"))
                if amt > 0 and ctx.row.conditions.get(code, Decimal("0")) == 0:
                    add("WITH_EXPIRED_ALLOWANCE", expected - amt, condition=code, amount=str(amt),
                        ended_on=old.valid_to.isoformat())
                    if zokt > 0:
                        add("COMBINED", expected - amt - zokt, causes=["EXPIRED_OR_MISSING_ALLOWANCE", "MISSING_TARIFF"],
                            condition=code, amount=str(amt), ZOKT=str(zokt))
        for code in ALLOWANCES:
            ln = cond[code]
            if ln.applied and ln.amount > 0:
                add("WITHOUT_ALLOWANCE", expected + ln.amount, condition=code, amount=str(ln.amount))
                if zokt > 0:
                    add("COMBINED", expected + ln.amount - zokt,
                        causes=["EXPIRED_OR_MISSING_ALLOWANCE", "MISSING_TARIFF"], condition=code,
                        amount=str(ln.amount), ZOKT=str(zokt))
        applied = [code for code in ALLOWANCES if cond[code].applied and cond[code].amount > 0]
        for a, b in combinations(applied, 2):           # two allowances not taken at once
            add("COMBINED", expected + cond[a].amount + cond[b].amount, causes=["EXPIRED_OR_MISSING_ALLOWANCE"],
                conditions=[a, b], amounts=[str(cond[a].amount), str(cond[b].amount)])
        f340 = cond["F340"]
        if not ctx.pickup and f340.amount > 0:
            add("PICKUP_ALLOWANCE_ON_DELIVERED", expected - f340.amount, amount=str(f340.amount),
                edi_sent_f340=any(a.condition_code == "F340" for a in ctx.raw_line.allowances))
        for sid, r in store.other_location_rows(ctx.customer_id, ctx.ship_to_id, ctx.material, ctx.pricing_date):
            alt = calc.net(r, ctx.pickup)
            if alt != expected:
                add("OTHER_SHIP_TO_PRICE", alt, ship_to_row=sid or "ALL_SHIP_TOS")
        prev = store.previous(ctx.row)
        if prev is not None:
            pnet = calc.net(prev, ctx.pickup)
            if pnet != expected:
                changed = sorted(k for k in set(prev.conditions) | set(ctx.row.conditions)
                                 if prev.conditions.get(k) != ctx.row.conditions.get(k))
                add("PREVIOUS_SHEET_VERSION", pnet, changed_conditions=changed,
                    previous_valid_from=prev.valid_from.isoformat(),
                    previous_valid_to=prev.valid_to.isoformat(), row_maintained_on=ctx.row.maintained_on.isoformat(),
                    maintained_after_order=ctx.row.maintained_on > ctx.order_received_on)
        if not any(c.matches for c in out):
            # nothing reproduces the price exactly: accept a hypothesis that is off by no more than the rounding
            # tolerance (the same tolerance that calls a line clean), and say so
            for c in out:
                if c.hypothesis != "EXACT_MATCH" and abs(c.delta_to_customer) <= ctx.tolerance:
                    c.matches = True
                    c.detail = {**c.detail, "within_rounding": str(c.delta_to_customer)}
        if not any(c.matches for c in out):
            out.append(PriceCandidate(hypothesis="NO_EXPLANATION", matches=True, implied_net=expected,
                                      delta_to_customer=diff, detail={}))
    return out
