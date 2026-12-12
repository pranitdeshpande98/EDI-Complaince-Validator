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
        "G68*10*CA*25.40*UK*10799999000012", "G72*TPR*02*0.80*CA",
        "G68*5*CA*30.00*UK*10799999000029"]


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
