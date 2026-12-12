"""File registry: classify incoming files and drop exact duplicates by SHA-256.

In Phase 2 this state moves to `ingest.files`; the rules stay the same.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class FileRecord:
    path: Path
    sha256: str
    file_type: str
    status: str = "RECEIVED"          # RECEIVED | PARSED | DUPLICATE | QUARANTINED
    error: str | None = None


@dataclass
class FileRegistry:
    seen: dict[str, FileRecord] = field(default_factory=dict)
    records: list[FileRecord] = field(default_factory=list)

    def register(self, path: Path, file_type: str) -> FileRecord:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        rec = FileRecord(path, digest, file_type)
        if digest in self.seen:
            rec.status, rec.error = "DUPLICATE", f"same content as {self.seen[digest].path.name}"
        else:
            self.seen[digest] = rec
        self.records.append(rec)
        return rec

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.records:
            out[r.status] = out.get(r.status, 0) + 1
        return out
