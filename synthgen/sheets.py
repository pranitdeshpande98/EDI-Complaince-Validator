"""Sales price sheet versions (Excel).

Each version is written as the APPROVED workbook (what SAP received). From version 3 on, a DRAFT copy
with three seeded errors is also written: that is what the price-sheet review agent (A1) inspects.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from synthgen.master import Master
from synthgen.pricing import CODES, PriceBook

HEADER = ["Bill-To", "Ship-To", "Material", "GTIN", "Price UOM", "Currency", *CODES,
          "Valid From", "Valid To", "Maintained On", "Maintained By", "Change Reason", "Agreement Ref"]
FIXED_TS = datetime(2026, 1, 1)
SEEDED_ERRORS = ["BIG_CHANGE", "OVERLAPPING_DATES", "MISSING_CONDITION", "EXPIRED_ALLOWANCE_STILL_PRESENT",
                 "UNKNOWN_SHIP_TO"]


def write_sheets(master: Master, book: PriceBook, out: Path, rng: random.Random) -> list[dict]:
    folder = out / "inbox" / "price_sheets"
    folder.mkdir(parents=True, exist_ok=True)
    labels: list[dict] = []
    tariffed: dict[str, object] = {}                 # material -> date the first tariff notice was published
    for e in sorted((e for e in book.events if e.kind == "TARIFF"), key=lambda e: e.maintained_on):
        for m in e.amounts:
            tariffed.setdefault(m, e.maintained_on)
    for v, vdate in enumerate(book.sheet_versions(), start=1):
        rows = []
        for s in book.sheet_rows(vdate):
            rows.append([s.customer_id, s.ship_to_id or "", s.material, master.materials[s.material].gtin, "CS",
                         "USD", *[float(s.conditions[c]) for c in CODES], s.valid_from, s.valid_to,
                         s.maintained_on, "SALES01", s.reason, f"AGR-{s.customer_id}"])
        name = f"price_sheet_v{v:02d}_{vdate:%Y%m%d}"
        _save(rows, folder / f"{name}.xlsx")                      # approved: what was uploaded to SAP
        if v > 2:                                                 # draft: what Sales submitted for review
            draft = [list(r) for r in rows]
            seeded = []
            for kind in rng.sample(SEEDED_ERRORS, 3):
                known = {m for m, pub in tariffed.items() if pub <= vdate}   # a reviewer can only know published tariffs
                seeded += _seed_error(kind, draft, v, rng, known)
            for lb in seeded:            # row numbers are taken AFTER all edits (an inserted row shifts the rest)
                row_obj = lb.pop("row")
                lb["excel_row"] = next(i for i, r in enumerate(draft) if r is row_obj) + 2
                labels.append({**lb, "file": f"{name}_draft.xlsx"})
            _save(draft, folder / f"{name}_draft.xlsx")
    return labels


def _save(rows: list[list], path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Prices"
    ws.append(HEADER)
    for r in rows:
        ws.append(r)
    wb.properties.created = wb.properties.modified = FIXED_TS
    wb.save(path)


def _seed_error(kind: str, rows: list[list], version: int, rng: random.Random, tariffed: set[str]) -> list[dict]:
    zokg, zokt, c310 = HEADER.index("ZOKG"), HEADER.index("ZOKT"), HEADER.index("C310")
    vf, vt = HEADER.index("Valid From"), HEADER.index("Valid To")
    i = rng.randrange(len(rows))
    r = rows[i]
    if kind == "BIG_CHANGE":
        r[zokg] = round(r[zokg] * 10, 2)                         # decimal-point typo
    elif kind == "OVERLAPPING_DATES":
        dup = list(r)
        dup[vf] = r[vf] - timedelta(days=7)
        dup[zokg] = float(Decimal(str(r[zokg])) + Decimal("0.75"))
        rows.insert(i + 1, dup)
    elif kind == "MISSING_CONDITION":
        cands = [k for k, row in enumerate(rows) if row[2] in tariffed and row[zokt] > 0]
        if not cands:
            return []
        i = rng.choice(cands)
        rows[i][zokt] = 0.0
    elif kind == "EXPIRED_ALLOWANCE_STILL_PRESENT":
        cands = [k for k, row in enumerate(rows) if row[c310] == 0 and row[vt].year < 2027]
        if not cands:
            return []
        i = rng.choice(cands)
        rows[i][c310] = 1.25
        rows[i][HEADER.index("Change Reason")] = "PROMO"
    elif kind == "UNKNOWN_SHIP_TO":
        r[1] = "29999999"
    return [{"sheet_version": version, "row": rows[i], "finding_type": kind}]
