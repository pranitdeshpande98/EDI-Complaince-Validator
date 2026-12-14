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


# ---- shapes seen in published partner samples (all values fictional) -------------------------------------
def _cfg(tmp_path, doc_type, sender, lines, allowances, header, pickup, uom_map=None, sold_to=1):
    import yaml
    cfg = dict(partner_id="sample", name="sample", version=1, doc_type=doc_type, x12_version="004010",
               isa_sender={"qualifier": "ZZ", "id": sender}, gs_id=sender,
               sold_to=[{"customer_id": f"99900{i}", "name": "s"} for i in range(sold_to)],
               header=header, lines=lines, uom_map=uom_map or {"CA": "CS", "EA": "EA"}, allowances=allowances,
               pickup_indicator=pickup)
    (tmp_path / "s.yaml").write_text(yaml.safe_dump(cfg))
    return load_partner_configs(tmp_path)


def _isa(sender, el="*", term="~"):
    isa = el.join(["ISA", "00", " " * 10, "00", " " * 10, "ZZ", f"{sender:<15}", "ZZ", f"{'SUPPLIER':<15}",
                   "260101", "0900", "U", "00401", "000000001", "0", "T", ">"]) + term
    assert len(isa) == 106
    return isa


PO1 = dict(segment="PO1", qty="PO1.02", uom="PO1.03", unit_price="PO1.04", price_basis="PO1.05",
           product_qualifier="PO1.06", product_id="PO1.07", product_id_type="VN")
SAC = dict(segment="SAC", code="SAC.02", rate="SAC.08", uom="SAC.09", handling="SAC.12", code_map={"C310": "C310"})
BEG = dict(po_number="BEG.03", po_date="BEG.05", duns_qualifier="91")
FOB = dict(segment="FOB", element="FOB.01", values=["CC"])


def test_two_purchase_orders_in_one_file_with_caret_separator_and_repeated_line_ids(tmp_path):
    from edi_price.ingest.x12 import parse_interchange
    cfgs = _cfg(tmp_path, "850", "CARETSAMPLE", PO1, SAC, BEG, FOB)

    def tx(ctrl, po, lines):
        segs = [f"ST^850^{ctrl}", f"BEG^00^NE^{po}^^20260101", "N1^ST^STORE^91^555", *lines]
        return segs + [f"SE^{len(segs) + 1}^{ctrl}"]
    segs = [*tx("0001", "POA", ["PO1^1^1^CA^12.34^UM^VN^111"]),
            *tx("0002", "POB", ["PO1^1^3^EA^1.10^PE^VN^222", "PO1^2^2^CA^45.67^UM^VN^333", "PO1^2^2^EA^4.50^PE^VN^333"])]
    text = _isa("CARETSAMPLE", "^") + "\n".join(
        ["GS^PO^CARETSAMPLE^SUPPLIER^20260101^0900^1^X^004010", *segs, "GE^2^1", "IEA^1^000000001"]) .replace("\n", "~\n") + "~"
    pos = parse_interchange(text, cfgs)
    assert [p.po_number for p in pos] == ["POA", "POB"]
    assert [ln.line_no for ln in pos[1].lines] == [1, 2, 3]                  # position, PO1-01 repeats "2"
    assert [ln.partner_line_id for ln in pos[1].lines] == ["1", "2", "2"]
    assert pos[1].lines[0].price_basis == "PE"
    with pytest.raises(X12Error):
        parse_x12(text, cfgs)                                                  # single-PO helper refuses two


def test_blank_line_ids_and_newline_terminators(tmp_path):
    cfgs = _cfg(tmp_path, "850", "NLSAMPLE", PO1, SAC, BEG, FOB)
    segs = ["ST*850*0001", "BEG*00*SA*PO9**20260101", "N1*ST*STORE*91*22222 ", "PO1**4*EA*11.10**VN*111",
            "PO1**3*EA*2**VN*222", "SE*6*0001"]
    text = _isa("NLSAMPLE", term="\r") + "\n" + "\r\n".join(
        ["GS*PO*NLSAMPLE*SUPPLIER*20260101*0900*1*X*004010", *segs, "GE*1*1", "IEA*1*000000001"]) + "\r\n"
    po = parse_x12(text, cfgs)
    assert [ln.line_no for ln in po.lines] == [1, 2] and po.lines[0].partner_line_id is None
    assert po.ship_to_duns == "22222"


def test_billback_allowance_does_not_reduce_the_net(tmp_path):
    from edi_price.ingest.x12 import ParsedLine
    g68 = dict(segment="G68", qty="G68.01", uom="G68.02", unit_price="G68.03", product_qualifier="G68.07",
               product_id="G68.08", product_id_type="UK")
    g72 = dict(segment="G72", code="G72.01", rate="G72.05", uom="G72.07", handling="G72.02",
               code_map={"80": "C310", "62": "A260"})
    cfgs = _cfg(tmp_path, "875", "BBSAMPLE", g68, g72, dict(po_number="G50.03", po_date="G50.02", duns_qualifier="9"),
                dict(segment="G66", element="G66.02", values=["H"]))
    segs = ["ST*875*0001", "G50*N*20260101*PO7", "G66*CC*H", "N1*ST*STORE*9*0999999990008",
            "N1*BT*CHAIN*9*0999999990000", "G68*375*CA*16.56*000000000000*PI*1*UK*00099999000011",
            "G72*80*02***2.63", "G72*80*01***2.4", "G72*62*02***.0828", "SE*10*0001"]
    text = _isa("BBSAMPLE") + "~".join(["GS*OG*BBSAMPLE*SUPPLIER*20260101*0900*1*X*004010UCS", *segs, "GE*1*1",
                                         "IEA*1*000000001"]) + "~"
    po = parse_x12(text, cfgs)
    line: ParsedLine = po.lines[0]
    assert [a.off_invoice for a in line.allowances] == [True, False, True]
    net = line.unit_price - sum(a.rate for a in line.allowances if a.off_invoice)
    assert str(net) == "13.8472" and po.pickup


def test_no_price_sent_and_repeated_ship_to(tmp_path):
    g68 = dict(segment="G68", qty="G68.01", uom="G68.02", unit_price="G68.03", product_qualifier="G68.05",
               product_id="G68.06", product_id_type="IN")
    g72 = dict(segment="G72", code="G72.01", rate="G72.05", uom="G72.07", code_map={})
    cfgs = _cfg(tmp_path, "875", "NOPRICE", g68, g72, dict(po_number="G50.03", po_date="G50.02", duns_qualifier="9"),
                dict(segment="G66", element="G66.02", values=["H"]))
    segs = ["ST*875*0001", "G50*N*20260101*PO8", "N1*ST*Vendor name*9*0011111111100",
            "N1*ST*STORE 2*9*0099999999906", "N1*ST*HQ*9*0099999999901", "G68*36*CA**000000000000*IN*912345",
            "G76*1*UN", "SE*8*0001"]
    text = _isa("NOPRICE") + "~".join(["GS*OG*NOPRICE*SUPPLIER*20260101*0900*1*X*004010UCS", *segs, "GE*1*1",
                                        "IEA*1*000000001"]) + "~"
    po = parse_x12(text, cfgs)
    assert po.lines[0].unit_price is None and "PRICE_NOT_SENT:1" in po.warnings
    assert po.ship_to_duns is None and "MULTIPLE_N1:ST" in po.warnings      # never pick one of three silently


def test_unexpected_errors_quarantine_instead_of_crashing():
    bad = _x12(BODY).replace("G68*10*CA*25.40", "G68*ten*CA*25.40")
    with pytest.raises(X12Error):
        parse_x12(bad, CFG)


# ---- second batch of published samples (2026-12-13), all values fictional -------------------------------
def _doc(sender, segs, term="~", el="*"):
    body = [f"GS{el}PO{el}{sender}{el}SUPPLIER{el}20260101{el}0900{el}1{el}X{el}004010", *segs,
            f"GE{el}1{el}1", f"IEA{el}1{el}000000001"]
    if term in "\r\n":                          # CR/LF only, no "~" (Walmart, Kohl's)
        return _isa(sender, el, term="\r") + "\n" + "\r\n".join(body) + "\r\n"
    return _isa(sender, el, term) + "\r\n" + f"{term}\r\n".join(body) + term


def _tx(*segs):
    out = ["ST*850*0001", "BEG*00*SA*PO42**20260101", "N1*ST*STORE*91*555", *segs]
    return out + [f"SE*{len(out) + 1}*0001"]


def test_product_pair_is_found_whatever_its_position(tmp_path):
    """Newegg-style lines send VP/UP/MG pairs in a different order on each line; Albertsons-style lines put a
    case code (UA) first and the buyer item (IN) second."""
    lines = {**PO1, "product_id_type": "UP"}
    cfgs = _cfg(tmp_path, "850", "PAIRS", lines, SAC, BEG, FOB)
    po = parse_x12(_doc("PAIRS", _tx("PO1*1*5*EA*16.30*PE*VP*X-1*UP*000000000017*MG*X-1",
                                     "PO1*2*2*EA*11.79*PE*VP*X-2*MG*X-2*UP*000000000024",
                                     "PO1*3*1*EA*9.99*PE*VP*X-3")), cfgs)
    assert [(ln.product_qualifier, ln.product_id) for ln in po.lines] == [
        ("UP", "000000000017"), ("UP", "000000000024"), ("VP", "X-3")]     # UPC not sent: pair as configured


def test_crlf_terminators_trailing_spaces_and_information_only_sac(tmp_path):
    """Walmart-style: no "~", segments end with CR/LF, trailing spaces, and SAC*N lines that move no money."""
    sac = {**SAC, "indicator": "SAC.01"}
    cfgs = _cfg(tmp_path, "850", "CRLF", {**PO1, "product_id_type": "UP"}, sac, BEG, FOB)
    po = parse_x12(_doc("CRLF", _tx("PO1*1*1*EA*23.50*QE*BP*777*UP*000000000031*VP*AB-1 ",
                                    "SAC*N*D340******33.63****15", "SAC*A*C310***100***1.00****02"), term="\r"), cfgs)
    ln = po.lines[0]
    assert ln.product_id == "000000000031" and ln.unit_price is not None and str(ln.unit_price) == "23.50"
    assert [(a.partner_code, str(a.rate)) for a in ln.allowances] == [("C310", "1.00")]
    assert not po.warnings


def test_line_total_becomes_a_rate_and_charges_or_percents_go_to_a_person(tmp_path):
    """Costco-style SAC with only a line total (SAC-05, two implied decimals): code divides it by the quantity
    (decided 2026-12-13). A percent-only SAC and a charge (SAC*C) send their line to a person; an order-level
    total still escalates the PO."""
    from edi_price.ingest.x12 import line_review, parse_interchange
    sac = {**SAC, "indicator": "SAC.01", "total": "SAC.05", "code_map": {"C310": "C310", "ZZZZ": "C310"}}
    cfgs = _cfg(tmp_path, "850", "TOTALS", PO1, sac, BEG, FOB)
    text = _doc("TOTALS", _tx("SAC*A*ZZZZ***50000*******02***LOT DISC",
                              "PO1*1*250*EA*14.00**VN*111", "SAC*A*ZZZZ***3500*******02***DISC 1.00",
                              "PO1*2*10*CA*20.00**VN*222", "SAC*C*D240***500***0.50****02",
                              "PO1*3*4*CA*9.00**VN*333", "SAC*A*C310***400***1.00****02",
                              "PO1*4*3*CA*9.00**VN*444", "SAC*A*ZZZZ****3*1"))
    [po] = parse_interchange(text, cfgs)
    assert "HEADER_ALLOWANCE:ZZZZ" in po.warnings
    a = po.lines[0].allowances[0]
    assert (str(a.rate), a.uom, a.condition_code, a.off_invoice) == ("0.1400", "EA", "C310", True)   # 35.00 / 250
    assert "ALLOWANCE_FROM_TOTAL:1:ZZZZ:35.00/250" in po.warnings and line_review(po.warnings, 1) == []
    assert line_review(po.warnings, 2) == ["CHARGE_SENT:2:D240"] and po.lines[1].allowances == []
    assert line_review(po.warnings, 3) == [] and str(po.lines[2].allowances[0].rate) == "1.00"
    assert line_review(po.warnings, 4) == ["ALLOWANCE_NOT_PER_UNIT:4:ZZZZ"]            # percent only (SAC-07)


def test_total_is_not_used_unless_the_partner_config_says_so(tmp_path):
    from edi_price.ingest.x12 import line_review
    cfgs = _cfg(tmp_path, "850", "NOTOTAL", PO1, {**SAC, "code_map": {"ZZZZ": "C310"}}, BEG, FOB)
    po = parse_x12(_doc("NOTOTAL", _tx("PO1*1*250*EA*14.00**VN*111", "SAC*A*ZZZZ***3500")), cfgs)
    assert line_review(po.warnings, 1) == ["ALLOWANCE_NOT_PER_UNIT:1:ZZZZ"]


def test_bang_terminator_pallets_and_no_price(tmp_path):
    """Aldi-style: "!" as the segment terminator, orders in pallets, no price on any line."""
    cfgs = _cfg(tmp_path, "850", "BANG", {**PO1, "product_id_type": "IN"}, SAC, BEG, FOB,
                uom_map={"CA": "CS", "PL": "PAL"})
    po = parse_x12(_doc("BANG", _tx("PO1*1*10.000*PL***IN*12345*CR*XY-1", "PO1**136*CA***IN*51058"), term="!"),
                   cfgs)
    assert [(ln.sap_uom, ln.unit_price, ln.product_id) for ln in po.lines] == [("PAL", None, "12345"),
                                                                                ("CS", None, "51058")]
    assert po.warnings == ["PRICE_NOT_SENT:1", "PRICE_NOT_SENT:2"]


@pytest.mark.parametrize("text", [
    "BEG*00*DS*1111111**20260101~N1*BT*CHAIN~PO1*1*1*EA*10.0**UP*000000000017~CTT*1~",     # fragment, no envelope
    "ST*850*0001~BEG*00*SA*PO1**20260101~PO1*1*1*EA*6.9**UP*1~CTT*1~SE*5*0001~",           # ST/SE only
])
def test_files_without_an_interchange_envelope_are_quarantined(text):
    with pytest.raises(X12Error) as e:
        parse_x12(text, CFG)
    assert e.value.code == "NOT_X12"


def test_pipeline_sends_lines_marked_for_review_to_a_person(tmp_path):
    """The line with a total-only allowance and the line with a charge escalate; the plain line is checked."""
    from types import SimpleNamespace

    from edi_price.ingest.x12 import parse_interchange
    from edi_price.matching.parties import ResolvedLine, ResolvedPO
    from edi_price.pipeline.early_warning import Pipeline
    sac = {**SAC, "indicator": "SAC.01"}
    cfgs = _cfg(tmp_path, "850", "REVIEW", PO1, sac, BEG, FOB)
    [po] = parse_interchange(_doc("REVIEW", _tx("PO1*1*2*CA*14.00**VN*111", "SAC*A*C310***3500",
                                                "PO1*2*1*CA*20.00**VN*222", "SAC*C*C310***500***0.50",
                                                "PO1*3*1*CA*9.00**VN*333")), cfgs)
    rpo = ResolvedPO(po, "999000", "999000-1", [ResolvedLine(i, f"M{i}", "VN") for i in (1, 2, 3)])
    checked = []
    fake = SimpleNamespace(versions={id(rpo): 1}, _context=lambda r, n, idoc=None: checked.append(n))
    out = Pipeline.early_warning(fake, rpo)
    assert [r.escalate for r in out[:2]] == ["UNKNOWN_EDI_PATTERN", "UNKNOWN_EDI_PATTERN"]
    assert checked == [3] and out[2].escalate == "NO_PRICE_ROW"            # line 3 went on to the price lookup
