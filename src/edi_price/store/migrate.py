"""Apply database migrations from any folder inside the project.

    uv run edi-price-migrate            # same as `alembic upgrade head` run in the project folder
    uv run edi-price-migrate --to 0004_api_and_orchestrator
"""
from __future__ import annotations

import argparse

from edi_price.paths import friendly_errors, project_root


def main() -> None:
    from alembic import command
    from alembic.config import Config

    from edi_price.llm.provider import load_dotenv
    friendly_errors()
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--to", default="head", help="revision to upgrade to (default: head)")
    a = ap.parse_args()
    root = project_root()
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(cfg, a.to)
    command.current(cfg)
