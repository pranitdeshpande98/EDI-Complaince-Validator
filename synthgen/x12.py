"""Raw X12 850 / 875 writer, following each partner config's (synthetic) segment convention."""
from __future__ import annotations

from decimal import Decimal

from synthgen.master import Master
from synthgen.scenarios import PO

RECEIVER_ID = "BACHOCOSYNTH"     # fictional receiver ID for the synthetic manufacturer
SEG = "~\n"


def _fmt(x: Decimal) -> str:
    return f"{x:.2f}"


def _isa(sender_q: str, sender: str, when, ctrl: int) -> str:
    return ("ISA*00*          *00*          *" f"{sender_q:<2}*{sender:<15}*ZZ*{RECEIVER_ID:<15}*"
            f"{when:%y%m%d}*{when:%H%M}*U*00401*{ctrl:09d}*0*P*>")


def _product_id(master: Master, cfg, customer_id: str, material: str) -> tuple[str, str]:
    t = cfg.lines.product_id_type
    if t == "IN":
        return "IN", master.knmt.get((customer_id, material), f"MF9{material}")   # unknown item: not in KNMT
    if t == "VN":
        return "VN", material
    return "UK", master.materials[material].gtin


def _allowance_code(cfg, condition: str) -> str:
    reverse = {v: k for k, v in cfg.allowances.code_map.items()}
    return reverse[condition]


def render(po: PO, master: Master, ctrl: int) -> str:
    cust = master.customers[po.customer_id]
    cfg = master.partners[cust.partner_id]
    st = master.ship_to(po.ship_to_id)
    ship_duns = po.unknown_ship_to_duns or st.duns
    segs: list[str] = []
    if cfg.doc_type == "850":
        segs.append("ST*850*0001")
        segs.append(f"BEG*{'00' if po.version == 1 else '05'}*SA*{po.po_number}**{po.po_date:%Y%m%d}")
        segs.append(f"DTM*010*{po.requested_ship_date:%Y%m%d}")
    else:
        segs.append("ST*875*0001")
        segs.append(f"G50*{'N' if po.version == 1 else 'R'}*{po.po_date:%Y%m%d}*{po.po_number}")
        segs.append(f"G62*10*{po.requested_ship_date:%Y%m%d}")
    segs.append(f"N1*BT*{cust.name}*1*{cust.duns}")
    segs.append(f"N1*ST*{st.name}*1*{ship_duns}")
    segs.append("FOB*CC" if po.pickup else "FOB*PP")
    for ln in po.lines:
        qual, pid = _product_id(master, cfg, po.customer_id, ln.material)
        uom = ln.uom_sent
        if cfg.partner_id == "gulfcoast" and ln.line_no % 2 == 0:
            uom = "CS" if uom == "CA" else uom                    # partner quirk: CS or CA for cases
        if cfg.doc_type == "850":
            segs.append(f"PO1*{ln.line_no}*{ln.qty}*{uom}*{_fmt(ln.unit_price_sent)}*PE*{qual}*{pid}")
            for cond, rate in ln.allowances_sent:
                segs.append(f"SAC*A*{_allowance_code(cfg, cond)}******{_fmt(rate)}*{uom}")
        else:
            segs.append(f"G68*{ln.qty}*{uom}*{_fmt(ln.unit_price_sent)}**{qual}*{pid}")   # UCS: G68-04 is the U.P.C. case code
            for cond, rate in ln.allowances_sent:
                segs.append(f"G72*{_allowance_code(cfg, cond)}*02***-{_fmt(rate)}*{ln.qty}*{uom}")  # UCS: rate in G72-05, sent negative
    if cfg.doc_type == "850":
        segs.append(f"CTT*{len(po.lines)}")
    segs.append(f"SE*{len(segs) + 1}*0001")
    gs_code = "PO" if cfg.doc_type == "850" else "OG"
    when = po.received_at
    out = [_isa(cfg.isa_sender.qualifier, cfg.isa_sender.id, when, ctrl),
           f"GS*{gs_code}*{cfg.gs_id}*{RECEIVER_ID}*{when:%Y%m%d}*{when:%H%M}*{ctrl}*X*{cfg.x12_version}",
           *segs, f"GE*1*{ctrl}", f"IEA*1*{ctrl:09d}"]
    return SEG.join(out) + SEG
