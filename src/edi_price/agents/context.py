"""Context builder: assembles the ONLY data an agent sees, from deterministic pipeline output.

The customer filter is applied here and in every tool; agents never pick a customer.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal

from edi_price.matching.parties import ResolvedPO
from edi_price.pipeline.early_warning import LineResult, Pipeline
from edi_price.pricing.hypotheses import cause_of


@dataclass
class CaseInput:
    case_ref: str
    customer_id: str
    customer_name: str
    partner_id: str
    ship_to_id: str | None
    po_number: str
    po_version: int
    line_no: int
    material: str
    material_description: str
    po_date: date
    order_received_on: date
    pickup: bool
    qty: Decimal
    stage: str
    customer_net: Decimal | None
    expected_net: Decimal | None
    sap_net: Decimal | None
    idoc_price: Decimal | None
    raw_line: dict
    waterfall: dict | None
    candidates: list[dict]
    partner_quirks: list[str]
    review_amount_usd: Decimal
    min_confidence: float
    other_customer_terms: list[str] = field(default_factory=list)   # for the leakage scan, never shown to agents

    @property
    def amount_at_stake(self) -> Decimal | None:
        if self.customer_net is None or self.expected_net is None:
            return None
        return abs(self.expected_net - self.customer_net) * self.qty

    def for_agent(self) -> dict:
        d = asdict(self)
        d.pop("other_customer_terms")
        d["amount_at_stake"] = self.amount_at_stake
        return d


def build_case_input(pipe: Pipeline, rpo: ResolvedPO, line: LineResult) -> CaseInput:
    cfg = pipe.partners[rpo.parsed.partner_id]
    raw = next(ln for ln in rpo.parsed.lines if ln.line_no == line.line_no)
    others = []
    for p in pipe.partners.values():
        for s in p.sold_to:
            if s.customer_id != rpo.customer_id:
                others += [s.customer_id, s.name]
    for cid, sts in pipe.md.ship_tos.items():
        if cid != rpo.customer_id:
            others += sorted(sts)
    return CaseInput(
        case_ref=f"{rpo.customer_id}|{rpo.parsed.po_number}|{line.po_version}|{line.line_no}",
        customer_id=rpo.customer_id, customer_name=pipe.md.names.get(rpo.customer_id, rpo.customer_id),
        partner_id=cfg.partner_id, ship_to_id=rpo.ship_to_id, po_number=rpo.parsed.po_number,
        po_version=line.po_version, line_no=line.line_no, material=line.material,
        material_description=pipe.md.materials[line.material]["description"], po_date=rpo.parsed.po_date,
        order_received_on=rpo.parsed.interchange_at.date(), pickup=rpo.parsed.pickup, qty=raw.qty, stage=line.stage,
        customer_net=line.customer_net, expected_net=line.expected_net, sap_net=line.sap_net,
        idoc_price=line.idoc_price, raw_line=raw.model_dump(mode="json"),
        waterfall=line.waterfall.model_dump(mode="json") if line.waterfall else None,
        candidates=[{**c.model_dump(mode="json"), "points_to": cause_of(c) if c.matches else []}
                    for c in line.candidates], partner_quirks=cfg.quirks,
        review_amount_usd=cfg.thresholds.review_amount_usd, min_confidence=cfg.thresholds.min_confidence,
        other_customer_terms=others)


def case_input_to_json(c: CaseInput) -> dict:
    """JSON-safe form, stored with each case line so the API never re-parses files."""
    return json.loads(json.dumps(asdict(c), default=str))


def case_input_from_json(d: dict) -> CaseInput:
    from datetime import date as _date
    from decimal import Decimal as _Dec
    v = dict(d)
    for k in ("po_date", "order_received_on"):
        v[k] = _date.fromisoformat(v[k])
    for k in ("qty", "customer_net", "expected_net", "sap_net", "idoc_price", "review_amount_usd"):
        v[k] = None if v.get(k) in (None, "None") else _Dec(str(v[k]))
    return CaseInput(**v)
