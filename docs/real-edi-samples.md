# Parser check against published partner samples

The project runs on synthetic data. To check that the parser handles real partner layouts, the sample
850 and 875 files published in eight retailer and distributor implementation guides were parsed locally
(2026-12-12), each with a partner config written from that partner's guide.

The real files are **not** in this repo (they carry real company names and identifiers). The tests in
`tests/test_x12_parser.py` reproduce each problem shape with fictional values.

Sources: Harris Teeter 875 guide (Kroger EDI portal PDF, UCS 4010); the Stedi EDI guide pages for WinCo 875,
Dot Foods 875 and 850, Stater Bros 875, C&S Wholesale Grocers 875, UNFI 850, US Foods 850. Meijer's 875
and H-E-B's 875/850 guides were read for element notes; they include no sample.

## Results

| Sample | Before the fixes | After |
| --- | --- | --- |
| Harris Teeter 875 | Allowance sign wrong; order-level allowance dropped | Fixed in PR #9 |
| WinCo 875 | Quarantined (no price in G68-03) | Parsed; lines marked `PRICE_NOT_SENT`; three `N1*ST` escalate |
| Dot Foods 875 | OK | OK (4-decimal prices, pick-up `G66**H`) |
| Stater Bros 875 | Parsed, but net $11.45 instead of $13.85 | Bill-back allowance no longer reduces the net |
| C&S 875 | OK | OK (buyer item number, UPC case code in G68-04) |
| UNFI 850 | **Crash** (blank PO1-01) | Parsed |
| US Foods 850 | Quarantined (two POs in one file) | Both POs parsed |
| Dot Foods 850 | **Crash** (blank PO1-01) | Parsed |

## What the real layouts showed

| Pattern | Seen in | Handling now |
| --- | --- | --- |
| Allowance rates sent as negative numbers | Harris Teeter | Stored as the amount off the price |
| Allowance before the first line (order level, e.g. freight) | Harris Teeter, C&S guide | Every line of the PO escalates (`UNKNOWN_EDI_PATTERN`) |
| Bill-back vs off-invoice for the same code (`G72*80*02` and `G72*80*01`) | Stater Bros | Method of handling (G72-02 / SAC-12) read; only off-invoice (`02`) reduces the net |
| No price sent ("PRICING NOT SENT") | WinCo | Line not checked at order time; blocked-order stage escalates `PRICE_NOT_SENT`; billing check covers it |
| Several `N1*ST` in one PO | WinCo | No party is picked silently; the PO escalates as an unknown party |
| No bill-to sent | WinCo, US Foods | Uses the partner's sold-to when the partner config has exactly one |
| Blank or repeated PO1-01 | UNFI, Dot Foods, US Foods | Lines numbered by position; PO1-01 kept as `partner_line_id` |
| Several transaction sets per interchange | US Foods | `parse_interchange` returns every PO in the file |
| `^` element separator; newline or CRLF terminators; trailing spaces | US Foods, UNFI, Dot Foods | Separators read from ISA; segments trimmed |
| DUNS+4 (13 digits, qualifier 9) or partner codes (91, 92) | most | Partner config `duns_qualifier`; EDPAR must hold the value as sent |
| Pick-up in `G66` (875) or `TD5` (850), not `FOB` | Harris Teeter, Dot Foods, Stater Bros | Partner config `pickup_indicator` |
| Product ID in different pairs (G68-05/06 or 07/08; PO1 UK/UA/MG/PI) | Stater Bros, Dot Foods | Partner config positions |
| Price basis per line (`UM` vs `PE`) | US Foods | Read into `price_basis`; not yet used in the check |
| Order UOM depends on pack (EA for 1, DZ for 12, CA otherwise) | Meijer guide | Needs DZ in the partner `uom_map` and in SAP MARM |
| Any unexpected parse error | — | File quarantined (`PARSE_ERROR`), never a crash |

## Still open

- Per-line price basis (`PE` per each vs `UM` per unit of measure) is read but not used; a partner that mixes
  them on one PO would need it.
- Order-level allowances escalate; prorating them by line value is possible but should be a business decision.
- Deal reference numbers (Meijer G72-03) could link an allowance straight to a deal letter.
