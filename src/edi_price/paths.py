"""Where things live: the project folder and the data folder layout.

Commands work from any folder inside the project (for example web/): relative paths such as DATA_DIR=data
are resolved against the project folder, not the current folder. When something is missing, the error says
what and how to fix it, rather than failing later with a misleading message.

Data folder layout (docs/system-design.md, "Data sources and interfaces"):

    landing/                          every raw 850 / 875 from Cleo arrives here
    customers/<sap customer no>/edi/  routed EDI, one purchase order per file
    customers/<sap customer no>/documents/
    common/documents/                 tariff notices, freight tables, pricing policy
    inbox/sap_exports/  inbox/price_sheets/
    archive/                          untouched originals and the routing ledger
    quarantine/                       what nobody could place, each with a reason, until a person decides
"""
from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_NAME = "edi-price-compliance"
CUSTOMER_FOLDER = re.compile(r"^\d{6,10}$")        # SAP customer number, never a name


class SetupError(RuntimeError):
    """A missing folder or file, with what to do about it."""


def _is_root(p: Path) -> bool:
    f = p / "pyproject.toml"
    try:
        return f.is_file() and f'name = "{PROJECT_NAME}"' in f.read_text(encoding="utf-8")
    except OSError:
        return False


def project_root() -> Path:
    """EDI_PRICE_ROOT, else the nearest parent of the current folder that is this project, else the
    folder this package was installed from."""
    env = os.environ.get("EDI_PRICE_ROOT")
    if env:
        return Path(env).resolve()
    here = Path.cwd().resolve()
    for p in (here, *here.parents):
        if _is_root(p):
            return p
    src = Path(__file__).resolve().parents[2]
    if _is_root(src):
        return src
    raise SetupError("Could not find the project folder (the one with pyproject.toml). Run the command from "
                     "inside the project, or set EDI_PRICE_ROOT to its path.")


def resolve(path: str | Path) -> Path:
    """An absolute path as given; a relative one against the project folder."""
    p = Path(path).expanduser()
    return p.resolve() if p.is_absolute() else (project_root() / p).resolve()


def friendly_errors() -> None:
    """Command-line tools: print a SetupError as one plain line instead of a stack trace."""
    if getattr(sys.excepthook, "_edi_price", False):
        return
    prev = sys.excepthook

    def hook(kind, value, tb):
        if issubclass(kind, SetupError):
            print(f"error: {value}", file=sys.stderr)
        else:
            prev(kind, value, tb)
    hook._edi_price = True
    sys.excepthook = hook


def data_dir(arg: str | Path | None = None) -> Path:
    """The data folder: the argument, else DATA_DIR, else data/ in the project folder."""
    friendly_errors()
    return resolve(arg or os.environ.get("DATA_DIR") or "data")


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def landing(self) -> Path:
        return self.root / "landing"

    @property
    def customers(self) -> Path:
        return self.root / "customers"

    @property
    def common_documents(self) -> Path:
        return self.root / "common" / "documents"

    @property
    def sap_exports(self) -> Path:
        return self.root / "inbox" / "sap_exports"

    @property
    def price_sheets(self) -> Path:
        return self.root / "inbox" / "price_sheets"

    @property
    def archive(self) -> Path:
        return self.root / "archive"

    @property
    def quarantine(self) -> Path:
        return self.root / "quarantine"

    def customer_edi(self, customer_id: str) -> Path:
        return self.customers / customer_id / "edi"

    def customer_documents(self, customer_id: str) -> Path:
        return self.customers / customer_id / "documents"

    def customer_ids(self) -> list[str]:
        if not self.customers.is_dir():
            return []
        return sorted(p.name for p in self.customers.iterdir() if p.is_dir() and CUSTOMER_FOLDER.match(p.name))

    def ensure(self) -> Layout:
        for d in (self.landing, self.customers, self.common_documents, self.archive, self.quarantine):
            d.mkdir(parents=True, exist_ok=True)
        return self

    def old_layout(self) -> bool:
        """Data generated before Phase 6: EDI in inbox/edi, documents in documents/<id>_<name>."""
        return any((self.root / "inbox" / "edi").glob("*.x12")) or (self.root / "documents").is_dir()

    def check(self, *, need_sap: bool = True, need_sheets: bool = True) -> Layout:
        """Fail early, with the fix, when the data folder is not usable."""
        if not self.root.is_dir():
            raise SetupError(f"The data folder {self.root} does not exist. Generate the demo data with "
                             "`uv run synthgen --out data --seed 42` (or `make generate`), or set DATA_DIR to your data folder.")
        if self.old_layout():
            raise SetupError(f"{self.root} uses the old folder layout (inbox/edi and documents/). Move it to the "
                             "new layout once with `uv run edi-price-route --migrate-old-layout`.")
        if need_sap and not any(self.sap_exports.glob("*.csv")):
            raise SetupError(f"No SAP exports (*.csv) in {self.sap_exports}. Check DATA_DIR, or generate the demo "
                             "data with `uv run synthgen --out data --seed 42`.")
        if need_sheets and not any(self.price_sheets.glob("*.xlsx")):
            raise SetupError(f"No price sheets (*.xlsx) in {self.price_sheets}. Check DATA_DIR, or generate the "
                             "demo data with `uv run synthgen --out data --seed 42`.")
        return self.ensure()


def layout(arg: str | Path | None = None) -> Layout:
    return Layout(data_dir(arg))
