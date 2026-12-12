"""Match SAP blocked-order lines to the raw EDI they came from.

Order: sold-to + customer PO (latest version) → PO line number → GTIN / customer item → material.
A blocked line with no EDI is an escalation ("EDI missing or mapping failed").
"""
from __future__ import annotations

from dataclasses import dataclass

from edi_price.ingest.sap_exports import BlockedLine
from edi_price.matching.parties import ResolvedPO


@dataclass
class BlockedMatch:
    blocked: BlockedLine
    po: ResolvedPO | None
    line_no: int | None
    matched_by: str | None          # LINE_NUMBER | GTIN | CUSTOMER_ITEM | MATERIAL
    problem: str | None = None      # EDI_MISSING | LINE_NOT_FOUND | MATERIAL_DIFFERS


def index_pos(pos: list[ResolvedPO]) -> dict[tuple[str, str], ResolvedPO]:
    """Latest version per sold-to + PO number (a revision supersedes the original)."""
    idx: dict[tuple[str, str], ResolvedPO] = {}
    for p in sorted(pos, key=lambda p: (p.parsed.interchange_at, p.parsed.is_revision)):
        if p.customer_id:
            idx[(p.customer_id, p.parsed.po_number)] = p
    return idx


def match_blocked(blocked: list[BlockedLine], idx: dict[tuple[str, str], ResolvedPO]) -> list[BlockedMatch]:
    out = []
    for b in blocked:
        po = idx.get((b.sold_to, b.customer_po))
        if po is None:
            out.append(BlockedMatch(b, None, None, None, "EDI_MISSING"))
            continue
        by_no = {ln.line_no: ln for ln in po.lines}
        cand = by_no.get(b.line_no)
        if cand is not None and cand.material == b.material:
            out.append(BlockedMatch(b, po, cand.line_no, "LINE_NUMBER"))
            continue
        alt = None
        for ln, raw in zip(po.lines, po.parsed.lines, strict=True):
            if b.gtin and raw.product_qualifier == "UK" and raw.product_id == b.gtin:
                alt = (ln.line_no, "GTIN")
            elif b.customer_material and raw.product_qualifier == "IN" and raw.product_id == b.customer_material:
                alt = (ln.line_no, "CUSTOMER_ITEM")
            elif ln.material == b.material:
                alt = (ln.line_no, "MATERIAL")
            if alt:
                break
        if alt:
            out.append(BlockedMatch(b, po, alt[0], alt[1]))
        elif cand is not None:
            out.append(BlockedMatch(b, po, cand.line_no, "LINE_NUMBER", "MATERIAL_DIFFERS"))
        else:
            out.append(BlockedMatch(b, po, None, None, "LINE_NOT_FOUND"))
    return out
