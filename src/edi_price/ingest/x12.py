"""Config-driven X12 850 / 875 parser with envelope validation.

Deterministic code: no LLM. Separators are read from the ISA segment; segment/element positions for
header, lines and allowances come from the partner config.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, Field

from edi_price.config.models import PartnerConfig

ISA_LENGTH = 106          # including the segment terminator


class X12Error(ValueError):
    """Envelope or structure problem: the file is quarantined, never guessed at."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


class ParsedAllowance(BaseModel):
    partner_code: str
    condition_code: str | None          # mapped via partner config; None = unknown code
    rate: Decimal                       # per `uom`, as a positive amount off the price
    uom: str | None
    handling: str | None = None         # method of handling as sent (G72-02 / SAC-12), e.g. 02 off invoice, 01 bill back
    off_invoice: bool = True            # only off-invoice allowances reduce the order's net price


class ParsedLine(BaseModel):
    line_no: int                        # position in the transaction (1, 2, ...); partners may leave PO1-01 blank
    qty: Decimal
    uom_raw: str
    sap_uom: str | None                 # via partner uom_map; None = unknown UOM
    unit_price: Decimal | None          # None = the partner sends no price (e.g. "PRICING NOT SENT")
    price_basis: str | None = None
    partner_line_id: str | None = None  # PO1-01 as sent, if any
    product_qualifier: str
    product_id: str
    allowances: list[ParsedAllowance] = Field(default_factory=list)


class ParsedPO(BaseModel):
    partner_id: str
    partner_config_version: int
    doc_type: str
    po_number: str
    po_date: date
    is_revision: bool
    bill_to_duns: str | None
    ship_to_duns: str | None
    pickup: bool
    requested_ship_date: date | None
    interchange_at: datetime
    isa_control: str
    gs_control: str
    st_control: str
    lines: list[ParsedLine]
    warnings: list[str] = Field(default_factory=list)


def _isa_end(text: str) -> int:
    """Index of the segment terminator after ISA16 (ISA has 16 elements, ISA16 is one character)."""
    if not text.startswith("ISA") or len(text) < 20:
        raise X12Error("NOT_X12", "file does not start with an ISA segment")
    elem, pos = text[3], 3                 # pos = separator before ISA01
    for _ in range(15):                    # advance to the separator before ISA16
        pos = text.find(elem, pos + 1)
        if pos < 0:
            raise X12Error("NOT_X12", "ISA segment is incomplete")
    return pos + 2


def _split(text: str) -> tuple[list[list[str]], str]:
    end = _isa_end(text)
    elem, term = text[3], text[end]
    segs = [s.strip("\r\n ").split(elem) for s in text.split(term)]
    return [s for s in segs if s and s[0]], elem


def _ref(seg: list[str], ref: str) -> str | None:
    idx = int(ref.split(".")[1])
    return seg[idx] if idx < len(seg) and seg[idx] != "" else None


_NUMBER = re.compile(r"-?(\d{1,15}(\.\d{0,6})?|\.\d{1,6})")


def _dec(value: str | None, what: str) -> Decimal:
    """X12 numbers as plain decimals only. NaN, Infinity and exponents (1E+999999) are refused, so they can
    never reach the price arithmetic; the file goes to a person instead."""
    v = (value or "").strip()
    if not _NUMBER.fullmatch(v):
        raise X12Error("BAD_NUMBER", f"{what}={value!r}")
    try:
        return Decimal(v)
    except InvalidOperation as e:
        raise X12Error("BAD_NUMBER", f"{what}={value!r}") from e


def _date(value: str | None) -> date | None:
    if not value:
        return None
    if len(value) == 8:
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    if len(value) == 6:
        return date(2000 + int(value[:2]), int(value[2:4]), int(value[4:]))
    raise X12Error("BAD_DATE", value)


# Line warnings that stop the automatic check for that one line (code:line_no:partner code). The PO is kept;
# a person sees what was sent and decides (rule 10).
LINE_REVIEW = ("ALLOWANCE_NOT_PER_UNIT", "CHARGE_SENT")


def line_review(warnings: list[str], line_no: int) -> list[str]:
    """Warnings that send this line to a person instead of the price check."""
    return [w for w in warnings if w.split(":")[0] in LINE_REVIEW and w.split(":")[1] == str(line_no)]


def _product(seg: list[str], lm) -> tuple[str, str]:
    """(qualifier, id) for the configured product type. Partners send the PO1 pairs in varying order
    (Newegg: VP, UP, MG / VP, MG, UP on the next line), so look for the qualifier among all pairs from the
    configured position on; if it is not sent, keep the pair at the configured position."""
    start = int(lm.product_qualifier.split(".")[1])
    if lm.segment == "PO1":
        for i in range(start, len(seg) - 1, 2):
            if seg[i] == lm.product_id_type and seg[i + 1]:
                return seg[i], seg[i + 1].strip()
    return _ref(seg, lm.product_qualifier) or "", (_ref(seg, lm.product_id) or "").strip()


def validate_envelope(segs: list[list[str]]) -> list[tuple[int, int]]:
    """Check ISA/GS/GE/IEA and every ST/SE pair; return (start, end) indexes of each transaction set."""
    ids = [s[0] for s in segs]
    if ids[:2] != ["ISA", "GS"] or ids[-2:] != ["GE", "IEA"]:
        raise X12Error("ENVELOPE", "expected ISA, GS ... GE, IEA (one functional group)")
    if ids.count("GS") != 1:
        raise X12Error("ENVELOPE", "more than one functional group per interchange is not supported")
    sets, start = [], None
    for i, sid in enumerate(ids):
        if sid == "ST":
            if start is not None:
                raise X12Error("ENVELOPE", "ST without a closing SE")
            start = i
        elif sid == "SE":
            if start is None:
                raise X12Error("ENVELOPE", "SE without an ST")
            if int(segs[i][1]) != i - start + 1:
                raise X12Error("SE_COUNT", f"SE01={segs[i][1]} but {i - start + 1} segments")
            if segs[i][2] != segs[start][2]:
                raise X12Error("CONTROL", "SE02 does not match ST02")
            sets.append((start, i))
            start = None
    if not sets or start is not None:
        raise X12Error("ENVELOPE", "no complete transaction set")
    if int(segs[-2][1]) != len(sets) or segs[-2][2] != segs[1][6]:
        raise X12Error("CONTROL", "GE does not match GS or the number of transaction sets")
    if int(segs[-1][1]) != 1 or segs[-1][2] != segs[0][13]:
        raise X12Error("CONTROL", "IEA does not match ISA")
    return sets


def sender_of(text: str) -> tuple[str, str]:
    segs, _ = _split(text)
    return segs[0][5].strip(), segs[0][6].strip()


def find_partner(text: str, configs: dict[str, PartnerConfig]) -> PartnerConfig:
    qual, sid = sender_of(text)
    for cfg in configs.values():
        if cfg.isa_sender.qualifier == qual and cfg.isa_sender.id == sid:
            return cfg
    raise X12Error("UNKNOWN_SENDER", f"{qual}/{sid}")


def parse_interchange(text: str, configs: dict[str, PartnerConfig]) -> list[ParsedPO]:
    """Every purchase order in one interchange. Any unexpected problem quarantines the file (X12Error)."""
    try:
        if _isa_end(text) != ISA_LENGTH - 1:
            raise X12Error("ISA_LENGTH", "ISA segment must be fixed width (106 characters)")
        segs, _ = _split(text)
        sets = validate_envelope(segs)
        cfg = find_partner(text, configs)
        return [_parse_transaction(segs[0], segs[1], segs[a:b + 1], cfg) for a, b in sets]
    except X12Error:
        raise
    except Exception as e:                      # never crash the pipeline on a malformed file
        raise X12Error("PARSE_ERROR", f"{type(e).__name__}: {e}") from e


def parse_x12(text: str, configs: dict[str, PartnerConfig]) -> ParsedPO:
    """The single purchase order in an interchange (tests and tools); use parse_interchange for files."""
    pos = parse_interchange(text, configs)
    if len(pos) != 1:
        raise X12Error("ENVELOPE", f"{len(pos)} transaction sets; use parse_interchange")
    return pos[0]


def _parse_transaction(isa: list[str], gs: list[str], segs: list[list[str]], cfg: PartnerConfig) -> ParsedPO:
    st = segs[0]
    if st[1] != cfg.doc_type:
        raise X12Error("DOC_TYPE", f"partner {cfg.partner_id} sends {cfg.doc_type}, file is {st[1]}")

    hdr_seg = cfg.header.po_number.split(".")[0]
    hdr = next((s for s in segs if s[0] == hdr_seg), None)
    if hdr is None:
        raise X12Error("MISSING_SEGMENT", hdr_seg)
    po_number = _ref(hdr, cfg.header.po_number)
    po_date = _date(_ref(hdr, cfg.header.po_date))
    if not po_number or not po_date:
        raise X12Error("MISSING_ELEMENT", "PO number or date")
    is_revision = (hdr_seg == "BEG" and hdr[1] == "05") or (hdr_seg == "G50" and hdr[1] == "R")
    warnings: list[str] = []

    n1: dict[str, list[list[str]]] = {}
    for s in segs:
        if s[0] == "N1" and len(s) > 1:
            n1.setdefault(s[1], []).append(s)

    def duns(qualifier: str) -> str | None:
        found = n1.get(qualifier, [])
        if len(found) > 1:
            # e.g. a sample with three N1*ST: never pick one silently; the party escalates
            warnings.append(f"MULTIPLE_N1:{qualifier}")
            return None
        s = found[0] if found else None
        return s[4] if s and len(s) > 4 and s[3] == cfg.header.duns_qualifier else None

    bill_to, ship_to = duns(cfg.header.bill_to_qualifier), duns(cfg.header.ship_to_qualifier)
    pick = cfg.pickup_indicator
    pickup = any(s[0] == pick.segment and _ref(s, pick.element) in pick.values for s in segs)
    ship = next((_date(s[2]) for s in segs if (s[0] == "DTM" and s[1] == "010") or (s[0] == "G62" and s[1] == "10")),
                None)

    lm, am = cfg.lines, cfg.allowances
    lines: list[ParsedLine] = []
    for s in segs:
        if s[0] == lm.segment:
            qual, pid = _product(s, lm)
            uom = _ref(s, lm.uom) or ""
            sap_uom = cfg.uom_map.get(uom)
            if sap_uom is None:
                warnings.append(f"UNKNOWN_UOM:{uom}")
            raw_price = _ref(s, lm.unit_price)
            if raw_price is None:
                warnings.append(f"PRICE_NOT_SENT:{len(lines) + 1}")
            qty = _dec(_ref(s, lm.qty), "qty")
            price = None if raw_price is None else _dec(raw_price, "unit price")
            if qty <= 0 or (price is not None and price < 0):
                raise X12Error("BAD_NUMBER", f"line {len(lines) + 1}: quantity {qty}, price {price}")
            lines.append(ParsedLine(
                line_no=len(lines) + 1, partner_line_id=(s[1] or None) if lm.segment == "PO1" else None,
                qty=qty, uom_raw=uom, sap_uom=sap_uom,
                unit_price=price,
                price_basis=_ref(s, lm.price_basis) if lm.price_basis else None,
                product_qualifier=qual, product_id=pid))
        elif s[0] == am.segment:
            kind = (_ref(s, am.indicator) or "A") if am.indicator else "A"
            code = _ref(s, am.code) or ""
            if kind == "N":
                # SAC*N: information only (e.g. Walmart's handling notes); no money moves
                continue
            if not lines:
                # order-level allowance (e.g. G72*97*02******-678760): code cannot split it across lines fairly
                warnings.append(f"HEADER_ALLOWANCE:{code}")
                continue
            line_no = lines[-1].line_no
            if kind == "C":
                # a charge on the line (adds to the price); the waterfall only knows allowances: a person decides
                warnings.append(f"CHARGE_SENT:{line_no}:{code}")
                continue
            raw_rate, uom_sent = _ref(s, am.rate), _ref(s, am.uom)
            if raw_rate is None:
                total = _ref(s, am.total) if am.total else None
                qty = lines[-1].qty
                if total is None or qty <= 0:
                    # a percent only (SAC-07) or nothing usable: these customers do not use percent allowances,
                    # so a person decides
                    warnings.append(f"ALLOWANCE_NOT_PER_UNIT:{line_no}:{code}")
                    continue
                # a line total (decided 2026-12-13): amount per ordered unit = total / quantity, in the line's UOM
                amount = _dec(total, "allowance total").scaleb(-am.total_decimals)
                raw_rate, uom_sent = str((amount / qty).quantize(Decimal("0.0001"))), lines[-1].uom_raw
                warnings.append(f"ALLOWANCE_FROM_TOTAL:{line_no}:{code}:{amount}/{qty}")
            handling = _ref(s, am.handling) if am.handling else None
            cond = am.code_map.get(code)
            if cond is None:
                warnings.append(f"UNKNOWN_ALLOWANCE_CODE:{code}")
            lines[-1].allowances.append(ParsedAllowance(
                partner_code=code, condition_code=cond,
                # partners send allowances as negative (G72*97*02***-4.8) or positive (SAC*A ... 4.80); every
                # mapped code is an allowance, so store the amount taken off the price
                rate=abs(_dec(raw_rate, "allowance rate")),
                uom=uom_sent, handling=handling,
                off_invoice=handling is None or handling in am.off_invoice_handling))
    if not lines:
        raise X12Error("NO_LINES", "transaction has no line items")

    yymmdd, hhmm = isa[9], isa[10]
    return ParsedPO(
        partner_id=cfg.partner_id, partner_config_version=cfg.version, doc_type=cfg.doc_type,
        po_number=po_number, po_date=po_date, is_revision=is_revision,
        bill_to_duns=bill_to, ship_to_duns=ship_to,
        pickup=pickup, requested_ship_date=ship,
        interchange_at=datetime(2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:]),
                                int(hhmm[:2]), int(hhmm[2:])),
        isa_control=isa[13], gs_control=gs[6], st_control=st[2], lines=lines, warnings=warnings)
