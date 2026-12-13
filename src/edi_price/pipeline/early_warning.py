"""Deterministic pipeline: ingest files → resolve → price → early warning and blocked-line analysis.

No LLM here. The output (lines, waterfalls, hypothesis candidates) is what the agents receive in Phase 2.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from edi_price.config.models import load_condition_types, load_partner_configs
from edi_price.domain.state import Waterfall
from edi_price.domain.tools import PriceCandidate
from edi_price.ingest.registry import FileRegistry
from edi_price.ingest.router import FileIssue, Router
from edi_price.ingest.sap_exports import BlockedLine, MasterData, read_blocked
from edi_price.ingest.x12 import X12Error, line_review, parse_interchange
from edi_price.matching.parties import ResolvedPO, resolve_po
from edi_price.matching.sap_match import BlockedMatch, index_pos, match_blocked
from edi_price.paths import Layout
from edi_price.pricing.calculator import CENT, Calculator, UomConverter, customer_net
from edi_price.pricing.hypotheses import LineContext, test_price_hypotheses
from edi_price.pricing.store import PriceStore

REPO = Path(__file__).resolve().parents[3]


@dataclass
class LineResult:
    customer_id: str | None
    po_number: str
    po_version: int
    line_no: int
    material: str | None
    stage: str                                   # EARLY_WARNING | BLOCKED_ORDER
    flagged: bool
    escalate: str | None = None                  # UNKNOWN_PARTY | UNKNOWN_ITEM | NO_PRICE_ROW | EDI_MISSING | PRICE_NOT_SENT
    expected_net: Decimal | None = None
    customer_net: Decimal | None = None
    sap_net: Decimal | None = None
    idoc_price: Decimal | None = None
    waterfall: Waterfall | None = None
    candidates: list[PriceCandidate] = field(default_factory=list)

    @property
    def key(self) -> tuple:
        return (self.customer_id, self.po_number, self.po_version, self.line_no)


class Pipeline:
    def __init__(self, data_dir: Path, config_dir: Path = REPO / "config", tolerance: Decimal = CENT):
        self.data = data_dir
        self.lay = Layout(data_dir).check()
        self.partners = load_partner_configs(config_dir / "partners")
        types = load_condition_types(config_dir / "condition_types.yaml").condition_types
        self.codes = [t.code for t in types]
        self.calc = Calculator(types)
        self.md = MasterData(self.lay.sap_exports)
        self.conv = UomConverter(self.md)
        self.store = PriceStore.from_folder(self.lay.price_sheets, self.codes)
        self.tolerance = tolerance
        self.registry = FileRegistry()
        self.router = Router(self.lay, self.partners, self.md)
        self.routing = None                       # what this run's routing did (RouteResult)
        self.issues: list[FileIssue] = []         # files a person must decide on, raised by this run
        self.quarantined: list[tuple[str, str]] = []
        self.pos: list[ResolvedPO] = []
        self.versions: dict[int, int] = {}       # id(ResolvedPO) -> version
        self.by_key: dict[tuple, ResolvedPO] = {}  # (customer_id, po_number, version) -> PO

    # ---------------------------------------------------------------- ingest
    def ingest_edi(self) -> list[ResolvedPO]:
        """Route what is in landing/, then read every customer's EDI folder. A file whose purchase orders do
        not belong to the folder's customer is taken out and raised for a person; nothing is read twice."""
        self.routing = self.router.route_landing()
        self.issues += self.routing.issues
        assigned = self.router.assignments()
        for cid in self.lay.customer_ids():
            for f in sorted(self.lay.customer_edi(cid).rglob("*.x12")):
                rec = self.registry.register(f, "EDI")
                if rec.status == "DUPLICATE":
                    continue
                try:
                    parsed_pos = parse_interchange(f.read_text(encoding="ascii", errors="replace"), self.partners)
                except X12Error as e:
                    rec.status, rec.error = "QUARANTINED", str(e)
                    self.issues.append(self.router.quarantine_routed(f, cid, None, "", "", reason=("PARSE_ERROR",
                                                                                                    e.detail)))
                    continue
                a = assigned.get(f.name)
                resolved = [resolve_po(p, self.partners[p.partner_id], self.md, a["customer_id"] if a else None)
                            for p in parsed_pos]
                wrong = next((r for r in resolved if r.customer_id != cid), None)
                if wrong is not None:
                    rec.status, rec.error = "QUARANTINED", "WRONG_CUSTOMER_FOLDER"
                    self.issues.append(self.router.quarantine_routed(f, cid, wrong.customer_id, wrong.parsed.partner_id,
                                                                     wrong.parsed.po_number))
                    continue
                rec.status = "PARSED"
                self.pos += resolved
        self.quarantined = [(i.file_name, i.reason_code) for i in self.issues]
        seen: dict[tuple, int] = {}
        for p in sorted(self.pos, key=lambda p: p.parsed.interchange_at):
            k = (p.customer_id or p.parsed.bill_to_duns, p.parsed.po_number)
            seen[k] = seen.get(k, 0) + 1
            self.versions[id(p)] = seen[k]
            self.by_key[(p.customer_id, p.parsed.po_number, seen[k])] = p
        return self.pos

    # --------------------------------------------------------- early warning
    def _context(self, rpo: ResolvedPO, line_no: int, idoc: Decimal | None = None):
        raw = next(ln for ln in rpo.parsed.lines if ln.line_no == line_no)
        res = next(ln for ln in rpo.lines if ln.line_no == line_no)
        found = self.store.lookup(rpo.customer_id, rpo.ship_to_id, res.material, rpo.parsed.po_date)
        if found is None:
            return None
        row, specific = found
        return LineContext(
            customer_id=rpo.customer_id, ship_to_id=rpo.ship_to_id, material=res.material,
            pricing_date=rpo.parsed.po_date, order_received_on=rpo.parsed.interchange_at.date(),
            pickup=rpo.parsed.pickup, pack=self.conv.pack(res.material), raw_line=raw,
            customer_net=customer_net(raw, res.material, self.conv, row.price_uom), row=row,
            ship_to_specific=specific, idoc_price=idoc, tolerance=self.tolerance)

    def early_warning(self, rpo: ResolvedPO) -> list[LineResult]:
        out = []
        version = self.versions[id(rpo)]
        for res in rpo.lines:
            base = dict(customer_id=rpo.customer_id, po_number=rpo.parsed.po_number, po_version=version,
                        line_no=res.line_no, material=res.material, stage="EARLY_WARNING")
            if rpo.unknown_duns or not rpo.customer_id or not rpo.ship_to_id:
                out.append(LineResult(**base, flagged=True, escalate="UNKNOWN_PARTY"))
                continue
            if res.material is None:
                out.append(LineResult(**base, flagged=True, escalate="UNKNOWN_ITEM"))
                continue
            raw = next(ln for ln in rpo.parsed.lines if ln.line_no == res.line_no)
            if raw.unit_price is None:
                # nothing to compare at order time (partner sends no price); the billing check covers it
                out.append(LineResult(**base, flagged=False))
                continue
            header_allowance = any(w.startswith("HEADER_ALLOWANCE") for w in rpo.parsed.warnings)
            if (raw.sap_uom is None or header_allowance or any(a.condition_code is None for a in raw.allowances)
                    or line_review(rpo.parsed.warnings, res.line_no)):
                # a UOM or allowance code the config does not know, or an allowance with no per-unit rate or a
                # charge on the line: never guess, ask EDI/IT
                out.append(LineResult(**base, flagged=True, escalate="UNKNOWN_EDI_PATTERN"))
                continue
            ctx = self._context(rpo, res.line_no)
            if ctx is None:
                out.append(LineResult(**base, flagged=True, escalate="NO_PRICE_ROW"))
                continue
            wf = self.calc.waterfall(ctx.row, ctx.ship_to_specific, ctx.pickup)
            flagged = abs(ctx.customer_net - wf.expected_net) > self.tolerance
            out.append(LineResult(**base, flagged=flagged, expected_net=wf.expected_net,
                                  customer_net=ctx.customer_net, waterfall=wf,
                                  candidates=test_price_hypotheses(ctx, self.store, self.calc) if flagged else []))
        return out

    # ---------------------------------------------------------- blocked lines
    def blocked_lines(self) -> list[BlockedLine]:
        rows: list[BlockedLine] = []
        for f in sorted((self.data / "inbox" / "sap_exports").glob("blocked_orders_*.csv")):
            if self.registry.register(f, "SAP_BLOCKED").status != "DUPLICATE":
                rows += read_blocked(f)
        return rows

    def analyze_blocked(self, matches: list[BlockedMatch]) -> list[LineResult]:
        out = []
        for m in matches:
            b = m.blocked
            if m.po is None or m.line_no is None:
                out.append(LineResult(b.sold_to, b.customer_po, 0, b.line_no, b.material, "BLOCKED_ORDER", True,
                                      escalate="EDI_MISSING", sap_net=b.net_price, idoc_price=b.customer_expected_price))
                continue
            base = dict(customer_id=m.po.customer_id, po_number=m.po.parsed.po_number,
                        po_version=self.versions[id(m.po)], line_no=m.line_no, material=b.material,
                        stage="BLOCKED_ORDER", sap_net=b.net_price, idoc_price=b.customer_expected_price)
            raw = next(ln for ln in m.po.parsed.lines if ln.line_no == m.line_no)
            if raw.unit_price is None:
                # the customer's order carried no price: only SAP's and the IDoc's prices can be compared
                out.append(LineResult(**base, flagged=True, escalate="PRICE_NOT_SENT"))
                continue
            ctx = self._context(m.po, m.line_no, b.customer_expected_price)
            if ctx is None:
                out.append(LineResult(**base, flagged=True, escalate="NO_PRICE_ROW"))
                continue
            wf = self.calc.waterfall(ctx.row, ctx.ship_to_specific, ctx.pickup)
            out.append(LineResult(**base, flagged=True, expected_net=wf.expected_net, customer_net=ctx.customer_net,
                                  waterfall=wf, candidates=test_price_hypotheses(ctx, self.store, self.calc)))
        return out

    def run(self) -> dict:
        self.ingest_edi()
        early = [r for p in self.pos for r in self.early_warning(p)]
        matches = match_blocked(self.blocked_lines(), index_pos(self.pos))
        blocked = self.analyze_blocked(matches)
        return {"early": early, "blocked": blocked, "matches": matches}


def summarize(result: dict, pipe: Pipeline) -> dict:
    early, blocked, matches = result["early"], result["blocked"], result["matches"]
    return {
        "files": pipe.registry.counts(),
        "quarantined": len(pipe.quarantined),
        "pos": len(pipe.pos),
        "pos_traced": sum(1 for p in pipe.pos if p.traced),
        "lines": len(early),
        "early_warnings": sum(1 for r in early if r.flagged and not r.escalate),
        "escalations": sum(1 for r in early if r.escalate),
        "blocked_lines": len(blocked),
        "blocked_matched": sum(1 for m in matches if m.problem is None),
        "blocked_match_problems": sum(1 for m in matches if m.problem),
    }


def as_of(d: date) -> str:
    return d.isoformat()
