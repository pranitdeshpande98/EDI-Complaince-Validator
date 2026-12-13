"""Readers for the ABAP CSV exports: blocked orders, billing-ready lines, master data."""
from __future__ import annotations

import csv
import re
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, field_validator

STAMP = re.compile(r"_(\d{8})(?:_(\d{4}))?")


class ExportError(ValueError):
    pass


class BlockedLine(BaseModel):
    sales_order: str
    item: str
    customer_po: str
    po_date: date
    sold_to: str
    ship_to: str
    order_created_on: datetime
    pricing_date: date
    material: str
    customer_material: str | None
    gtin: str | None
    order_qty: Decimal
    sales_uom: str
    net_price: Decimal
    customer_expected_price: Decimal | None
    price_unit: Decimal
    price_uom: str
    net_value: Decimal
    currency: str
    delivery_block: str
    shipping_condition: str | None
    requested_ship_date: date | None
    idoc_number: str | None
    manual_price_change: bool

    @field_validator("customer_material", "gtin", "shipping_condition", "idoc_number", mode="before")
    @classmethod
    def _blank(cls, v):
        return v or None

    @field_validator("customer_expected_price", "requested_ship_date", mode="before")
    @classmethod
    def _blank_none(cls, v):
        return v or None

    @field_validator("manual_price_change", mode="before")
    @classmethod
    def _yn(cls, v):
        return str(v).upper() in ("Y", "X", "TRUE", "1")

    @property
    def line_no(self) -> int:
        return int(self.item) // 10

    @property
    def is_pickup(self) -> bool:
        return self.shipping_condition == "02"


class BillingLine(BaseModel):
    sales_order: str
    item: str
    customer_po: str
    sold_to: str
    delivery: str
    goods_issue_date: date
    billing_doc: str | None
    billing_date: date | None
    billed_qty: Decimal
    uom: str
    billed_net_price: Decimal
    billed_net_value: Decimal
    was_blocked: bool
    block_released_at: datetime | None
    released_by: str | None

    @field_validator("billing_doc", "billing_date", "block_released_at", "released_by", mode="before")
    @classmethod
    def _blank(cls, v):
        return v or None

    @field_validator("was_blocked", mode="before")
    @classmethod
    def _yn(cls, v):
        return str(v).upper() in ("Y", "X", "TRUE", "1")


def _read(path: Path, model: type[BaseModel]) -> list:
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        expected = set(model.model_fields)
        got = set(reader.fieldnames or [])
        if not expected <= got:
            raise ExportError(f"{path.name}: missing columns {sorted(expected - got)}")
        return [model.model_validate(row) for row in reader]


class ARDeduction(BaseModel):
    """A customer short-pay from the AR export (FI), with its reason code."""
    customer_id: str
    customer_po: str
    sales_order: str
    item: str
    invoice_date: date
    deduction_date: date
    deducted_amount: Decimal
    reason_code: str


class Contact(BaseModel):
    """Customer contact person (KNVK-like). Only approved contacts can receive price emails."""
    contact_id: str
    customer_id: str
    name: str
    email: str
    role: str
    approved_for_price_email: bool

    @field_validator("approved_for_price_email", mode="before")
    @classmethod
    def _yn(cls, v):
        return str(v).upper() in ("Y", "X", "TRUE", "1")


def read_ar_deductions(path: Path) -> list[ARDeduction]:
    return _read(path, ARDeduction)


def read_blocked(path: Path) -> list[BlockedLine]:
    return _read(path, BlockedLine)


def read_billing(path: Path) -> list[BillingLine]:
    return _read(path, BillingLine)


def export_kind(path: Path) -> str:
    n = path.name
    if n.startswith("blocked_orders_"):
        return "SAP_BLOCKED"
    if n.startswith("billing_ready_"):
        return "SAP_BILLING"
    if n.startswith("master_"):
        return "SAP_MASTER"
    if n.startswith("ar_deductions_"):
        return "SAP_AR"
    raise ExportError(f"unknown export file {n}")


class MasterData:
    """Latest master data snapshot: EDPAR, KNA1, KNVP, KNMT, MARA, MARM."""

    def __init__(self, folder: Path):
        stamps = sorted({STAMP.search(p.name).group(1) for p in folder.glob("master_*_*.csv")})
        if not stamps:
            raise ExportError("no master data export found")
        self.as_of = stamps[-1]

        def rows(table: str) -> list[dict]:
            with (folder / f"master_{self.as_of}_{table}.csv").open(newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))

        self.edpar = {(r["external_id"], r["partner_function"]): r for r in rows("edpar")}
        self.names = {r["kunnr"]: r["name"] for r in rows("kna1")}
        self.ship_tos: dict[str, set[str]] = {}
        for r in rows("knvp"):
            self.ship_tos.setdefault(r["sold_to"], set()).add(r["ship_to"])
        self.knmt = {(r["customer_id"], r["customer_item"]): r["material"] for r in rows("knmt")}
        knvk = folder / f"master_{self.as_of}_knvk.csv"
        self.contacts: dict[str, list[Contact]] = {}
        if knvk.exists():
            for c in _read(knvk, Contact):
                self.contacts.setdefault(c.customer_id, []).append(c)
        mara = rows("mara")
        self.materials = {r["material"]: r for r in mara}
        self.by_gtin = {r["gtin"]: r["material"] for r in mara if r["gtin"]}
        self.conversions = {(r["material"], r["alt_uom"]): Decimal(r["numerator"]) / Decimal(r["denominator"])
                            for r in rows("marm")}

    def units_per(self, material: str, uom: str) -> Decimal:
        """Base units (EA) per `uom`. Raises KeyError when SAP has no conversion: never guessed."""
        if uom == self.materials[material]["base_uom"]:
            return Decimal(1)
        return self.conversions[(material, uom)]
