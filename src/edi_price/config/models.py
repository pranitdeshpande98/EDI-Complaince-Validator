"""Configuration models: condition types, partner configs, customer configs.

These Pydantic models are the single source of truth; `config/schemas/*.schema.json` is generated
from them (`python -m edi_price.config.models`) and checked in CI.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ELEMENT_REF = re.compile(r"^[A-Z][A-Z0-9]{1,2}\.\d{2}$")   # e.g. BEG.03, G68.05
CONDITION_CODES = {"ZOKG", "ZOKF", "ZOKT", "F340", "C310", "A260", "D240"}
ALLOWANCE_CODES = {"F340", "C310", "A260", "D240"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Condition types
# ---------------------------------------------------------------------------
class ConditionType(_Strict):
    code: str
    description: str
    category: Literal["BASE", "FREIGHT", "TARIFF", "ALLOWANCE"]
    sign: Literal[-1, 1]
    keyed_by_ship_to: bool = False
    default_settlement: Literal["OFF_INVOICE", "BILL_BACK"] | None = None
    requires_pickup: bool = False          # F340
    excluded_on_pickup: bool = False       # ZOKF

    @field_validator("code")
    @classmethod
    def _known(cls, v: str) -> str:
        if v not in CONDITION_CODES:
            raise ValueError(f"unknown condition code {v}")
        return v


class ConditionTypes(_Strict):
    condition_types: list[ConditionType]


# ---------------------------------------------------------------------------
# Partner configs
# ---------------------------------------------------------------------------
class IsaSender(_Strict):
    qualifier: str = Field(pattern=r"^\d{2}$|^ZZ$")
    id: str = Field(min_length=1, max_length=15)


class SoldTo(_Strict):
    customer_id: str = Field(pattern=r"^\d{6}$")
    name: str


class HeaderMap(_Strict):
    po_number: str
    po_date: str
    ship_to_qualifier: str = "ST"
    bill_to_qualifier: str = "BT"
    duns_qualifier: str = "1"

    @field_validator("po_number", "po_date")
    @classmethod
    def _ref(cls, v: str) -> str:
        if not ELEMENT_REF.match(v):
            raise ValueError(f"element reference must look like BEG.03, got {v}")
        return v


class LineMap(_Strict):
    segment: Literal["PO1", "G68"]
    qty: str
    uom: str
    unit_price: str
    product_qualifier: str
    product_id: str
    # GTIN-14, buyer item (KNMT), vendor item (material), UPC-12, UPC case code, EAN-13. The parser looks for
    # this qualifier among the PO1 product pairs, because partners send the pairs in varying order.
    product_id_type: Literal["UK", "IN", "VN", "UP", "UA", "EN"]
    price_basis: str | None = None


class AllowanceMap(_Strict):
    segment: Literal["SAC", "G72"]
    location: Literal["line", "header"] = "line"
    code: str
    rate: str
    uom: str
    amount_type: Literal["RATE_PER_UOM", "TOTAL"] = "RATE_PER_UOM"
    indicator: str | None = None                 # e.g. SAC.01: A allowance, C charge, N information only
    total: str | None = None                     # e.g. SAC.05: line total, used when no per-unit rate is sent
    total_decimals: int = Field(default=2, ge=0, le=4)   # X12 N2: 11772 means 117.72
    handling: str | None = None                  # e.g. G72.02 or SAC.12 (method of handling)
    off_invoice_handling: list[str] = ["02"]     # handling codes that reduce the invoice; others (01 bill back) do not
    code_map: dict[str, str]

    @field_validator("code_map")
    @classmethod
    def _targets(cls, v: dict[str, str]) -> dict[str, str]:
        bad = {t for t in v.values() if t not in ALLOWANCE_CODES}
        if bad:
            raise ValueError(f"code_map targets must be allowance conditions, got {bad}")
        return v


class PickupIndicator(_Strict):
    segment: str
    element: str
    values: list[str]


class Ack855(_Strict):
    supported: bool = False
    accepts_price_change_status: bool = False


class Thresholds(_Strict):
    rounding: Decimal = Decimal("0.01")
    review_amount_usd: Decimal = Decimal("1000")
    min_confidence: float = Field(default=0.75, ge=0, le=1)
    partner_file_timeout_hours: int = Field(default=4, ge=1, le=72)


class PartnerConfig(_Strict):
    partner_id: str = Field(pattern=r"^[a-z][a-z0-9_]{2,30}$")
    name: str
    version: int = Field(ge=1)
    doc_type: Literal["850", "875"]
    x12_version: str
    isa_sender: IsaSender
    gs_id: str
    sold_to: list[SoldTo] = Field(min_length=1)
    header: HeaderMap
    lines: LineMap
    uom_map: dict[str, str]
    price_basis: Literal["per_case", "per_each"] = "per_case"
    allowances: AllowanceMap
    pickup_indicator: PickupIndicator
    ack_855: Ack855 = Ack855()
    thresholds: Thresholds = Thresholds()
    quirks: list[str] = []


def load_condition_types(path: Path) -> ConditionTypes:
    import yaml
    return ConditionTypes.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_partner_configs(directory: Path) -> dict[str, PartnerConfig]:
    """Load and validate every partner YAML. Invalid config = error (partner files get quarantined)."""
    import yaml
    configs: dict[str, PartnerConfig] = {}
    for f in sorted(directory.glob("*.yaml")):
        cfg = PartnerConfig.model_validate(yaml.safe_load(f.read_text(encoding="utf-8")))
        if cfg.partner_id in configs:
            raise ValueError(f"duplicate partner_id {cfg.partner_id}")
        configs[cfg.partner_id] = cfg
    sold_to = [s.customer_id for c in configs.values() for s in c.sold_to]
    if len(sold_to) != len(set(sold_to)):
        raise ValueError("a sold-to belongs to more than one partner")
    isa = [(c.isa_sender.qualifier, c.isa_sender.id) for c in configs.values()]
    if len(isa) != len(set(isa)):
        raise ValueError("two partners share an ISA sender")
    return configs


def write_json_schemas(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, model in {"partner_config": PartnerConfig, "condition_types": ConditionTypes}.items():
        (out_dir / f"{name}.schema.json").write_text(
            json.dumps(model.model_json_schema(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    write_json_schemas(Path("config/schemas"))
