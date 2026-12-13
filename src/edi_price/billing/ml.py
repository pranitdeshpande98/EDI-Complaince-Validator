"""ML deduction-risk model, shown beside the rule score (it never drives the flags).

A working ML lifecycle on the billing flags: time-based train/test split, a versioned artifact with its
metrics, and a drift check (PSI). It trains on generated outcomes, so its numbers describe the pipeline,
not real-world prediction quality.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from edi_price.billing.check import DEDUCTION_LAG_DAYS, BillingFlag

FEATURES = ["log_variance_usd", "variance_pct", "customer_rate", "was_blocked", "log_billed_value_usd"]
PSI_ALERT = 0.2


def vector(f: BillingFlag) -> list[float]:
    x = f.features
    return [math.log1p(x["variance_usd"]), x["variance_pct"], x["customer_rate"], float(x["was_blocked"]),
            math.log1p(x["billed_value_usd"])]


def outcomes(flags: list[BillingFlag], deducted_keys: set[tuple], data_end: date) -> tuple[list, list]:
    """Over-billed flags whose outcome is known (invoice old enough, or already deducted)."""
    xs, ys = [], []
    for f in flags:
        if f.kind != "OVERBILLED" or f.deadline is None or not f.features.get("has_history"):
            continue                    # warm-up lines carry only the prior rate; they would teach drift
        hit = f.key in deducted_keys
        if hit or f.deadline.date() <= data_end - timedelta(days=DEDUCTION_LAG_DAYS):
            xs.append(f)
            ys.append(int(hit))
    return xs, ys


def psi(expected: np.ndarray, actual: np.ndarray, bins: int = 10) -> float:
    """Population stability index of one feature (train vs recent)."""
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))
    if len(edges) < 3:
        return 0.0
    e = np.histogram(expected, edges)[0] / len(expected)
    a = np.histogram(np.clip(actual, edges[0], edges[-1]), edges)[0] / max(1, len(actual))
    e, a = np.clip(e, 1e-4, None), np.clip(a, 1e-4, None)
    return float(np.sum((a - e) * np.log(a / e)))


def dollar_capture(scores: list[float], flags: list[BillingFlag], ys: list[int], top: float = 0.2) -> float:
    """Share of deducted dollars among the top `top` share of lines ranked by score."""
    amounts = [float(f.variance_usd) * y for f, y in zip(flags, ys, strict=True)]
    total = sum(amounts)
    if not total:
        return 0.0
    order = sorted(range(len(scores)), key=lambda i: -scores[i])[: max(1, int(len(scores) * top))]
    return round(sum(amounts[i] for i in order) / total, 4)


@dataclass
class TrainedModel:
    version: str
    model: object
    meta: dict

    def score(self, f: BillingFlag) -> float:
        return float(self.model.predict_proba([vector(f)])[0][1])


def train(flags: list[BillingFlag], deducted_keys: set[tuple], data_end: date, out_dir: Path,
          train_share: float = 0.7) -> TrainedModel:
    """Train on the earliest `train_share` of known outcomes (by billing deadline), test on the rest."""
    xs, ys = outcomes(flags, deducted_keys, data_end)
    order = sorted(range(len(xs)), key=lambda i: xs[i].deadline)
    cut = int(len(order) * train_share)
    tr, te = order[:cut], order[cut:]
    if len({ys[i] for i in tr}) < 2:
        raise ValueError("need both outcomes in the training window")
    X = np.array([vector(f) for f in xs])
    y = np.array(ys)
    model = make_pipeline(StandardScaler(), LogisticRegression(max_iter=1000, class_weight="balanced"))
    model.fit(X[tr], y[tr])
    p = model.predict_proba(X[te])[:, 1]
    rule = [float(xs[i].rule_score_usd or 0) for i in te]
    test_flags, test_y = [xs[i] for i in te], [ys[i] for i in te]
    ml_usd = [float(xs[i].variance_usd) * p[k] for k, i in enumerate(te)]
    meta = {
        "trained_at": datetime.now().isoformat(timespec="seconds"),
        "features": FEATURES,
        "train_window": [xs[tr[0]].deadline.isoformat(), xs[tr[-1]].deadline.isoformat()],
        "test_window": [xs[te[0]].deadline.isoformat(), xs[te[-1]].deadline.isoformat()] if te else None,
        "train_lines": len(tr), "test_lines": len(te),
        "test_deduction_rate": round(float(y[te].mean()), 4) if te else None,
        "metrics": {
            "auc_ml": round(float(roc_auc_score(y[te], p)), 4) if len(set(y[te])) > 1 else None,
            "brier_ml": round(float(brier_score_loss(y[te], p)), 4) if te else None,
            "auc_rule_score": round(float(roc_auc_score(y[te], rule)), 4) if len(set(y[te])) > 1 else None,
            "top20_deducted_usd_rule": dollar_capture(rule, test_flags, test_y),
            "top20_deducted_usd_ml": dollar_capture(ml_usd, test_flags, test_y),
        },
        "psi_train_vs_test": {n: round(psi(X[tr][:, j], X[te][:, j]), 4) for j, n in enumerate(FEATURES)},
        "note": "Trained on generated outcomes; describes the pipeline, not real-world accuracy.",
    }
    meta["drift_alert"] = any(v > PSI_ALERT for v in meta["psi_train_vs_test"].values())
    out_dir.mkdir(parents=True, exist_ok=True)
    n = 1 + max((int(p.name[1:]) for p in out_dir.glob("v*") if p.name[1:].isdigit()), default=0)
    vdir = out_dir / f"v{n}"
    vdir.mkdir()
    joblib.dump(model, vdir / "model.joblib")
    meta["version"] = f"v{n}"
    (vdir / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n")
    return TrainedModel(f"v{n}", model, meta)


def load_latest(out_dir: Path) -> TrainedModel | None:
    versions = sorted((p for p in out_dir.glob("v*") if p.name[1:].isdigit()), key=lambda p: int(p.name[1:]))
    if not versions:
        return None
    v = versions[-1]
    return TrainedModel(v.name, joblib.load(v / "model.joblib"), json.loads((v / "metadata.json").read_text()))


def drift(model: TrainedModel, recent: list[BillingFlag], reference: list[BillingFlag]) -> dict:
    """PSI per feature between the training-like reference and recent flags (scheduled check)."""
    if not recent or not reference:
        return {}
    R = np.array([vector(f) for f in reference])
    A = np.array([vector(f) for f in recent])
    out = {n: round(psi(R[:, j], A[:, j]), 4) for j, n in enumerate(FEATURES)}
    out["alert"] = any(v > PSI_ALERT for k, v in out.items() if k != "alert")
    return out
