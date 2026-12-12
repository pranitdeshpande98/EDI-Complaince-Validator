"""Unit tests for the pricing tools on hand-built rows (independent of the generator)."""
from datetime import date
from decimal import Decimal as D
from pathlib import Path

from edi_price.config.models import load_condition_types
from edi_price.ingest.price_sheets import PriceSheet, PriceSheetRow
from edi_price.ingest.x12 import ParsedAllowance, ParsedLine
from edi_price.pricing.calculator import Calculator, UomConverter, customer_net
from edi_price.pricing.hypotheses import LineContext, cause_of
from edi_price.pricing.hypotheses import test_price_hypotheses as run
from edi_price.pricing.store import PriceStore

REPO = Path(__file__).resolve().parents[1]
TYPES = load_condition_types(REPO / "config" / "condition_types.yaml").condition_types
CODES = [t.code for t in TYPES]


class StubMD:
    materials = {"M1": {"base_uom": "EA"}}

    def units_per(self, material, uom):
        return D(1) if uom == "EA" else D(12)


def row(vf, vt, ship=None, maintained=None, version=1, **c):
    conds = {k: D("0.00") for k in CODES} | {k: D(v) for k, v in c.items()}
    return PriceSheetRow(customer_id="100101", ship_to_id=ship, material="M1", gtin=None, price_uom="CS",
                         currency="USD", conditions=conds, valid_from=vf, valid_to=vt,
                         maintained_on=maintained or vf, maintained_by=None, change_reason=None,
                         agreement_ref=None, sheet_version=version, excel_row=2)


def store(*rows):
    return PriceStore([PriceSheet(file_name="price_sheet_v01_20260101.xlsx", version=1, sheet_date=date(2026, 1, 1),
                                  is_draft=False, rows=list(rows), issues=[])])


def line(price, allowances=()):
    return ParsedLine(line_no=1, qty=D(10), uom_raw="CA", sap_uom="CS", unit_price=D(price),
                      product_qualifier="UK", product_id="x",
                      allowances=[ParsedAllowance(partner_code=c, condition_code=c, rate=D(r), uom="CA")
                                  for c, r in allowances])


def ctx(r, price, pickup=False, received=date(2026, 8, 1), d=date(2026, 8, 1), allowances=(), idoc=None, st=None):
    raw = line(price, allowances)
    return LineContext(customer_id="100101", ship_to_id=st, material="M1", pricing_date=d, order_received_on=received,
                       pickup=pickup, pack=D(12), raw_line=raw,
                       customer_net=customer_net(raw, "M1", UomConverter(StubMD())), row=r,
                       ship_to_specific=st is not None, idoc_price=idoc)


CALC = Calculator(TYPES)
BASE = dict(ZOKG="22.00", ZOKF="1.50", ZOKT="1.20", F340="0.50", C310="0.80")


def test_waterfall_delivered_vs_pickup():
    r = row(date(2026, 1, 1), date(2027, 12, 31), **BASE)
    assert CALC.net(r, pickup=False) == D("23.90")          # 22 + 1.50 + 1.20 - 0.80, no F340
    assert CALC.net(r, pickup=True) == D("21.90")           # no freight, F340 applies
    wf = CALC.waterfall(r, False, False)
    f340 = next(x for x in wf.lines if x.condition_code == "F340")
    assert not f340.applied and "pick-up" in f340.not_applied_reason


def test_bill_back_allowance_is_not_on_the_invoice():
    calc = Calculator(TYPES, {("100101", "C310"): "BILL_BACK"})
    assert calc.net(row(date(2026, 1, 1), date(2027, 12, 31), **BASE), False) == D("24.70")


def test_lookup_prefers_ship_to_row_then_blank():
    s = store(row(date(2026, 1, 1), date(2027, 12, 31), ZOKG="20"),
              row(date(2026, 1, 1), date(2027, 12, 31), ship="S1", ZOKG="21"))
    assert s.lookup("100101", "S1", "M1", date(2026, 8, 1))[0].conditions["ZOKG"] == D("21.00")
    assert s.lookup("100101", "S2", "M1", date(2026, 8, 1))[0].conditions["ZOKG"] == D("20.00")
    assert s.lookup("100101", "S2", "M2", date(2026, 8, 1)) is None


def test_customer_net_subtracts_allowances_and_converts_uom():
    conv = UomConverter(StubMD())
    assert customer_net(line("24.70", [("C310", "0.80")]), "M1", conv) == D("23.90")
    each = ParsedLine(line_no=1, qty=D(1), uom_raw="EA", sap_uom="EA", unit_price=D("2.00"),
                      product_qualifier="UK", product_id="x")
    assert customer_net(each, "M1", conv) == D("24.00")


def _causes(cands):
    return {c for x in cands if x.matches for c in cause_of(x)}


def test_hypotheses_identify_each_cause():
    r = row(date(2026, 1, 1), date(2027, 12, 31), **BASE)
    s = store(r)
    assert _causes(run(ctx(r, "22.70"), s, CALC)) == {"MISSING_TARIFF"}
    assert _causes(run(ctx(r, "1.99"), s, CALC)) == {"UOM_MISMATCH"}       # 23.90 / 12
    assert _causes(run(ctx(r, "23.40"), s, CALC)) == {"ALLOWANCE_APPLICABILITY"}
    assert _causes(run(ctx(r, "24.70"), s, CALC)) == {"EXPIRED_OR_MISSING_ALLOWANCE"}
    assert _causes(run(ctx(r, "1.89"), s, CALC)) == {"MISSING_TARIFF", "UOM_MISMATCH"}
    assert _causes(run(ctx(r, "19.00"), s, CALC)) == {"CUSTOMER_ERROR"}
    exact = run(ctx(r, "23.90"), s, CALC)
    assert [c.hypothesis for c in exact if c.matches] == ["EXACT_MATCH"]


def test_price_maintained_after_order():
    old = row(date(2026, 1, 1), date(2026, 7, 31), ZOKG="22.00")
    new = row(date(2026, 8, 1), date(2027, 12, 31), maintained=date(2026, 8, 4), ZOKG="23.00")
    s = store(old, new)
    c = run(ctx(new, "22.00", received=date(2026, 8, 2), d=date(2026, 8, 2)), s, CALC)
    assert _causes(c) == {"PRICE_MAINTAINED_AFTER_ORDER"}


def test_mapping_hypotheses_use_the_idoc_price():
    r = row(date(2026, 1, 1), date(2027, 12, 31), ZOKG="24.00", C310="0.80")
    s = store(r)
    dropped = ctx(r, "24.00", allowances=[("C310", "0.80")], idoc=D("24.00"))
    assert _causes(run(dropped, s, CALC)) == {"ALLOWANCE_DROPPED_IN_MAPPING"}
    uom = ctx(r, "23.20", idoc=D("1.93"))
    assert _causes(run(uom, s, CALC)) == {"MAPPING_ERROR_OTHER"}
