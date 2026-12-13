"""synthgen — deterministic synthetic dataset for the EDI price-compliance system.

    uv run synthgen --out data --seed 42                  # full: ~6 months, ~150 POs/day
    uv run synthgen --out data --days 14 --pos-per-day 40 # small, for CI
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
from collections import Counter
from datetime import date, datetime
from pathlib import Path

from synthgen.core import GenConfig
from synthgen.documents import write_documents
from synthgen.master import build_master
from synthgen.pricing import PriceBook
from synthgen.sap import write_exports, write_master_data
from synthgen.scenarios import ScenarioBuilder
from synthgen.sheets import write_sheets
from synthgen.x12 import render

REPO = Path(__file__).resolve().parents[1]


def _load_partners():
    # Config models are shared with the app (read-only); the app never imports synthgen.
    from edi_price.config.models import load_partner_configs
    return load_partner_configs(REPO / "config" / "partners")


def generate(cfg: GenConfig, out: Path) -> dict:
    rng = random.Random(cfg.seed)
    partners = _load_partners()
    master = build_master(rng, partners)
    book = PriceBook(cfg, master, rng)
    sb = ScenarioBuilder(cfg, master, book, rng)
    sb.generate_pos()
    sb.price_lines()
    sb.allocate()
    sb.apply()
    sb.add_revisions()

    kept = ["landing", "inbox/sap_exports", "inbox/price_sheets", "customers", "common/documents", "archive",
            "quarantine"]
    for sub in [*kept, "labels", "eval", "master", "inbox/edi", "documents"]:
        p = out / sub
        if p.exists():
            shutil.rmtree(p)
        if sub in ("inbox/edi", "documents"):    # pre-Phase-6 layout: removed, never recreated
            continue
        p.mkdir(parents=True)
        if sub in kept:
            (p / ".gitkeep").touch()          # these folders are kept in git; do not show them as deleted

    edi = out / "landing"                     # Cleo drops every 850 / 875 here; the router files them per customer
    ctrl = 0
    for po in sorted(sb.pos, key=lambda p: (p.received_at, p.po_number, p.version)):
        ctrl += 1
        pid = master.customers[po.customer_id].partner_id
        po.file_name = f"{pid}_{po.po_number}_v{po.version}_{po.received_at:%Y%m%d%H%M}.x12"
        text = render(po, master, ctrl)
        (edi / po.file_name).write_text(text, encoding="ascii")
        if rng.random() < cfg.duplicate_file_rate:       # same interchange sent twice
            (edi / po.file_name.replace(".x12", "_resend.x12")).write_text(text, encoding="ascii")

    # Two files nobody can place, so the routing path to a person is always exercised. Derived from the first
    # order without using rng, so the rest of the dataset is unchanged. Labelled in labels/routing_labels.jsonl.
    first = sorted(edi.glob("*.x12"))[0]
    text = first.read_text(encoding="ascii")
    sender = text[35:50]                                              # ISA06, 15 characters
    stranger = text[:35] + "0000000000".ljust(15) + text[50:]
    (edi / "unknown_sender_order.x12").write_text(stranger, encoding="ascii")
    bt = next(seg.split(text[3])[4] for seg in text.split(text[105]) if seg.strip().startswith(f"N1{text[3]}BT"))
    (edi / "new_dc_order.x12").write_text(text.replace(bt, "0000000001"), encoding="ascii")
    routing_labels = [{"file": "unknown_sender_order.x12", "reason_code": "UNKNOWN_SENDER", "sender": sender.strip()},
                      {"file": "new_dc_order.x12", "reason_code": "UNKNOWN_CUSTOMER", "bill_to_duns": "0000000001"}]

    sap_stats = write_exports(sb.pos, master, out, rng)
    billing_labels = sap_stats.pop("billing_labels")
    write_master_data(master, out, datetime.combine(cfg.end, datetime.min.time()))
    sheet_labels = write_sheets(master, book, out, rng)
    doc_keys = write_documents(master, book, out)

    labels = sb.labels()
    _jsonl(out / "labels" / "labels.jsonl", labels)
    _jsonl(out / "labels" / "sheet_labels.jsonl", sheet_labels)
    _jsonl(out / "labels" / "billing_labels.jsonl", billing_labels)
    _jsonl(out / "labels" / "routing_labels.jsonl", routing_labels)
    clean = _clean_sample(sb, rng, cfg.clean_size)
    _jsonl(out / "labels" / "clean_sample.jsonl", clean)
    dev, test = _eval_split(labels, rng, cfg)
    _jsonl(out / "eval" / "dev.jsonl", dev)
    _jsonl(out / "eval" / "test.jsonl", test)
    _jsonl(out / "eval" / "clean.jsonl", clean)
    _write_master_json(master, out)

    mismatch = [lb for lb in labels if lb["categories"]]
    summary = {
        "seed": cfg.seed, "start": cfg.start.isoformat(), "days": cfg.days,
        "pos": len(sb.pos), "lines": sum(len(p.lines) for p in sb.pos),
        "mismatch_lines": len(mismatch),
        "escalations": sum(1 for lb in labels if lb["should_escalate"]),
        "category_mix": {k: round(v / max(1, len(mismatch)), 3)
                         for k, v in sorted(Counter(lb["categories"][0] for lb in mismatch).items())},
        "multi_cause": sum(1 for lb in mismatch if len(lb["categories"]) > 1),
        "sheet_versions": len(book.sheet_versions()), "seeded_sheet_errors": len(sheet_labels),
        "documents": len(doc_keys), **sap_stats,
    }
    (out / "labels" / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def _jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")


def _clean_sample(sb: ScenarioBuilder, rng: random.Random, n: int) -> list[dict]:
    pool = [(po, ln) for po in sb.pos if po.unknown_ship_to_duns is None and po.version == 1
            for ln in po.lines if not ln.categories and not ln.escalate and ln.truth is not None]
    near = [x for x in pool if x[1].near_miss]
    plain = [x for x in pool if not x[1].near_miss]
    picked = near[: max(1, n // 10)] + rng.sample(plain, min(len(plain), n - min(len(near), max(1, n // 10))))
    return [{"case_key": f"{po.customer_id}|{po.po_number}|{po.version}|{ln.line_no}",
             "customer_id": po.customer_id, "po_number": po.po_number, "line_no": ln.line_no,
             "expected_net": str(ln.expected_net), "customer_net": str(ln.customer_net),
             "near_miss": ln.near_miss, "should_flag": False} for po, ln in picked]


def _eval_split(labels: list[dict], rng: random.Random, cfg: GenConfig) -> tuple[list[dict], list[dict]]:
    """Stratified by primary category; ~10% escalation cases. Test is held out (never used for tuning)."""
    v1 = [lb for lb in labels if lb["po_version"] == 1]
    by_cat: dict[str, list[dict]] = {}
    for lb in v1:
        k = lb["categories"][0] if lb["categories"] else "ESCALATE"
        by_cat.setdefault(k, []).append(lb)
    total = cfg.dev_size + cfg.test_size
    weights = {k: (0.10 if k == "ESCALATE" else 0.90 * cfg.mix.get(k, 0)) for k in by_cat}
    norm = sum(weights.values())
    dev, test = [], []
    for k in sorted(by_cat):
        want = round(total * weights[k] / norm)
        items = rng.sample(by_cat[k], min(want, len(by_cat[k])))
        cut = round(len(items) * cfg.dev_size / total)
        dev += items[:cut]
        test += items[cut:]
    return dev, test


def _write_master_json(master, out: Path) -> None:
    data = {"customers": [{"customer_id": c.customer_id, "partner_id": c.partner_id, "name": c.name,
                           "duns": c.duns, "ship_tos": [s.ship_to_id for s in c.ship_tos],
                           "pickup_program": c.pickup_program} for c in master.customers.values()],
            "contacts": master.contacts}
    (out / "master" / "master_summary.json").write_text(json.dumps(data, indent=2) + "\n")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("data"))
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--start", type=date.fromisoformat, default=date(2026, 6, 1))
    ap.add_argument("--days", type=int, default=182)
    ap.add_argument("--pos-per-day", type=int, default=150)
    a = ap.parse_args(argv)
    cfg = GenConfig(seed=a.seed, start=a.start, days=a.days, pos_per_day=a.pos_per_day)
    summary = generate(cfg, a.out)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()

