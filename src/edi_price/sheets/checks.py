"""Deterministic price-sheet checks (A1). Each check produces a candidate finding on an Excel row.

The sheet review agent explains and prioritises these candidates; it never invents new rows or numbers.
"""
from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import numpy as np
from sklearn.ensemble import IsolationForest

from edi_price.evidence.documents import Document
from edi_price.ingest.price_sheets import PriceSheet, PriceSheetRow
from edi_price.ingest.sap_exports import MasterData

BIG_CHANGE_PCT = Decimal("20")          # ZOKG change vs the same row in the last approved sheet


@dataclass
class Candidate:
    finding_type: str                   # SheetFindingType value
    severity: str                       # INFO | WARN | HIGH
    row: PriceSheetRow
    detail: str
    numbers: dict[str, Decimal] = field(default_factory=dict)
    evidence_keys: list[str] = field(default_factory=list)

    @property
    def customer_id(self) -> str:
        return self.row.customer_id


def _key(r: PriceSheetRow) -> tuple:
    return (r.customer_id, r.ship_to_id, r.material)


def _overlaps(a: PriceSheetRow, b: PriceSheetRow) -> bool:
    return a.valid_from <= b.valid_to and b.valid_from <= a.valid_to


class SheetChecker:
    def __init__(self, md: MasterData, docs: list[Document], approved: list[PriceSheet]):
        self.md = md
        self.approved = sorted((s for s in approved if not s.is_draft), key=lambda s: s.version)
        self.tariffs = [(d.effective_from, date.fromisoformat(d.meta.get("published_on") or str(d.effective_from)), d)
                        for d in docs if d.doc_type == "TARIFF_NOTICE" and d.effective_from]
        self.deals = [d for d in docs if d.doc_type == "DEAL_LETTER"]
        self.model, self.feature_stats = self._train_anomaly_model()

    # ------------------------------------------------------------------ helpers
    def previous_approved(self, draft: PriceSheet) -> PriceSheet | None:
        older = [s for s in self.approved if s.version < draft.version]
        return older[-1] if older else None

    def _tariff_from(self, material: str, known_on: date) -> tuple[date, str] | None:
        """Earliest tariff on this material that had been published by `known_on` (the sheet date)."""
        hits = sorted((eff, d.doc_key) for eff, pub, d in self.tariffs if f"| {material} |" in d.text and pub <= known_on)
        return hits[0] if hits else None

    def _deal_covers(self, row: PriceSheetRow, code: str) -> str | None:
        for d in self.deals:
            if (d.customer_id == row.customer_id and f"({code})" in d.text and f"| {row.material} |" in d.text
                    and d.effective_from and d.effective_to
                    and d.effective_from <= row.valid_to and row.valid_from <= d.effective_to):
                return d.doc_key
        return None

    # ------------------------------------------------------------- anomaly model
    @staticmethod
    def _features(rows: list[PriceSheetRow]) -> np.ndarray:
        by_mat: dict[str, list[float]] = {}
        by_cust_f: dict[str, list[float]] = {}
        for r in rows:
            by_mat.setdefault(r.material, []).append(float(r.conditions["ZOKG"]))
            by_cust_f.setdefault(r.customer_id, []).append(float(r.conditions["ZOKF"]))
        med_m = {k: statistics.median(v) for k, v in by_mat.items()}
        med_f = {k: statistics.median(v) for k, v in by_cust_f.items()}
        feats = []
        for r in rows:
            g, f = float(r.conditions["ZOKG"]), float(r.conditions["ZOKF"])
            allow = sum(float(r.conditions[c]) for c in ("C310", "A260", "D240", "F340"))
            feats.append([math.log(max(g, 0.01) / max(med_m[r.material], 0.01)),
                          math.log(max(f, 0.01) / max(med_f[r.customer_id], 0.01)),
                          allow / max(g, 0.01)])
        return np.array(feats)

    def _train_anomaly_model(self):
        rows = [r for s in self.approved for r in s.rows]
        if len(rows) < 50:
            return None, None
        x = self._features(rows)
        model = IsolationForest(n_estimators=200, contamination="auto", random_state=0).fit(x)
        scores = model.score_samples(x)
        return model, {"p01": float(np.percentile(scores, 1)), "rows": len(rows)}

    def anomaly_scores(self, sheet: PriceSheet) -> dict[int, float]:
        """Excel row -> how unusual (higher = more unusual), relative to the approved history."""
        if self.model is None or not sheet.rows:
            return {}
        s = self.model.score_samples(self._features(sheet.rows))
        return {r.excel_row: round(float(-v), 4) for r, v in zip(sheet.rows, s, strict=True)}

    # -------------------------------------------------------------------- checks
    def check(self, draft: PriceSheet) -> list[Candidate]:
        out: list[Candidate] = []
        for issue in draft.issues:
            dummy = next((r for r in draft.rows if r.excel_row == issue.excel_row), None)
            if dummy:
                out.append(Candidate("DATA_QUALITY", "WARN", dummy, f"{issue.column}: {issue.problem}"))

        prev = self.previous_approved(draft)
        prev_rows = {(_key(r), r.valid_from): r for r in prev.rows} if prev else {}
        prev_by_key: dict[tuple, list[PriceSheetRow]] = {}
        for r in (prev.rows if prev else []):
            prev_by_key.setdefault(_key(r), []).append(r)

        by_key: dict[tuple, list[PriceSheetRow]] = {}
        for r in draft.rows:
            by_key.setdefault(_key(r), []).append(r)

        for r in draft.rows:
            # unknown ship-to
            if r.ship_to_id and r.ship_to_id not in self.md.ship_tos.get(r.customer_id, set()):
                out.append(Candidate("UNKNOWN_SHIP_TO", "HIGH", r,
                                     f"Ship-to {r.ship_to_id} is not a ship-to of customer {r.customer_id} in SAP"))
            # missing tariff
            t = self._tariff_from(r.material, draft.sheet_date)
            if t and r.valid_to >= t[0] and r.conditions["ZOKT"] == 0:
                out.append(Candidate("MISSING_CONDITION", "HIGH", r,
                                     f"ZOKT is 0 but a tariff applies to material {r.material} from {t[0]}",
                                     {"ZOKT": r.conditions["ZOKT"]}, [t[1]]))
            # allowance with no deal letter
            for code in ("C310", "A260"):
                if r.conditions[code] > 0 and not self._deal_covers(r, code):
                    out.append(Candidate("EXPIRED_ALLOWANCE_STILL_PRESENT", "HIGH", r,
                                         f"{code} {r.conditions[code]} has no deal letter covering "
                                         f"{r.valid_from} to {r.valid_to}", {code: r.conditions[code]}))
            # big change vs the same row in the previous approved sheet
            old = prev_rows.get((_key(r), r.valid_from))
            if old is None:
                cands = [o for o in prev_by_key.get(_key(r), []) if _overlaps(o, r)]
                old = cands[-1] if cands else None
            if old is not None and old.conditions["ZOKG"] > 0:
                pct = (r.conditions["ZOKG"] - old.conditions["ZOKG"]) / old.conditions["ZOKG"] * 100
                if abs(pct) > BIG_CHANGE_PCT:
                    out.append(Candidate("BIG_CHANGE", "HIGH", r,
                                         f"ZOKG {old.conditions['ZOKG']} -> {r.conditions['ZOKG']} "
                                         f"({pct.quantize(Decimal('0.1'))}%) vs approved v{prev.version}",
                                         {"old_ZOKG": old.conditions["ZOKG"], "new_ZOKG": r.conditions["ZOKG"],
                                          "pct_change": pct.quantize(Decimal("0.1"))}))

        # overlapping validity on the same key
        for rows in by_key.values():
            rows = sorted(rows, key=lambda x: (x.valid_from, x.excel_row))
            for a, b in zip(rows, rows[1:], strict=False):
                if _overlaps(a, b):
                    out.append(Candidate("OVERLAPPING_DATES", "HIGH", b,
                                         f"Excel rows {a.excel_row} and {b.excel_row} are both valid "
                                         f"{max(a.valid_from, b.valid_from)} to {min(a.valid_to, b.valid_to)}",
                                         {"row_a_ZOKG": a.conditions["ZOKG"], "row_b_ZOKG": b.conditions["ZOKG"]},
                                         [f"row:{a.excel_row}"]))

        # anomaly model: flag rows far outside the approved history not already flagged
        scores = self.anomaly_scores(draft)
        flagged = {c.row.excel_row for c in out}
        # a row carried over unchanged from the last approved sheet was already reviewed: do not re-flag it
        unchanged = {(_key(r), r.valid_from, r.valid_to, tuple(sorted(r.conditions.items())))
                     for r in (prev.rows if prev else [])}
        if scores and self.feature_stats:
            cut = -self.feature_stats["p01"]
            for r in draft.rows:
                if (_key(r), r.valid_from, r.valid_to, tuple(sorted(r.conditions.items()))) in unchanged:
                    continue
                if r.excel_row not in flagged and scores.get(r.excel_row, 0) > cut + 0.08:
                    out.append(Candidate("ANOMALY", "WARN", r, f"unusual compared with approved history "
                                         f"(score {scores[r.excel_row]})", {"anomaly_score": Decimal(str(scores[r.excel_row]))}))
        return out
