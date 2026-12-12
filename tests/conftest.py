import os

os.environ.setdefault("EMBEDDER", "hash")   # fast deterministic embeddings in tests
from datetime import date
from pathlib import Path

import pytest

from synthgen.cli import generate
from synthgen.core import GenConfig

REPO = Path(__file__).resolve().parents[1]

# Full six-month timeline at a lower PO volume: keeps every event type, runs in a few seconds.
TEST_CFG = dict(seed=7, start=date(2026, 6, 1), days=182, pos_per_day=30)


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    out = tmp_path_factory.mktemp("synth")
    summary = generate(GenConfig(**TEST_CFG), out)
    return out, summary


@pytest.fixture(scope="session")
def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set")
    return url
