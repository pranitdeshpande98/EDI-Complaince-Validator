"""Reference documents for RAG (Markdown with front matter), all fictional.

Phase 0 renders them from templates. Phase 2 adds LLM-written variation, superseded and
conflicting versions, and the adversarial (injection) set.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from synthgen.master import Master
from synthgen.pricing import PriceBook

COND_NAMES = {"C310": "Temporary price reduction (C310)", "A260": "Advertising / display allowance (A260)"}


def _doc(path: Path, meta: dict, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    front = "\n".join(f"{k}: {'' if v is None else v}" for k, v in meta.items())
    path.write_text(f"---\n{front}\n---\n\n{body.strip()}\n", encoding="utf-8")


def write_documents(master: Master, book: PriceBook, out: Path) -> list[str]:
    root = out / "customers"                     # customers/<SAP customer no>/documents/...
    keys: list[str] = []
    common = out / "common" / "documents"

    _doc(common / "pricing_policy.md",
         {"doc_key": "DOC-POLICY", "doc_type": "POLICY", "customer_id": None, "effective_from": "2026-01-01"},
         """# Pricing policy (fictional manufacturer)

1. All customer prices are quoted **per case (CS)**, rounded to 2 decimals.
2. A price difference of **$0.01 per case or less** is treated as rounding and needs no action.
3. Customers that compute a case price from a rounded each price can differ by more than $0.01;
   such differences are rounding, not price disputes, and may be released as is.
4. Allowances are **off-invoice** unless the customer agreement says otherwise.
5. Prices are effective on the **valid-from date** in the price sheet, which may be earlier than the
   date the price was entered.""")
    keys.append("DOC-POLICY")

    for ev in book.events:
        if ev.kind == "TARIFF":
            rows = "\n".join(f"| {m} | {master.materials[m].description} | ${a:.2f} |"
                             for m, a in sorted(ev.amounts.items()))
            _doc(common / f"tariff_notice_{ev.valid_from.isoformat()}.md",
                 {"doc_key": ev.key, "doc_type": "TARIFF_NOTICE", "customer_id": None,
                  "effective_from": ev.valid_from.isoformat(), "published_on": ev.maintained_on.isoformat()},
                 f"""# Tariff surcharge notice

Effective **{ev.valid_from.isoformat()}**, condition **ZOKT (tariff)** applies per case to the items
below, for all customers. The surcharge reflects tariffs on imported ingredients and packaging.

| Material | Description | ZOKT per CS |
| --- | --- | --- |
{rows}""")
            keys.append(ev.key)

    for cid in sorted(master.customers):
        c = master.customers[cid]
        cfg = master.partners[c.partner_id]
        folder = root / cid / "documents"
        f340 = (f"- **F340 customer pick-up allowance:** ${c.f340:.2f} per case, applies **only to customer "
                f"pick-up orders**. Pick-up orders carry no freight (ZOKF).") if c.f340 else \
            "- No customer pick-up program: F340 does not apply."
        d240 = f"- **D240 freight allowance:** ${c.d240:.2f} per case on all orders." if c.d240 else ""
        _doc(folder / "agreements" / "agreement.md",
             {"doc_key": f"AGR-{cid}", "doc_type": "AGREEMENT", "customer_id": cid,
              "effective_from": book.cfg.history_start.isoformat()},
             f"""# Pricing agreement — {c.name}

- Prices are per **case (CS)**; purchase orders must state case prices with UOM CA or CS.
- Freight (**ZOKF**) is charged per case by ship-to location; see the freight table.
{f340}
{d240}
- Promotional allowances (C310, A260) apply only within the dates of a signed deal letter.
- All allowances are settled **off-invoice**.""")
        keys.append(f"AGR-{cid}")

        rows = [f"| All other ship-tos | ${c.default_freight:.2f} |"]
        rows += [f"| {s.ship_to_id} {s.name} | ${s.freight_override:.2f} |"
                 for s in c.ship_tos if s.freight_override is not None]
        change = next((e for e in book.events if e.kind == "FREIGHT" and cid in (e.customers or [])), None)
        _doc(folder / "agreements" / "freight_table.md",
             {"doc_key": f"DOC-FREIGHT-{cid}", "doc_type": "FREIGHT_TABLE", "customer_id": cid,
              "effective_from": book.cfg.history_start.isoformat(),
              "effective_to": (change.valid_from - timedelta(days=1)).isoformat() if change else None},
             "# Freight table (ZOKF per CS)\n\n| Ship-to | ZOKF |\n| --- | --- |\n" + "\n".join(rows))
        keys.append(f"DOC-FREIGHT-{cid}")

        codes = "\n".join(f"| {k} | {v} |" for k, v in sorted(cfg.allowances.code_map.items()))
        seg = cfg.allowances.segment
        _doc(folder / "partner_guide" / "implementation_guide.md",
             {"doc_key": f"GUIDE-{c.partner_id}-{cid}", "doc_type": "PARTNER_GUIDE", "customer_id": cid,
              "effective_from": book.cfg.history_start.isoformat()},
             f"""# {cfg.name} — EDI {cfg.doc_type} implementation guide (synthetic)

- Version {cfg.x12_version}. Line items in **{cfg.lines.segment}**; unit price is the **gross case price**
  when allowance lines are present, otherwise the net case price.
- Case UOM is sent as {", ".join(sorted(k for k, v in cfg.uom_map.items() if v == "CS"))}. Prices are always per case.
- Allowances are sent in **{seg}** after the line, as a rate per case. The receiver must subtract every
  allowance from the unit price to get the net price.
- Customer pick-up is indicated by FOB01 = CC.

| Partner allowance code | Meaning (receiver condition) |
| --- | --- |
{codes}""")
        keys.append(f"GUIDE-{c.partner_id}-{cid}")

    for ev in book.events:
        if ev.kind != "FREIGHT":
            continue
        for cid in ev.customers or []:                     # freight changes are announced per customer
            c = master.customers[cid]
            rows = []
            if cid in ev.amounts:
                rows.append(f"| All other ship-tos | ${c.default_freight:.2f} | ${c.default_freight + ev.amounts[cid]:.2f} |")
            for s in c.ship_tos:
                if s.freight_override is not None and s.ship_to_id in ev.amounts:
                    rows.append(f"| {s.ship_to_id} {s.name} | ${s.freight_override:.2f} | "
                                f"${s.freight_override + ev.amounts[s.ship_to_id]:.2f} |")
            _doc(root / cid / "documents" / "agreements" / f"freight_change_{ev.valid_from.isoformat()}.md",
                 {"doc_key": f"DOC-FREIGHT-CHANGE-{cid}", "doc_type": "FREIGHT_TABLE", "customer_id": cid,
                  "effective_from": ev.valid_from.isoformat(), "published_on": ev.maintained_on.isoformat()},
                 f"""# Freight rate change — {c.name}

Effective **{ev.valid_from.isoformat()}**, freight (ZOKF) per case changes as follows. This replaces the
earlier freight table from that date.

| Ship-to | Old ZOKF | New ZOKF |
| --- | --- | --- |
""" + "\n".join(rows))
            keys.append(f"DOC-FREIGHT-CHANGE-{cid}")

    for ev in book.events:
        if ev.kind in ("C310", "A260"):
            cid = ev.customers[0]
            c = master.customers[cid]
            rows = "\n".join(f"| {m} | {master.materials[m].description} | ${a:.2f} |"
                             for m, a in sorted(ev.amounts.items()))
            _doc(root / cid / "documents" / "deals" / f"deal_{ev.kind}_{ev.valid_from.isoformat()}_{ev.key[-1]}.md",
                 {"doc_key": ev.key, "doc_type": "DEAL_LETTER", "customer_id": cid,
                  "effective_from": ev.valid_from.isoformat(), "effective_to": ev.valid_to.isoformat()},
                 f"""# Deal letter — {c.name}

{COND_NAMES[ev.kind]} from **{ev.valid_from.isoformat()}** to **{ev.valid_to.isoformat()}** (inclusive),
off-invoice, per case:

| Material | Description | Amount per CS |
| --- | --- | --- |
{rows}

After the end date the allowance no longer applies.""")
            keys.append(ev.key)
        elif ev.kind == "COST":
            rows = "\n".join(f"| {m} | {master.materials[m].description} | +${a:.2f} |"
                             for m, a in sorted(ev.amounts.items()))
            for cid in sorted(master.customers):
                c = master.customers[cid]
                if not set(ev.amounts) & set(c.assortment):
                    continue
                _doc(root / cid / "documents" / "deals" / f"price_change_{ev.valid_from.isoformat()}.md",
                     {"doc_key": ev.key, "doc_type": "PRICE_CHANGE_LETTER", "customer_id": cid,
                      "effective_from": ev.valid_from.isoformat(), "sent_on": ev.maintained_on.isoformat()},
                     f"""# Price change notice — {c.name}

Effective **{ev.valid_from.isoformat()}**, the actual price (ZOKG) per case changes as follows.
This notice was sent on {ev.maintained_on.isoformat()}.

| Material | Description | Change per CS |
| --- | --- | --- |
{rows}""")
            keys.append(ev.key)
    return sorted(set(keys))
