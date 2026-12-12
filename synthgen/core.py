"""Shared helpers and the generator configuration. synthgen is NEVER imported by src/edi_price."""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
END_OF_TIME = date(2027, 12, 31)

ROOT_CAUSES = [
    "UOM_MISMATCH", "MISSING_TARIFF", "EXPIRED_OR_MISSING_ALLOWANCE", "ALLOWANCE_APPLICABILITY",
    "ALLOWANCE_DROPPED_IN_MAPPING", "MAPPING_ERROR_OTHER", "ROUNDING",
    "PRICE_MAINTAINED_AFTER_ORDER", "CUSTOMER_ERROR",
]

DEFAULT_MIX = {
    "UOM_MISMATCH": 0.15, "MISSING_TARIFF": 0.15, "EXPIRED_OR_MISSING_ALLOWANCE": 0.15,
    "ALLOWANCE_APPLICABILITY": 0.10, "ALLOWANCE_DROPPED_IN_MAPPING": 0.10,
    "MAPPING_ERROR_OTHER": 0.05, "ROUNDING": 0.05, "PRICE_MAINTAINED_AFTER_ORDER": 0.10,
    "CUSTOMER_ERROR": 0.15,
}

RECOMMENDED_ACTION = {
    "UOM_MISMATCH": "CONTACT_CUSTOMER", "MISSING_TARIFF": "CONTACT_CUSTOMER",
    "EXPIRED_OR_MISSING_ALLOWANCE": "CONTACT_CUSTOMER", "ALLOWANCE_APPLICABILITY": "CONTACT_CUSTOMER",
    "ALLOWANCE_DROPPED_IN_MAPPING": "FIX_CLEO_MAP", "MAPPING_ERROR_OTHER": "FIX_CLEO_MAP",
    "ROUNDING": "RELEASE_AS_IS", "PRICE_MAINTAINED_AFTER_ORDER": "CONTACT_CUSTOMER",
    "CUSTOMER_ERROR": "CONTACT_CUSTOMER",
}


@dataclass
class GenConfig:
    seed: int = 42
    start: date = date(2026, 6, 1)
    days: int = 182
    pos_per_day: int = 150
    mismatch_rate: float = 0.065
    multi_cause_share: float = 0.10
    escalation_po_rate: float = 0.004       # POs with unknown ship-to DUNS / unpriced material
    duplicate_file_rate: float = 0.01
    revised_po_rate: float = 0.005
    near_miss_rate: float = 0.005
    tolerance: Decimal = CENT
    mix: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_MIX))
    dev_size: int = 150
    test_size: int = 100
    clean_size: int = 100

    @property
    def end(self) -> date:
        return self.start + timedelta(days=self.days - 1)

    @property
    def history_start(self) -> date:
        return self.start - timedelta(days=31)


def money(x) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


def rand_money(rng: random.Random, lo: float, hi: float, step: float = 0.05) -> Decimal:
    n = int(round((hi - lo) / step))
    return money(lo + step * rng.randint(0, n))


def gtin_check_digit(body: str) -> str:
    """GS1 mod-10 check digit for a GTIN body (without the check digit)."""
    total = 0
    for i, ch in enumerate(reversed(body)):
        total += int(ch) * (3 if i % 2 == 0 else 1)
    return str((10 - total % 10) % 10)


def dt(d: date, hour: int, minute: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute)


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)
