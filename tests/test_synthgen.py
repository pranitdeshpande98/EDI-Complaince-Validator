"""Generator quality checks (run in CI). The X12 reader here is a minimal, independent test helper."""
import csv
import hashlib
import json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from edi_price.config.models import load_partner_configs
from synthgen.cli import generate
from synthgen.core import DEFAULT_MIX, GenConfig

REPO = Path(__file__).resolve().parents[1]
PARTNERS = load_partner_configs(REPO / "config" / "partners")
MAP_ONLY = {"ALLOWANCE_DROPPED_IN_MAPPING", "MAPPING_ERROR_OTHER"}   # raw EDI is right; the map is wrong


def _segments(text: str) -> list[list[str]]:
    return [s.strip().split("*") for s in text.split("~") if s.strip()]


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x]


def _csv_rows(folder: Path, prefix: str) -> list[dict]:
    rows = []
    for f in sorted(folder.glob(f"{prefix}*.csv")):
        with f.open() as fh:
            rows += list(csv.DictReader(fh))
    return rows


def _edi_files(out, placeable_only: bool = True):
    """The generated interchanges: still in landing/, or archived untouched once a pipeline routed them.
    placeable_only leaves out the files generated on purpose for a person to decide (routing_labels.jsonl)."""
    files = sorted([*(out / "landing").glob("*.x12"), *(out / "archive").glob("[0-9]*/*/*.x12")])
    if not placeable_only:
        return files
    odd = {lb["file"] for lb in _jsonl(out / "labels" / "routing_labels.jsonl")}
    return [f for f in files if f.name.split("_", 1)[-1] not in odd and f.name not in odd]


def test_x12_envelopes_are_valid(dataset):
    out, _ = dataset
    files = _edi_files(out)
    assert files
    for f in files:
        raw = f.read_text()
        assert len(raw.split("~")[0]) == 105, f"ISA must be fixed width: {f.name}"   # + terminator = 106
        segs = _segments(raw)
        ids = [s[0] for s in segs]
        assert ids[0] == "ISA" and ids[1] == "GS" and ids[-2] == "GE" and ids[-1] == "IEA"
        st, se = ids.index("ST"), ids.index("SE")
        assert int(segs[se][1]) == se - st + 1, f"SE count wrong in {f.name}"
        assert segs[se][2] == segs[st][2]
        assert segs[-2][2] == segs[1][6] and int(segs[-1][2]) == int(segs[0][13])
        assert segs[st][1] in ("850", "875")


def test_parties_and_items_trace_to_master_data(dataset):
    out, _ = dataset
    exp = out / "inbox" / "sap_exports"
    edpar = {(r["external_id"], r["partner_function"]) for r in _csv_rows(exp, "master_") if "external_id" in r}
    knmt = {(r["customer_id"], r["customer_item"]) for r in _csv_rows(exp, "master_") if "customer_item" in r}
    gtins = {r["gtin"] for r in _csv_rows(exp, "master_") if "gtin" in r and "description" in r}
    materials = {r["material"] for r in _csv_rows(exp, "master_") if "description" in r}
    unknown = {lb["unknown_duns"] for lb in _jsonl(out / "labels" / "labels.jsonl")
               if lb.get("escalation_trigger") == "UNKNOWN_PARTY"}
    unpriced = {(lb["po_number"], lb["line_no"]) for lb in _jsonl(out / "labels" / "labels.jsonl")
                if lb.get("escalation_trigger") == "NO_PRICE_ROW"}
    for f in _edi_files(out):
        segs = _segments(f.read_text())
        n1 = {s[1]: s[4] for s in segs if s[0] == "N1"}
        assert (n1["BT"], "BT") in edpar
        assert (n1["ST"], "ST") in edpar or n1["ST"] in unknown
        po = next(s[3] for s in segs if s[0] in ("BEG", "G50"))       # BEG03 / G5003
        line = 0
        for s in segs:
            if s[0] not in ("PO1", "G68"):
                continue
            line += 1
            qual, pid = (s[6], s[7]) if s[0] == "PO1" else (s[5], s[6])   # UCS: G68-05 qualifier, G68-06 ID
            ok = (qual == "UK" and pid in gtins) or (qual == "VN" and pid in materials) or \
                 (qual == "IN" and any(item == pid for _, item in knmt))
            assert ok or (po, line) in unpriced, f"unresolvable item {qual}:{pid} in {f.name}"


def test_label_consistency(dataset):
    out, _ = dataset
    for lb in _jsonl(out / "labels" / "labels.jsonl"):
        if lb["should_escalate"]:
            continue
        primary = lb["categories"][0]
        exp, cust = Decimal(lb["expected_net"]), Decimal(lb["customer_net"])
        if primary in MAP_ONLY:
            assert cust == exp, lb["case_key"]
            assert lb["blocked_in_sap"], lb["case_key"]
        elif primary == "PRICE_MAINTAINED_AFTER_ORDER":
            assert cust != exp and not lb["blocked_in_sap"], lb["case_key"]
            assert lb["expected_stage"] == "EARLY_WARNING"
        else:
            assert cust != exp, lb["case_key"]
            assert lb["blocked_in_sap"], lb["case_key"]
        assert lb["expected_evidence"], lb["case_key"]


def test_every_blocked_export_line_has_a_label(dataset):
    """No clean line is blocked in SAP: every blocked row is a labeled mismatch or escalation."""
    out, _ = dataset
    labeled = {(lb["customer_id"], lb["po_number"], lb["line_no"]) for lb in _jsonl(out / "labels" / "labels.jsonl")
               if lb["line_no"] is not None and lb["blocked_in_sap"]}
    blocked = _csv_rows(out / "inbox" / "sap_exports", "blocked_orders_")
    assert blocked
    for r in blocked:
        assert (r["sold_to"], r["customer_po"], int(r["item"]) // 10) in labeled, r


def test_evidence_documents_exist(dataset):
    out, _ = dataset
    keys = set()
    for f in [*(out / "common" / "documents").rglob("*.md"), *(out / "customers").rglob("*.md")]:
        head = f.read_text().split("---")[1]
        keys |= {ln.split(": ", 1)[1] for ln in head.splitlines() if ln.startswith("doc_key: ")}
    for lb in _jsonl(out / "labels" / "labels.jsonl"):
        for k in lb.get("expected_evidence", []):
            assert k in keys, f"missing document {k}"


def test_category_mix_within_two_points(dataset):
    out, summary = dataset
    for cat, target in DEFAULT_MIX.items():
        assert abs(summary["category_mix"].get(cat, 0) - target) <= 0.02, (cat, summary["category_mix"])
    assert summary["multi_cause"] > 0 and summary["escalations"] > 0


def test_eval_sets(dataset):
    out, _ = dataset
    dev, test = _jsonl(out / "eval" / "dev.jsonl"), _jsonl(out / "eval" / "test.jsonl")
    assert 130 <= len(dev) <= 170 and 85 <= len(test) <= 115
    assert not {d["case_key"] for d in dev} & {t["case_key"] for t in test}
    esc = sum(1 for x in dev + test if x["should_escalate"])
    assert 0.05 <= esc / len(dev + test) <= 0.15
    clean = _jsonl(out / "eval" / "clean.jsonl")
    assert len(clean) == 100 and any(c["near_miss"] for c in clean)


def test_price_sheets_and_seeded_errors(dataset):
    out, summary = dataset
    folder = out / "inbox" / "price_sheets"
    approved = sorted(p for p in folder.glob("*.xlsx") if not p.stem.endswith("_draft"))
    assert len(approved) == summary["sheet_versions"]
    ws = load_workbook(approved[-1], read_only=True).active
    header = next(ws.iter_rows(max_row=1, values_only=True))
    assert header[:3] == ("Bill-To", "Ship-To", "Material") and "ZOKT" in header and "Maintained On" in header
    labels = _jsonl(out / "labels" / "sheet_labels.jsonl")
    assert labels
    for lb in labels:
        assert lb["file"].endswith("_draft.xlsx")
        wb = load_workbook(folder / lb["file"], read_only=True)
        assert wb.active.max_row >= lb["excel_row"]


def test_same_seed_same_output(tmp_path):
    cfg = dict(seed=11, start=date(2026, 6, 1), days=10, pos_per_day=20)
    a, b = tmp_path / "a", tmp_path / "b"
    generate(GenConfig(**cfg), a)
    generate(GenConfig(**cfg), b)

    def digest(root: Path) -> dict:
        out = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                if p.suffix == ".xlsx":
                    rows = list(load_workbook(p, read_only=True).active.iter_rows(values_only=True))
                    out[str(p.relative_to(root))] = hashlib.sha256(repr(rows).encode()).hexdigest()
                else:
                    out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out

    assert digest(a) == digest(b)


def test_doc_types_cover_partners(dataset):
    out, _ = dataset
    first_lines = Counter()
    for f in _edi_files(out):
        first_lines[_segments(f.read_text())[2][1]] += 1
    assert set(first_lines) == {"850", "875"}
    assert len(PARTNERS) == 8
