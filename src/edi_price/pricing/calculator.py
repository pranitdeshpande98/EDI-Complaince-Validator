"""Price waterfall and UOM conversion. All arithmetic lives here; the LLM never computes a price."""
from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from edi_price.config.models import ConditionType
from edi_price.domain.state import Settlement, Waterfall, WaterfallLine
from edi_price.ingest.price_sheets import PriceSheetRow
from edi_price.ingest.sap_exports import MasterData
from edi_price.ingest.x12 import ParsedLine
from edi_price.pricing.store import row_id

CENT = Decimal("0.01")


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


class Calculator:
    def __init__(self, condition_types: list[ConditionType],
                 settlement_overrides: dict[tuple[str, str], str] | None = None):
        self.types = {c.code: c for c in condition_types}
        self.order = [c.code for c in condition_types]
        self.overrides = settlement_overrides or {}       # (customer_id, condition) -> OFF_INVOICE | BILL_BACK

    def settlement(self, customer_id: str, code: str) -> str | None:
        ct = self.types[code]
        if ct.category != "ALLOWANCE":
            return None
        return self.overrides.get((customer_id, code), ct.default_settlement or "OFF_INVOICE")

    def waterfall(self, row: PriceSheetRow, ship_to_specific: bool, pickup: bool) -> Waterfall:
        lines: list[WaterfallLine] = []
        net = Decimal("0")
        for code in self.order:
            ct = self.types[code]
            amount = row.conditions.get(code, Decimal("0"))
            applied, reason = True, None
            if ct.requires_pickup and not pickup:
                applied, reason = False, "applies only to customer pick-up orders"
            elif ct.excluded_on_pickup and pickup:
                applied, reason = False, "not charged on customer pick-up orders"
            settle = self.settlement(row.customer_id, code)
            if applied and settle == "BILL_BACK":
                applied, reason = False, "bill-back: settled outside the invoice"
            if amount == 0 and applied:
                reason = None
            if applied:
                net += ct.sign * amount
            lines.append(WaterfallLine(condition_code=code, description=ct.description, category=ct.category,
                                       sign=ct.sign, amount=amount, applied=applied,
                                       settlement=Settlement(settle) if settle else None,
                                       not_applied_reason=reason))
        return Waterfall(price_row_id=row_id(row), sheet_version=row.sheet_version, ship_to_specific=ship_to_specific,
                         uom=row.price_uom, valid_from=row.valid_from, valid_to=row.valid_to,
                         maintained_on=datetime.combine(row.maintained_on, datetime.min.time()),
                         lines=lines, expected_net=money(net))

    def net(self, row: PriceSheetRow, pickup: bool) -> Decimal:
        return self.waterfall(row, False, pickup).expected_net


class UomConverter:
    def __init__(self, md: MasterData):
        self.md = md

    def factor(self, material: str, from_uom: str, to_uom: str) -> Decimal:
        """How many `from_uom` units are in one `to_uom` unit, from SAP's MARM. Never guessed."""
        return self.md.units_per(material, to_uom) / self.md.units_per(material, from_uom)

    def price(self, material: str, price: Decimal, from_uom: str, to_uom: str) -> Decimal:
        return money(price * self.factor(material, from_uom, to_uom))

    def pack(self, material: str, case_uom: str = "CS") -> Decimal:
        return self.md.units_per(material, case_uom)


def customer_net(line: ParsedLine, material: str, conv: UomConverter, price_uom: str = "CS") -> Decimal:
    """The customer's net price per price UOM, as stated in the raw EDI: unit price minus allowances."""
    if line.sap_uom is None:
        raise ValueError(f"unknown UOM {line.uom_raw}")
    if line.unit_price is None:
        raise ValueError("the partner sent no price for this line")
    net = line.unit_price - sum((a.rate for a in line.allowances if a.off_invoice), Decimal("0"))
    return conv.price(material, net, line.sap_uom, price_uom) if line.sap_uom != price_uom else money(net)
