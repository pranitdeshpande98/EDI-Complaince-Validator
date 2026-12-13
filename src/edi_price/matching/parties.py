"""Who sent it and what was ordered: DUNS → SAP customer/ship-to via EDPAR; product ID → material."""
from __future__ import annotations

from dataclasses import dataclass, field

from edi_price.config.models import PartnerConfig
from edi_price.domain.tools import MaterialResolution, PartyResolution
from edi_price.ingest.sap_exports import MasterData
from edi_price.ingest.x12 import ParsedPO


def resolve_parties(po: ParsedPO, cfg: PartnerConfig, md: MasterData,
                    assigned_customer: str | None = None) -> tuple[PartyResolution, list[str]]:
    """assigned_customer: the customer a person chose for an order the router could not place."""
    issues: list[str] = []
    unknown: list[str] = []
    customer_id = ship_to_id = None
    bt = md.edpar.get((po.bill_to_duns or "", "BT"))
    if assigned_customer and (bt is None or bt["customer_id"] not in {s.customer_id for s in cfg.sold_to}):
        customer_id = assigned_customer
        issues.append("CUSTOMER_ASSIGNED_BY_PERSON")
    elif bt is None and po.bill_to_duns is None and len(cfg.sold_to) == 1 \
            and not any(w.startswith("MULTIPLE_N1:BT") for w in po.warnings):
        # no bill-to sent (some partners send only ship-to): the sender has exactly one sold-to in SAP
        customer_id = cfg.sold_to[0].customer_id
        issues.append("BILL_TO_FROM_PARTNER_CONFIG")
    elif bt is None:
        unknown.append(po.bill_to_duns or "")
    else:
        customer_id = bt["customer_id"]
        if customer_id not in {s.customer_id for s in cfg.sold_to}:
            issues.append(f"BILL_TO_NOT_OF_PARTNER:{customer_id}")
            customer_id = None
    st = md.edpar.get((po.ship_to_duns or "", "ST"))
    if st is None:
        unknown.append(po.ship_to_duns or "")
    else:
        ship_to_id = st["sap_number"]
        if customer_id and ship_to_id not in md.ship_tos.get(customer_id, set()):
            issues.append(f"SHIP_TO_NOT_OF_CUSTOMER:{ship_to_id}")
            ship_to_id = None
    return PartyResolution(customer_id=customer_id, ship_to_id=ship_to_id, unknown_duns=unknown), issues


def resolve_material(customer_id: str, qualifier: str, product_id: str, md: MasterData) -> MaterialResolution:
    if qualifier == "IN":
        mat = md.knmt.get((customer_id, product_id))
        return MaterialResolution(material=mat, matched_by="CUSTOMER_ITEM" if mat else None)
    if qualifier in ("UK", "UP", "EN"):
        mat = md.by_gtin.get(product_id) or md.by_gtin.get(product_id.zfill(14))
        return MaterialResolution(material=mat, matched_by="GTIN" if mat else None)
    if qualifier == "VN":
        mat = product_id if product_id in md.materials else None
        return MaterialResolution(material=mat, matched_by="VENDOR_ITEM" if mat else None)
    return MaterialResolution(material=None, matched_by=None)


@dataclass
class ResolvedLine:
    line_no: int
    material: str | None
    matched_by: str | None


@dataclass
class ResolvedPO:
    parsed: ParsedPO
    customer_id: str | None
    ship_to_id: str | None
    lines: list[ResolvedLine]
    issues: list[str] = field(default_factory=list)
    unknown_duns: list[str] = field(default_factory=list)

    @property
    def traced(self) -> bool:
        return bool(self.customer_id and self.ship_to_id and all(ln.material for ln in self.lines))


def resolve_po(po: ParsedPO, cfg: PartnerConfig, md: MasterData, assigned_customer: str | None = None) -> ResolvedPO:
    party, issues = resolve_parties(po, cfg, md, assigned_customer)
    lines = []
    for ln in po.lines:
        if party.customer_id:
            m = resolve_material(party.customer_id, ln.product_qualifier, ln.product_id, md)
        else:
            m = MaterialResolution(material=None, matched_by=None)
        if m.material is None:
            issues.append(f"UNKNOWN_ITEM:{ln.line_no}:{ln.product_qualifier}:{ln.product_id}")
        lines.append(ResolvedLine(ln.line_no, m.material, m.matched_by))
    if party.unknown_duns:
        issues.append("UNKNOWN_PARTY:" + ",".join(party.unknown_duns))
    return ResolvedPO(po, party.customer_id, party.ship_to_id, lines, issues, party.unknown_duns)
