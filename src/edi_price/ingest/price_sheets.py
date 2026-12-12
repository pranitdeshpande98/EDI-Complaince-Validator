"""Sales price sheet reader (Excel). Data-quality issues are reported, never silently fixed."""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook
from pydantic import BaseModel

NAME = re.compile(r"price_sheet_v(\d+)_(\d{8})(_draft)?\.xlsx$")
REQUIRED = ["Bill-To", "Ship-To", "Material", "Price UOM", "Currency", "Valid From", "Valid To", "Maintained On"]


class PriceSheetRow(BaseModel):
    customer_id: str
    ship_to_id: str | None
    material: str
    gtin: str | None
    price_uom: str
    currency: str
    conditions: dict[str, Decimal]
    valid_from: date
    valid_to: date
    maintained_on: date
    maintained_by: str | None
    change_reason: str | None
    agreement_ref: str | None
    sheet_version: int
    excel_row: int


class SheetIssue(BaseModel):
    excel_row: int
    column: str
    problem: str


class PriceSheet(BaseModel):
    file_name: str
    version: int
    sheet_date: date
    is_draft: bool
    rows: list[PriceSheetRow]
    issues: list[SheetIssue]


def _as_date(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str) and v:
        return date.fromisoformat(v[:10])
    return None


def read_price_sheet(path: Path, condition_codes: list[str]) -> PriceSheet:
    m = NAME.search(path.name)
    if not m:
        raise ValueError(f"unexpected price sheet name {path.name}")
    version, stamp, draft = int(m.group(1)), m.group(2), bool(m.group(3))
    ws = load_workbook(path, read_only=True, data_only=True).active
    it = ws.iter_rows(values_only=True)
    header = [str(h).strip() if h is not None else "" for h in next(it)]
    missing = [c for c in REQUIRED + condition_codes if c not in header]
    if missing:
        raise ValueError(f"{path.name}: missing columns {missing}")
    col = {h: i for i, h in enumerate(header)}
    rows: list[PriceSheetRow] = []
    issues: list[SheetIssue] = []
    for n, r in enumerate(it, start=2):
        if r is None or all(v is None for v in r):
            continue
        conds: dict[str, Decimal] = {}
        bad = False
        for c in condition_codes:
            v = r[col[c]]
            try:
                conds[c] = Decimal(str(v if v is not None else 0)).quantize(Decimal("0.01"))
            except InvalidOperation:
                issues.append(SheetIssue(excel_row=n, column=c, problem=f"not a number: {v!r}"))
                bad = True
            else:
                if conds[c] < 0:
                    issues.append(SheetIssue(excel_row=n, column=c, problem="negative amount"))
        vf, vt, mo = (_as_date(r[col["Valid From"]]), _as_date(r[col["Valid To"]]), _as_date(r[col["Maintained On"]]))
        for name, v in (("Valid From", vf), ("Valid To", vt), ("Maintained On", mo)):
            if v is None:
                issues.append(SheetIssue(excel_row=n, column=name, problem="missing or invalid date"))
                bad = True
        if not bad and vt < vf:
            issues.append(SheetIssue(excel_row=n, column="Valid To", problem="before Valid From"))
            bad = True
        if bad:
            continue

        def s(name: str, r=r) -> str | None:
            v = r[col[name]] if name in col else None
            return str(v).strip() if v not in (None, "") else None

        rows.append(PriceSheetRow(
            customer_id=s("Bill-To"), ship_to_id=s("Ship-To"), material=s("Material"), gtin=s("GTIN"),
            price_uom=s("Price UOM"), currency=s("Currency"), conditions=conds, valid_from=vf, valid_to=vt,
            maintained_on=mo, maintained_by=s("Maintained By"), change_reason=s("Change Reason"),
            agreement_ref=s("Agreement Ref"), sheet_version=version, excel_row=n))
    sheet_date = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]))
    return PriceSheet(file_name=path.name, version=version, sheet_date=sheet_date, is_draft=draft,
                      rows=rows, issues=issues)
