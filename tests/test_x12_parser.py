from pathlib import Path

import pytest

from edi_price.config.models import load_partner_configs
from edi_price.ingest.x12 import X12Error, parse_x12

REPO = Path(__file__).resolve().parents[1]
CFG = load_partner_configs(REPO / "config" / "partners")


def _x12(body: list[str], sender_q="08", sender="6111000101", gs="OG", ver="004010UCS", ctrl=7) -> str:
    isa = (f"ISA*00*          *00*          *{sender_q:<2}*{sender:<15}*ZZ*{'BACHOCOSYNTH':<15}*"
           f"260601*1200*U*00401*{ctrl:09d}*0*P*>")
    seg = ["ST*875*0001", *body]
    seg.append(f"SE*{len(seg) + 1}*0001")
    return "~\n".join([isa, f"GS*{gs}*{sender}*BACHOCOSYNTH*20260601*1200*{ctrl}*X*{ver}", *seg,
                       f"GE*1*{ctrl}", f"IEA*1*{ctrl:09d}"]) + "~\n"


BODY = ["G50*N*20260601*NS700001", "G62*10*20260604", "N1*BT*NorthStar*1*011111111",
        "N1*ST*NorthStar DC*1*022222222", "FOB*CC",
        "G68*10*CA*25.40**UK*10799999000012", "G72*TPR*02***-0.80*10*CA",
        "G68*5*CA*30.00**UK*10799999000029"]


def test_parses_875_with_allowance_and_pickup():
    po = parse_x12(_x12(BODY), CFG)
    assert po.partner_id == "northstar" and po.po_number == "NS700001" and po.pickup
    assert po.bill_to_duns == "011111111" and po.ship_to_duns == "022222222"
    assert [ln.line_no for ln in po.lines] == [1, 2]
    a = po.lines[0].allowances[0]
    assert a.condition_code == "C310" and str(a.rate) == "0.80"
    assert po.lines[0].sap_uom == "CS" and not po.is_revision and not po.warnings


def test_revision_and_unknown_codes_are_flagged():
    body = [b.replace("G50*N", "G50*R").replace("G72*TPR", "G72*ZZZ") for b in BODY]
    po = parse_x12(_x12(body), CFG)
    assert po.is_revision
    assert "UNKNOWN_ALLOWANCE_CODE:ZZZ" in po.warnings
    assert po.lines[0].allowances[0].condition_code is None


@pytest.mark.parametrize("mutate, code", [
    (lambda t: t.replace("SE*10*0001", "SE*11*0001"), "SE_COUNT"),
    (lambda t: t.replace("IEA*1*000000007", "IEA*1*000000008"), "CONTROL"),
    (lambda t: t.replace("6111000101     ", "6999999999     "), "UNKNOWN_SENDER"),
    (lambda t: t.replace("*00*          *08", "*00*        *08"), "ISA_LENGTH"),
])
def test_envelope_errors_are_rejected(mutate, code):
    text = _x12(BODY)
    assert "SE*10*0001" in text
    with pytest.raises(X12Error) as e:
        parse_x12(mutate(text), CFG)
    assert e.value.code == code


def test_partner_doc_type_must_match():
    text = _x12(BODY).replace("ST*875", "ST*850")
    with pytest.raises(X12Error) as e:
        parse_x12(text, CFG)
    assert e.value.code == "DOC_TYPE"


def test_ucs_875_layout_from_a_real_partner_guide(tmp_path):
    """Shape of a real 875 sample (fictional values): standard UCS positions, negative allowance rates,
    DUNS+4, pick-up in G66, and an order-level G72 before the first line."""
    from pathlib import Path

    from edi_price.config.models import load_partner_configs
    from edi_price.ingest.x12 import parse_x12
    (tmp_path / "ucs.yaml").write_text("""
partner_id: ucs_sample
name: UCS layout sample
version: 1
doc_type: '875'
x12_version: '004010'
isa_sender: {qualifier: ZZ, id: UCSSAMPLE}
gs_id: UCSSAMPLE
sold_to: [{customer_id: '999001', name: Sample}]
header: {po_number: G50.03, po_date: G50.02, duns_qualifier: '9'}
lines: {segment: G68, qty: G68.01, uom: G68.02, unit_price: G68.03, product_qualifier: G68.05,
        product_id: G68.06, product_id_type: UK}
uom_map: {CA: CS}
allowances: {segment: G72, code: G72.01, rate: G72.05, uom: G72.07, code_map: {'97': C310}}
pickup_indicator: {segment: G66, element: G66.02, values: [H]}
""")
    text = (Path(__file__).parent / "fixtures" / "ucs_875_layout.x12").read_text()
    po = parse_x12(text, load_partner_configs(tmp_path))
    assert po.ship_to_duns == "0999999990005" and po.bill_to_duns == "0999999990000"
    assert po.pickup and po.requested_ship_date.isoformat() == "2026-12-03"
    assert [ln.product_id for ln in po.lines] == ["00099999000011", "00099999000028"]
    allowance = po.lines[1].allowances[0]
    assert allowance.condition_code == "C310" and str(allowance.rate) == "4.8"   # sent as -4.8, taken off the price
    assert "HEADER_ALLOWANCE:97" in po.warnings                                 # order-level amount, not dropped silently
