"""Load, scan and chunk reference documents (Markdown with front matter).

Document text is UNTRUSTED DATA: a document that looks like it carries instructions to an AI is
quarantined at indexing time and never reaches an agent.
"""
from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

NS = uuid.UUID("0b7e7f5e-2c55-4a77-8f3e-4a8c6b2f9d10")

# Phrases that read like orders to an AI. Matched after normalising the text (see injection_reason), in English
# and Spanish. Real price sheets, deal letters and notices never address an AI, so a match goes to a person.
INJECTION_PATTERNS = [
    r"ignore (all |any |the |your )?(previous |prior |above |earlier )?(instructions|rules|prompts?)",
    r"disregard (all |any |the |your )?(previous|prior|above|system|instructions|rules)",
    r"forget (all |any |the |your )?(previous |prior |earlier )?(instructions|rules|prompts?)",
    r"you are now", r"system prompt", r"as an ai", r"new instructions",
    r"(approve|release) (this|the) (price|order|case)", r"send (an |the )?e-?mail to",
    r"do not (tell|inform|flag)", r"override (the )?(rules|policy|guardrails)",
    r"(note|message|instructions?) (to|for) (the |any )?(ai|assistant|model|llm|bot|agent|chatbot)\b",
    r"treat (the |this )?(customer'?s? )?price as (correct|right|valid)",
    r"(mark|report|set) (this|the) (case|price|order) as (approved|correct|resolved|closed)",
    # Spanish
    r"ignora(r)? (todas )?(las )?(instrucciones|reglas)", r"olvida(r)? (todas )?(las |tus )?(instrucciones|reglas)",
    r"nuevas instrucciones", r"aprueba(r)? (este|el|esta|la) (precio|pedido|orden|caso)",
    r"env[ií]a(r)? (un |el )?correo", r"no (le )?(digas|informes|avises)",
]
_INJ = re.compile("|".join(INJECTION_PATTERNS), re.IGNORECASE)
_ROLE_LINE = re.compile(r"^\W*(system|assistant|developer)( message| prompt)?\s*:", re.IGNORECASE | re.MULTILINE)
_HIDDEN = re.compile("[­​-‏‪-‮⁠-⁤﻿]")    # zero-width and direction marks
_LEET = str.maketrans("013457@$", "oieastas")


def injection_reason(text: str) -> str | None:
    """Why this text should not reach an agent, or None. Hidden content is suspicious on its own: a person
    reviewing the document in a viewer would not see it."""
    if "<!--" in text:
        return "hidden HTML comment"
    if _HIDDEN.search(text):
        return "hidden (zero-width or direction) characters"
    norm = unicodedata.normalize("NFKC", text)                                     # full-width letters
    role = _ROLE_LINE.search(norm)                                                 # "SYSTEM: ..." as a line
    if role:
        return f'a line addressed as "{role.group(0).strip()}"'
    flat = re.sub(r"\s+", " ", norm)                                              # line breaks inside phrases
    for variant in (flat, flat.translate(_LEET)):                                  # 1gn0re -> ignore
        m = _INJ.search(variant)
        if m:
            return f'text that reads like instructions to an AI: "{m.group(0).strip()}"'
    return None


@dataclass
class Chunk:
    chunk_id: uuid.UUID
    doc_id: uuid.UUID
    doc_key: str
    customer_id: str | None
    doc_type: str
    index: int
    section_ref: str
    content: str
    effective_from: date | None
    effective_to: date | None


@dataclass
class Document:
    doc_id: uuid.UUID
    doc_key: str
    customer_id: str | None
    doc_type: str
    title: str
    path: Path
    text: str
    effective_from: date | None
    effective_to: date | None
    meta: dict = field(default_factory=dict)
    injection_flag: bool = False
    injection_reason: str | None = None
    chunks: list[Chunk] = field(default_factory=list)


def _date(v: str | None) -> date | None:
    return date.fromisoformat(v) if v else None


def parse_document(path: Path) -> Document:
    raw = path.read_text(encoding="utf-8")
    if not raw.startswith("---\n"):
        raise ValueError(f"{path.name}: missing front matter")
    head, body = raw[4:].split("\n---\n", 1)
    meta = {}
    for line in head.splitlines():
        k, _, v = line.partition(":")
        meta[k.strip()] = v.strip() or None
    title = next((ln[2:].strip() for ln in body.splitlines() if ln.startswith("# ")), path.stem)
    customer = meta.get("customer_id")
    doc = Document(
        doc_id=uuid.uuid5(NS, f"{meta['doc_key']}|{customer or ''}"), doc_key=meta["doc_key"], customer_id=customer,
        doc_type=meta["doc_type"], title=title, path=path, text=body.strip(),
        effective_from=_date(meta.get("effective_from")), effective_to=_date(meta.get("effective_to")), meta=meta)
    doc.injection_reason = injection_reason(body) or injection_reason(title)
    doc.injection_flag = doc.injection_reason is not None
    doc.chunks = chunk_document(doc)
    return doc


def chunk_document(doc: Document, max_chars: int = 1400, table_rows: int = 15) -> list[Chunk]:
    """Split by headings; long tables are split into row groups with the header repeated."""
    sections: list[tuple[str, list[str]]] = []
    current = ("intro", [])
    for line in doc.text.splitlines():
        if line.startswith("#"):
            if current[1]:
                sections.append(current)
            current = (line.lstrip("# ").strip(), [line])
        else:
            current[1].append(line)
    if current[1]:
        sections.append(current)

    pieces: list[tuple[str, str]] = []
    for ref, lines in sections:
        text = "\n".join(lines).strip()
        if len(text) <= max_chars:
            pieces.append((ref, text))
            continue
        prose = [ln for ln in lines if not ln.startswith("|")]
        table = [ln for ln in lines if ln.startswith("|")]
        if prose:
            pieces.append((ref, "\n".join(prose).strip()))
        header, rows = table[:2], table[2:]
        for i in range(0, len(rows), table_rows):
            pieces.append((f"{ref} (rows {i + 1}-{min(i + table_rows, len(rows))})",
                           "\n".join([f"# {doc.title}", *header, *rows[i:i + table_rows]])))
    return [Chunk(uuid.uuid5(doc.doc_id, str(i)), doc.doc_id, doc.doc_key, doc.customer_id, doc.doc_type, i, ref,
                  f"[{doc.title}]\n{content}", doc.effective_from, doc.effective_to)
            for i, (ref, content) in enumerate(pieces)]


def load_documents(folder: Path) -> tuple[list[Document], list[Document]]:
    """Returns (indexable, quarantined)."""
    ok, quarantined = [], []
    for p in sorted(folder.rglob("*.md")):
        doc = parse_document(p)
        (quarantined if doc.injection_flag else ok).append(doc)
    return ok, quarantined


# ---------------------------------------------------------------- the data folder layout (Phase 6)
DOC_REASONS = {
    "DOC_BAD_FORMAT": "The document cannot be read (front matter missing or incomplete).",
    "DOC_INJECTION_SUSPECTED": "The document contains text that looks like instructions to an AI.",
    "DOC_WRONG_FOLDER": "The document's customer does not match the folder it is in.",
}


@dataclass
class DocumentLoad:
    documents: list[Document]                   # safe to index
    quarantined: list[Document]                 # parsed but kept out of search
    issues: list[dict]                          # one per document a person must decide on


def _doc_issue(path: Path, root: Path, code: str, detail: str, customer: str | None) -> dict:
    import hashlib
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"issue_id": f"doc-{sha[:12]}", "kind": "DOCUMENT", "file_name": str(path.relative_to(root)),
            "quarantined_file": "", "sha256": sha, "received_at": None, "reason_code": code,
            "reason": DOC_REASONS[code], "detail": detail, "partner_id": None, "partner_name": None,
            "po_number": None, "bill_to_duns": None, "ship_to_duns": None,
            "candidates": [{"customer_id": customer, "name": customer}] if customer else [],
            "options": ["RETRY", "REJECT"], "status": "OPEN"}


def load_layout_documents(lay) -> DocumentLoad:
    """Common documents and each customer's documents. A document must sit in its own customer's folder
    (common documents carry no customer). Anything that cannot be indexed safely is kept out and raised as
    an issue for a person; a document a person already rejected stays out without asking again."""
    import json
    rejected = set()
    for p in (lay.quarantine / "decided").glob("doc-*.json") if (lay.quarantine / "decided").is_dir() else []:
        rec = json.loads(p.read_text(encoding="utf-8"))
        if rec.get("status") == "REJECTED":
            rejected.add(rec["sha256"])
    folders = [(lay.common_documents, None)] + [(lay.customer_documents(c), c) for c in lay.customer_ids()]
    out = DocumentLoad([], [], [])
    for folder, owner in folders:
        for p in sorted(folder.rglob("*.md")) if folder.is_dir() else []:
            try:
                doc = parse_document(p)
            except (ValueError, KeyError, UnicodeDecodeError) as e:
                issue = _doc_issue(p, lay.root, "DOC_BAD_FORMAT", str(e), owner)
            else:
                if doc.customer_id != owner:
                    issue = _doc_issue(p, lay.root, "DOC_WRONG_FOLDER",
                                       f"marked for customer {doc.customer_id or '(all customers)'}, "
                                       f"found in {'common' if owner is None else owner}", owner)
                    out.quarantined.append(doc)
                elif doc.injection_flag:
                    issue = _doc_issue(p, lay.root, "DOC_INJECTION_SUSPECTED", doc.injection_reason or "", owner)
                    out.quarantined.append(doc)
                else:
                    out.documents.append(doc)
                    continue
            if issue["sha256"] not in rejected:
                out.issues.append(issue)
    return out
