"""Price store built from APPROVED price sheets (drafts are for review only).

Rows from all versions are merged per key and valid-from; the newest version wins, because it holds the
latest knowledge of each row's valid-to. A key is (bill-to, ship-to or None, material).
"""
from __future__ import annotations

import uuid
from datetime import date, timedelta
from pathlib import Path

from edi_price.ingest.price_sheets import PriceSheet, PriceSheetRow, read_price_sheet

NS = uuid.UUID("6f1d3b1e-6a43-4c1c-9a8e-7d6d2b5f0e11")


def row_id(row: PriceSheetRow) -> uuid.UUID:
    return uuid.uuid5(NS, f"{row.customer_id}|{row.ship_to_id or ''}|{row.material}|{row.valid_from.isoformat()}")


class PriceStore:
    def __init__(self, sheets: list[PriceSheet]):
        approved = sorted((s for s in sheets if not s.is_draft), key=lambda s: s.version)
        if not approved:
            raise ValueError("no approved price sheet")
        self.latest_version = approved[-1].version
        merged: dict[tuple, dict[date, PriceSheetRow]] = {}
        for sheet in approved:
            for r in sheet.rows:
                merged.setdefault((r.customer_id, r.ship_to_id, r.material), {})[r.valid_from] = r
        self._rows = {k: sorted(v.values(), key=lambda r: r.valid_from) for k, v in merged.items()}
        self._ship_rows: dict[tuple[str, str], list[str]] = {}
        for (cid, sid, mat) in self._rows:
            if sid:
                self._ship_rows.setdefault((cid, mat), []).append(sid)

    @classmethod
    def from_folder(cls, folder: Path, condition_codes: list[str]) -> PriceStore:
        sheets = [read_price_sheet(p, condition_codes) for p in sorted(folder.glob("price_sheet_v*.xlsx"))]
        return cls(sheets)

    def _covering(self, key: tuple, d: date) -> PriceSheetRow | None:
        for r in self._rows.get(key, []):
            if r.valid_from <= d <= r.valid_to:
                return r
        return None

    def lookup(self, customer_id: str, ship_to_id: str | None, material: str, d: date) -> tuple[PriceSheetRow, bool] | None:
        """Ship-to row first, then the blank (all ship-tos) row. None = no price → escalate."""
        if ship_to_id:
            r = self._covering((customer_id, ship_to_id, material), d)
            if r:
                return r, True
        r = self._covering((customer_id, None, material), d)
        return (r, False) if r else None

    def previous(self, row: PriceSheetRow) -> PriceSheetRow | None:
        rows = self._rows[(row.customer_id, row.ship_to_id, row.material)]
        earlier = [r for r in rows if r.valid_from < row.valid_from]
        return earlier[-1] if earlier else None

    def history(self, customer_id: str, ship_to_id: str | None, material: str,
                date_from: date, date_to: date) -> list[PriceSheetRow]:
        rows = self._rows.get((customer_id, ship_to_id, material), [])
        return [r for r in rows if r.valid_to >= date_from and r.valid_from <= date_to]

    def recently_ended(self, row: PriceSheetRow, d: date, days: int = 21) -> list[PriceSheetRow]:
        """Rows of the same key that ended within `days` before `d` (expired deals)."""
        rows = self._rows[(row.customer_id, row.ship_to_id, row.material)]
        return [r for r in rows if d - timedelta(days=days) <= r.valid_to < d]

    def other_location_rows(self, customer_id: str, ship_to_id: str | None, material: str,
                            d: date) -> list[tuple[str | None, PriceSheetRow]]:
        """Rows the customer may have confused: other ship-tos' rows and the blank row."""
        out = []
        for sid in sorted(self._ship_rows.get((customer_id, material), [])):
            if sid != ship_to_id:
                r = self._covering((customer_id, sid, material), d)
                if r:
                    out.append((sid, r))
        if ship_to_id in self._ship_rows.get((customer_id, material), []):
            r = self._covering((customer_id, None, material), d)
            if r:
                out.append((None, r))
        return out
