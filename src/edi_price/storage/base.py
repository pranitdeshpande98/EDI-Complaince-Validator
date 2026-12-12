"""Storage interface: local folders now, S3 later. Only this layer knows where files live."""
from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

Area = Literal["inbox/edi", "inbox/sap_exports", "inbox/price_sheets", "documents", "quarantine"]


@dataclass(frozen=True)
class StoredFile:
    uri: str            # file:///... now, s3://... later
    relative_path: str  # relative to the area
    size: int
    sha256: str


class Storage(Protocol):
    def list(self, area: Area) -> Iterator[StoredFile]: ...
    def read_bytes(self, area: Area, relative_path: str) -> bytes: ...
    def move_to_quarantine(self, area: Area, relative_path: str, reason: str) -> StoredFile: ...


class LocalStorage:
    """Reads the data/ folder. Agents never get a Storage handle; only ingestion and indexing do."""

    def __init__(self, root: Path):
        self.root = root.resolve()

    def _dir(self, area: Area) -> Path:
        d = (self.root / area).resolve()
        if self.root not in d.parents and d != self.root:
            raise ValueError("area outside storage root")
        return d

    def list(self, area: Area) -> Iterator[StoredFile]:
        base = self._dir(area)
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.name != ".gitkeep":
                data = p.read_bytes()
                yield StoredFile(p.as_uri(), str(p.relative_to(base)), len(data), hashlib.sha256(data).hexdigest())

    def read_bytes(self, area: Area, relative_path: str) -> bytes:
        base = self._dir(area)
        p = (base / relative_path).resolve()
        if base not in p.parents:
            raise ValueError("path escapes its area")
        return p.read_bytes()

    def move_to_quarantine(self, area: Area, relative_path: str, reason: str) -> StoredFile:
        src = (self._dir(area) / relative_path).resolve()
        dst_dir = self._dir("quarantine") / area.replace("/", "_")
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / src.name
        src.rename(dst)
        (dst_dir / f"{src.name}.reason.txt").write_text(reason, encoding="utf-8")
        data = dst.read_bytes()
        return StoredFile(dst.as_uri(), dst.name, len(data), hashlib.sha256(data).hexdigest())
