"""Landing-folder router: every EDI file from Cleo lands in one folder; each purchase order is filed under its
customer. What cannot be placed is quarantined with a reason, and a person decides (CLAUDE.md rule 10).

    landing/x.x12 -> archive/<yyyy>/<mm>/<sha>_x.x12                (untouched original, always)
                  -> customers/<id>/edi/<yyyy>/<mm>/<partner>_<po>_<ctrl>_<n>.x12   (one purchase order each)
                  -> quarantine/<issue>.x12 + <issue>.json          (reason, details, options)

The customer is decided per purchase order, not per file: the ISA sender selects the trading partner, the
N1 bill-to DUNS maps to the SAP customer through EDPAR. One partner can order for several customers and one
interchange can carry several purchase orders, so a file with orders for two customers becomes two files.
A file seen before (same SHA-256) is not routed again. Nothing is guessed and nothing is dropped.

    uv run edi-price-route                        # route what is in landing/
    uv run edi-price-route --watch                # keep routing as files arrive
    uv run edi-price-route --migrate-old-layout   # move pre-Phase-6 data to this layout once
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path

from edi_price.config.models import PartnerConfig
from edi_price.ingest.sap_exports import MasterData
from edi_price.ingest.x12 import (
    X12Error,
    _isa_end,
    _split,
    find_partner,
    parse_interchange,
    validate_envelope,
)
from edi_price.matching.parties import resolve_po
from edi_price.paths import Layout

MAX_BYTES = 10 * 1024 * 1024               # a purchase order file is a few KB; anything this large is not one

REASONS = {
    "EMPTY_FILE": "The file is empty.",
    "FILE_TOO_LARGE": "The file is larger than 10 MB, far beyond any purchase order.",
    "NOT_X12": "The file is not an X12 interchange.",
    "BAD_ENVELOPE": "The X12 envelope is broken (ISA/GS/ST/SE/GE/IEA counts or control numbers).",
    "PARSE_ERROR": "The purchase order could not be read.",
    "UNKNOWN_SENDER": "The ISA sender is not one of our trading partners.",
    "UNKNOWN_CUSTOMER": "The bill-to DUNS is not in EDPAR, so the SAP customer is unknown.",
    "CUSTOMER_NOT_OF_PARTNER": "The bill-to DUNS belongs to a customer this trading partner does not order for.",
    "WRONG_CUSTOMER_FOLDER": "The file was found in another customer's folder than the one its DUNS points to.",
    "NOT_A_FILE": "This is a link, folder or special file, not an EDI file. It was not opened or followed.",
}
ASSIGNABLE = {"UNKNOWN_CUSTOMER", "CUSTOMER_NOT_OF_PARTNER", "WRONG_CUSTOMER_FOLDER"}
OPTIONS = {
    "ASSIGN_CUSTOMER": "File it under one of this partner's customers",
    "RETRY": "Route it again (after EDPAR, the partner config or the file was fixed)",
    "RESEND_REQUESTED": "Wait: the partner or Cleo was asked to resend it",
    "REJECT": "Reject it: keep it out of processing",
}


@dataclass
class FileIssue:
    issue_id: str
    file_name: str                      # as it arrived
    quarantined_file: str               # relative to quarantine/
    sha256: str
    received_at: str
    reason_code: str
    reason: str
    detail: str = ""
    partner_id: str | None = None
    partner_name: str | None = None
    po_number: str | None = None
    bill_to_duns: str | None = None
    ship_to_duns: str | None = None
    candidates: list[dict] = field(default_factory=list)      # [{customer_id, name}] a person may choose from
    options: list[str] = field(default_factory=list)
    kind: str = "EDI"
    status: str = "OPEN"

    @classmethod
    def load(cls, path: Path) -> FileIssue:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{f.name: raw[f.name] for f in fields(cls) if f.name in raw})

    @classmethod
    def make(cls, **kw) -> FileIssue:
        code = kw["reason_code"]
        kw.setdefault("reason", REASONS.get(code, code))
        opts = ["RETRY", "RESEND_REQUESTED", "REJECT"]
        if code in ASSIGNABLE and kw.get("candidates"):
            opts.insert(0, "ASSIGN_CUSTOMER")
        kw.setdefault("options", opts)
        return cls(**kw)


@dataclass
class RouteResult:
    routed: list[dict] = field(default_factory=list)          # {file, customer_id, po_number, path}
    duplicates: list[str] = field(default_factory=list)
    issues: list[FileIssue] = field(default_factory=list)

    def summary(self) -> dict:
        return {"purchase_orders_routed": len(self.routed), "duplicates": len(self.duplicates),
                "files_for_a_person": len(self.issues)}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def split_interchange(text: str) -> list[str]:
    """One interchange per transaction set, same ISA and GS, GE and IEA recounted. Raises X12Error."""
    end = _isa_end(text)
    term = text[end]
    nl = "\n" if f"{term}\n" in text or f"{term}\r\n" in text else ""
    segs, elem = _split(text)
    sets = validate_envelope(segs)
    if len(sets) == 1:
        return [text]
    isa_raw = text[:end]                      # ISA is fixed width: keep it byte for byte
    gs, gs_ctrl, isa_ctrl = segs[1], segs[1][6], segs[0][13]
    out = []
    for a, b in sets:
        body = [isa_raw.strip("\r\n "), elem.join(gs), *(elem.join(s) for s in segs[a:b + 1]),
                elem.join(["GE", "1", gs_ctrl]), elem.join(["IEA", "1", isa_ctrl])]
        out.append((term + nl).join(body) + term + nl)
    return out



def _safe(part: str) -> str:
    """A file-name piece from untrusted EDI content: letters, digits, dot, dash and underscore only."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", part or "")[:40].strip("._")
    return cleaned or "x"

class Router:
    def __init__(self, lay: Layout, partners: dict[str, PartnerConfig], md: MasterData):
        self.lay = lay.ensure()
        self.partners = partners
        self.md = md
        self.ledger_path = lay.archive / "ledger.jsonl"
        self.assign_path = lay.archive / "assignments.json"

    # ------------------------------------------------------------------ ledger and assignments
    def _ledger(self) -> dict[str, str]:
        """sha256 -> last status. A RETRY clears a file so it can be routed again."""
        seen: dict[str, str] = {}
        if self.ledger_path.exists():
            for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    e = json.loads(line)
                    seen[e["sha256"]] = e["status"]
        return {k: v for k, v in seen.items() if v != "RETRY"}

    def _log(self, **entry) -> None:
        with self.ledger_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": _now().isoformat(timespec="seconds"), **entry}) + "\n")

    def assignments(self) -> dict[str, dict]:
        """Routed file name -> {customer_id, issue_id, by}: customers a person chose for unmatched orders."""
        return json.loads(self.assign_path.read_text(encoding="utf-8")) if self.assign_path.exists() else {}

    # ------------------------------------------------------------------ routing
    def route_landing(self) -> RouteResult:
        res = RouteResult()
        seen = self._ledger()
        for f in sorted(p for p in self.lay.landing.iterdir() if p.name != ".gitkeep"):
            if f.is_symlink() or not f.is_file():
                self._not_a_file(f, res)          # a link could point at .env or another customer's files
                continue
            self._route_file(f, seen, res)
        return res

    def _not_a_file(self, f: Path, res: RouteResult) -> None:
        """Move a link, folder or device out of landing without opening it, and ask a person."""
        kind = "link" if f.is_symlink() else "folder" if f.is_dir() else "special file"
        iid = f"{_sha(f.name.encode())[:12]}-notfile"
        dest = self.lay.quarantine / "not_files" / f"{iid}_{f.name}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        f.rename(dest)                            # renames the link itself, never its target
        issue = FileIssue.make(issue_id=iid, file_name=f.name, quarantined_file="", sha256="",
                               received_at=_now().isoformat(timespec="seconds"), reason_code="NOT_A_FILE",
                               detail=f"{f.name} is a {kind}. Nothing in it was read.", options=["REJECT"])
        self._write_issue(issue)
        res.issues.append(issue)
        self._log(sha256="", file=f.name, status="QUARANTINED", issues=[iid])

    def _route_file(self, f: Path, seen: dict[str, str], res: RouteResult) -> None:
        size = f.stat().st_size
        if size > MAX_BYTES:                       # never read a huge file into memory: hash it in pieces
            h = hashlib.sha256()
            with f.open("rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    h.update(block)
            sha, data = h.hexdigest(), b""
        else:
            data = f.read_bytes()
            sha = _sha(data)
        received = datetime.fromtimestamp(f.stat().st_mtime, UTC)
        if sha in seen:
            dup = self.lay.archive / "duplicates" / f"{sha[:12]}_{f.name}"
            dup.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(f, dup)
            self._log(sha256=sha, file=f.name, status="DUPLICATE", of=seen[sha])
            res.duplicates.append(f.name)
            return
        seen[sha] = "IN_PROGRESS"                                # a copy later in this same run is a duplicate
        arch = self.lay.archive / f"{received:%Y}" / f"{received:%m}" / f"{sha[:12]}_{f.name}"
        arch.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, arch)                                    # the untouched original, before anything else

        base = dict(file_name=f.name, sha256=sha, received_at=received.isoformat(timespec="seconds"))
        whole = None
        text = ""
        if size <= MAX_BYTES and not data.strip():
            whole = ("EMPTY_FILE", "")
        elif size > MAX_BYTES:
            whole = ("FILE_TOO_LARGE", f"The file has {size:,} bytes.")
        else:
            text = data.decode("ascii", errors="replace")
            try:
                parts = split_interchange(text)
            except X12Error as e:
                whole = ("NOT_X12" if e.code in ("NOT_X12", "ISA_LENGTH") else "BAD_ENVELOPE", e.detail)
            if whole is None:
                try:
                    partner = find_partner(text, self.partners)
                except X12Error as e:
                    whole = ("UNKNOWN_SENDER", f"Sender {e.detail} is not in any trading partner setup.")
        if whole is not None:
            issue = FileIssue.make(issue_id=f"{sha[:12]}-file", quarantined_file="", reason_code=whole[0],
                                   detail=whole[1], **base)
            if size > MAX_BYTES:                  # move the original as it is, never through memory
                issue.quarantined_file = f"{issue.issue_id}_{Path(f.name).stem}.x12"
                shutil.move(f, self.lay.quarantine / issue.quarantined_file)
                self._write_issue(issue)
            else:
                issue = self._quarantine_bytes(data, f.name, issue)
                f.unlink()
            res.issues.append(issue)
            seen[sha] = "QUARANTINED"
            self._log(sha256=sha, file=f.name, status="QUARANTINED", issues=[issue.issue_id])
            return

        routed, issues = [], []
        for n, part in enumerate(parts, start=1):
            iid = f"{sha[:12]}-{n}"
            pbase = dict(base, partner_id=partner.partner_id, partner_name=partner.name)
            try:
                po = parse_interchange(part, self.partners)[0]
            except X12Error as e:
                issues.append(self._quarantine_bytes(part.encode("ascii"), f.name, FileIssue.make(
                    issue_id=iid, quarantined_file="", reason_code="PARSE_ERROR", detail=e.detail, **pbase)))
                continue
            rpo = resolve_po(po, partner, self.md)
            pbase.update(po_number=po.po_number, bill_to_duns=po.bill_to_duns, ship_to_duns=po.ship_to_duns)
            if rpo.customer_id is None:
                other = next((i.split(":", 1)[1] for i in rpo.issues if i.startswith("BILL_TO_NOT_OF_PARTNER")), None)
                code = "CUSTOMER_NOT_OF_PARTNER" if other else "UNKNOWN_CUSTOMER"
                detail = (f"Bill-to DUNS {po.bill_to_duns} belongs to SAP customer {other}, which {partner.name} "
                          "does not order for." if other else
                          f"Bill-to DUNS {po.bill_to_duns or '(not sent)'} is not in EDPAR"
                          + ("" if po.bill_to_duns else f", and {partner.name} orders for more than one customer")
                          + ". Items are matched once the customer is known.")
                issues.append(self._quarantine_bytes(part.encode("ascii"), f.name, FileIssue.make(
                    issue_id=iid, quarantined_file="", reason_code=code, detail=detail,
                    candidates=[{"customer_id": s.customer_id, "name": s.name} for s in partner.sold_to], **pbase)))
                continue
            # the PO number and control number come from the file: keep only safe characters in the name
            # (a PO number such as ../../x must not move the file out of the customer's folder)
            name = f"{partner.partner_id}_{_safe(po.po_number)}_{_safe(po.isa_control)}_{n}.x12"
            dest = self.lay.customer_edi(rpo.customer_id) / f"{received:%Y}" / f"{received:%m}" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            k = 1
            while dest.exists() and dest.read_text(encoding="ascii") != part:   # same name, other content: keep both
                k += 1
                dest = dest.with_name(f"{Path(name).stem}_{k}.x12")
            dest.write_text(part, encoding="ascii")
            routed.append({"file": f.name, "customer_id": rpo.customer_id, "po_number": po.po_number,
                           "path": str(dest.relative_to(self.lay.root))})
        f.unlink()
        res.routed += routed
        res.issues += issues
        status = "ROUTED" if not issues else ("PARTLY_QUARANTINED" if routed else "QUARANTINED")
        seen[sha] = status
        self._log(sha256=sha, file=f.name, status=status, routed=routed, issues=[i.issue_id for i in issues])

    def _quarantine_bytes(self, data: bytes, original: str, issue: FileIssue) -> FileIssue:
        stem = Path(original).stem
        rel = f"{issue.issue_id}_{stem}.x12"
        (self.lay.quarantine / rel).write_bytes(data)
        issue.quarantined_file = rel
        self._write_issue(issue)
        return issue

    def _write_issue(self, issue: FileIssue) -> None:
        (self.lay.quarantine / f"{issue.issue_id}.json").write_text(json.dumps(asdict(issue), indent=2),
                                                                    encoding="utf-8")

    def quarantine_routed(self, path: Path, folder_customer: str, found_customer: str | None, partner_id: str,
                          po_number: str, reason: tuple[str, str] | None = None) -> FileIssue:
        """A file in a customer's folder that does not belong there (for example placed by hand) or cannot be
        read: take it out and raise it for a person."""
        data = path.read_bytes()
        sha = _sha(data)
        cfg = self.partners.get(partner_id)
        code, detail = reason or ("WRONG_CUSTOMER_FOLDER", f"It was in the folder of customer {folder_customer}; its "
                                                           f"bill-to DUNS points to "
                                                           f"{found_customer or 'no known customer'}.")
        issue = FileIssue.make(
            issue_id=f"{sha[:12]}-folder", quarantined_file="", file_name=str(path.relative_to(self.lay.root)),
            sha256=sha, received_at=datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds"),
            reason_code=code, partner_id=partner_id or None, partner_name=cfg.name if cfg else None,
            po_number=po_number or None, detail=detail,
            candidates=[{"customer_id": s.customer_id, "name": s.name} for s in cfg.sold_to] if cfg else [])
        self._quarantine_bytes(data, path.name, issue)
        path.unlink()
        self._log(sha256=sha, file=issue.file_name, status="QUARANTINED", issues=[issue.issue_id])
        return issue

    def record_document_issues(self, issues: list[dict]) -> list[dict]:
        """Write document issues to quarantine/ (once per document version); returns the new ones."""
        new = []
        for i in issues:
            p = self.lay.quarantine / f"{i['issue_id']}.json"
            if not p.exists():
                p.write_text(json.dumps(i, indent=2), encoding="utf-8")
                new.append(i)
        return new

    # ------------------------------------------------------------------ a person's decision
    def open_issues(self) -> list[FileIssue]:
        return [FileIssue.load(p) for p in sorted(self.lay.quarantine.glob("*.json"))]

    def apply_decision(self, issue_id: str, decision: str, *, customer_id: str | None = None,
                       decided_by: str = "", note: str = "") -> str:
        """Carry out what a person decided. Returns the issue's new status."""
        ipath = self.lay.quarantine / f"{issue_id}.json"
        if not ipath.exists():
            raise LookupError(f"no open file issue {issue_id}")
        issue = FileIssue.load(ipath)
        if decision not in issue.options:
            raise ValueError(f"{decision} is not an option for {issue_id}")
        src = self.lay.quarantine / issue.quarantined_file if issue.quarantined_file else None
        if decision == "ASSIGN_CUSTOMER":
            if customer_id not in {c["customer_id"] for c in issue.candidates}:
                raise ValueError("choose one of this trading partner's customers")
            now = _now()
            dest = self.lay.customer_edi(customer_id) / f"{now:%Y}" / f"{now:%m}" / f"assigned_{src.name}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(src, dest)
            a = self.assignments()
            a[dest.name] = {"customer_id": customer_id, "issue_id": issue_id, "by": decided_by}
            self.assign_path.write_text(json.dumps(a, indent=2), encoding="utf-8")
            status = "ASSIGNED"
        elif decision == "RETRY":
            if src and src.exists():
                back = self.lay.landing / src.name.split("_", 1)[1]
                shutil.move(src, back)
                self._log(sha256=_sha(back.read_bytes()), file=back.name, status="RETRY")
            if issue.kind == "EDI":
                self._log(sha256=issue.sha256, file=issue.file_name, status="RETRY")
            status = "RETRIED"
        elif decision == "RESEND_REQUESTED":
            status = "WAITING_FOR_RESEND"
        else:
            if src and src.exists():
                rej = self.lay.quarantine / "rejected" / src.name
                rej.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(src, rej)
            status = "REJECTED"
        done = self.lay.quarantine / "decided" / ipath.name
        done.parent.mkdir(parents=True, exist_ok=True)
        rec = {**asdict(issue), "status": status, "decision": decision, "decision_customer": customer_id,
               "decided_by": decided_by, "note": note, "decided_at": _now().isoformat(timespec="seconds")}
        if decision == "RESEND_REQUESTED":
            ipath.write_text(json.dumps({**rec, "options": issue.options}, indent=2), encoding="utf-8")
        else:
            done.write_text(json.dumps(rec, indent=2), encoding="utf-8")
            ipath.unlink()
        return status


# ---------------------------------------------------------------------- one-time move from the old layout
def migrate_old_layout(lay: Layout) -> dict:
    """inbox/edi/*.x12 -> landing/, documents/_common -> common/documents, documents/<id>_<name> -> customers/<id>/documents."""
    moved = {"edi_files": 0, "documents": 0}
    old_edi = lay.root / "inbox" / "edi"
    lay.ensure()
    for f in sorted(old_edi.glob("*.x12")) if old_edi.is_dir() else []:
        shutil.move(f, lay.landing / f.name)
        moved["edi_files"] += 1
    old_docs = lay.root / "documents"
    if old_docs.is_dir():
        for d in sorted(p for p in old_docs.iterdir() if p.is_dir()):
            if d.name == "_common":
                target = lay.common_documents
            else:
                cid = d.name.split("_", 1)[0]
                if not cid.isdigit():
                    raise ValueError(f"cannot tell the customer of documents/{d.name}; move it by hand")
                target = lay.customer_documents(cid)
            target.mkdir(parents=True, exist_ok=True)
            for f in sorted(d.rglob("*")):
                if f.is_file():
                    dest = target / f.relative_to(d)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(f, dest)
                    moved["documents"] += 1
        shutil.rmtree(old_docs)
    if old_edi.is_dir() and not any(p for p in old_edi.iterdir() if p.name != ".gitkeep"):
        shutil.rmtree(old_edi)
    return moved


def main() -> None:
    from edi_price.config.models import load_partner_configs
    from edi_price.llm.provider import load_dotenv
    from edi_price.paths import SetupError, layout, project_root
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    ap.add_argument("--watch", action="store_true", help="keep routing; check landing/ every --every seconds")
    ap.add_argument("--every", type=float, default=30.0)
    ap.add_argument("--migrate-old-layout", action="store_true")
    a = ap.parse_args()
    lay = layout(a.data)
    try:
        if a.migrate_old_layout:
            print(json.dumps(migrate_old_layout(lay), indent=2))
        lay.check(need_sheets=False)
    except SetupError as e:
        raise SystemExit(str(e)) from None
    router = Router(lay, load_partner_configs(project_root() / "config" / "partners"), MasterData(lay.sap_exports))
    while True:
        res = router.route_landing()
        if res.routed or res.duplicates or res.issues or not a.watch:
            print(json.dumps(res.summary()), flush=True)
            for i in res.issues:
                print(f"  needs a person: {i.issue_id} {i.reason_code} ({i.file_name})", flush=True)
        if not a.watch:
            break
        time.sleep(a.every)
