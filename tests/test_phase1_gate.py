"""Phase 1 gate: the deterministic tools trace every PO and explain every labeled mismatch."""
import pytest

from edi_price.evals.tools_eval import evaluate


@pytest.fixture(scope="module")
def report(dataset):
    out, _ = dataset
    return evaluate(out)


def test_every_po_traces(report):
    assert report["traceability"] == 1.0
    assert report["escalation_recall"] == 1.0


def test_early_warning_has_no_misses_and_no_false_flags(report):
    assert report["early_warning_recall"] == 1.0
    assert report["early_warning_false_flags"] == 0
    assert report["clean_sample_flagged"] == 0


def test_every_blocked_line_matches_its_edi(report):
    assert report["blocked_lines"] > 0 and report["blocked_without_edi"] == 0


def test_hypotheses_cover_every_root_cause(report):
    for cat, cov in report["hypothesis_coverage"].items():
        assert cov >= 0.99, (cat, cov, report["coverage_misses_sample"])


def test_single_causes_are_mostly_unambiguous(report):
    for cat, rate in report["single_cause_unique_rate"].items():
        assert rate >= 0.85, (cat, rate)
