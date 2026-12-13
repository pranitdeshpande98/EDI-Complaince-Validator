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

## Second batch: ten more customers (2026-12-13)

Fourteen published 850 samples from ten more customers were parsed the same way, each with a config written from
that customer's Stedi guide page: Albertsons/Safeway (warehouse, store DSD, random weight), Target, Fred Meyer
(store distribution, prepack), Costco, Walmart.com drop ship, ShopRite drop ship, Aldi (two files), Newegg,
D&H and Kohl's. Kroger's 850 PDF guides were read for notes only. As before, the real files stay outside the repo;
`tests/test_x12_parser.py` (section "second batch") rebuilds each shape with fictional values.

| Sample | Before the fixes | After |
| --- | --- | --- |
| Albertsons warehouse / random weight / store DSD | Parsed, but the item read was the case code (`UA`), not the buyer item (`IN`) | Product pair found by qualifier; `B280` SAC rate per case read from SAC-08 |
| Target | Config refused `UP` as the item type | Parsed; `N1*BY` with code 92 is the only party, so the config uses `BY` for bill-to and ship-to |
| Fred Meyer (SDQ) | Config refused `UP` | Parsed; store quantities in `SDQ` are not split (priced at the DC in `N1*ST`) |
| Fred Meyer (prepack) | — | Parsed; UOM `ST` (set) escalates as `UNKNOWN_UOM` until SAP has the set |
| Costco | **Whole file quarantined** (`BAD_NUMBER`: allowance with no per-unit rate) | PO kept; the line goes to a person (`ALLOWANCE_NOT_PER_UNIT`), the header SAC escalates as before |
| Walmart.com drop ship | Information-only `SAC*N` lines read as allowances | `SAC*N` skipped; CR/LF-only terminators and trailing spaces parse |
| Kohl's | Config refused `UP`; `SAC*N` at header escalated | Parsed; percent SAC at header escalates; no `N1` at all, so the party escalates |
| Aldi (2 files) | OK | OK: `!` terminator, two POs in one file, pallets (`PL`), no prices (`PRICE_NOT_SENT`) |
| Newegg | Config refused `UP`; item pairs in a different order per line | Parsed; UPC found on every line; ship-to has no DUNS, so the party escalates |
| ShopRite, D&H | `NOT_X12` | Same, on purpose: a fragment without ISA/GS (or only ST/SE) is quarantined for a person |

### New patterns and how they are handled

| Pattern | Seen in | Handling now |
| --- | --- | --- |
| Product pairs in varying order on PO1 (`VP/UP/MG`, then `VP/MG/UP`) | Newegg, Albertsons, Walmart | Parser looks for the configured qualifier among all pairs; falls back to the configured position |
| More item qualifiers: `UP` (UPC-12), `UA` (case code), `EN` (EAN-13) | most | Allowed in partner configs; UPC/EAN resolve through the GTIN index (zero-padded to 14) |
| `SAC-01` = `N` (information only) or `C` (charge) | Walmart, Kohl's | New config field `allowances.indicator` (e.g. `SAC.01`): `N` is skipped, `C` sends the line to a person (`CHARGE_SENT`) |
| Allowance as a total (SAC-05) or percent (SAC-07) with no per-unit rate | Costco, Kohl's | Line goes to a person (`ALLOWANCE_NOT_PER_UNIT`); the rest of the PO is still checked. Before, the whole file was quarantined |
| Segment terminator `!`, or CR/LF with no terminator character | Aldi, Walmart, Kohl's | Already read from the ISA; now covered by tests |
| Store distribution (`SDQ`) under each line | Fred Meyer, Kohl's | Not split per store; the order is priced at the ship-to in `N1` (or escalates when there is none) |
| Buyer-only party (`N1*BY`), delivery party (`N1*DA`), ship-to with no ID | Target, Aldi, Newegg | Per-partner qualifiers in the config; no ID means the party escalates, never guessed |
| Retail price in `CTP*RS` next to the cost price | Albertsons, Target, Kohl's | Ignored; only PO1-04 is the price the customer will pay |

### Still open (second batch)

- Store-level pricing from `SDQ`: if a customer's freight (ZOKF) differs by store, each store's quantity would need
  its own expected net. Today the DC price is used.
- Percent or total allowances could be turned into a rate per unit (total ÷ quantity, or percent × price); that is a
  business rule to agree with Sales before code does it.
- Charges on the line (`SAC*C`) could map to ZOKF/ZOKT one day; for now a person decides.
