"""Simulated SAP ECC exports (what the ABAP jobs would write) and AR deduction history.

Exports are written as daily snapshots to keep the dataset small; the live system expects blocked
orders every 15–30 minutes and billing-ready lines hourly at :45, with the same columns.
"""
from __future__ import annotations

import csv
import random
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from synthgen.master import Master
from synthgen.scenarios import PO

BLOCK_CODE = "Z1"      # delivery block set by the ABAP price check

BLOCKED_COLS = ["sales_order", "item", "customer_po", "po_date", "sold_to", "ship_to", "order_created_on",
                "pricing_date", "material", "customer_material", "gtin", "order_qty", "sales_uom",
                "net_price", "customer_expected_price", "price_unit", "price_uom", "net_value", "currency",
                "delivery_block", "shipping_condition", "requested_ship_date", "idoc_number",
                "manual_price_change"]
BILLING_COLS = ["sales_order", "item", "customer_po", "sold_to", "delivery", "goods_issue_date",
                "billing_doc", "billing_date", "billed_qty", "uom", "billed_net_price", "billed_net_value",
                "was_blocked", "block_released_at", "released_by"]


def _write(path: Path, cols: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def write_exports(pos: list[PO], master: Master, out: Path, rng: random.Random) -> dict:
    blocked_by_day: dict = defaultdict(list)
    billing_by_day: dict = defaultdict(list)
    deductions: list[dict] = []
    billing_labels: list[dict] = []
    idoc = 5000000
    stats = {"blocked_lines": 0, "billed_lines": 0}
    for po in pos:
        if po.sales_order is None:          # unknown DUNS: IDoc fails in SAP, no order
            continue
        idoc += 1
        cust = master.customers[po.customer_id]
        release_at = po.order_created_at + timedelta(hours=rng.randint(2, 48))
        for ln in po.lines:
            item = f"{ln.line_no * 10:06d}"
            mat = master.materials[ln.material]
            sap_net = ln.sap_net if ln.sap_net is not None else Decimal("0.00")
            if ln.blocked:
                stats["blocked_lines"] += 1
                blocked_by_day[po.order_created_at.date()].append({
                    "sales_order": po.sales_order, "item": item, "customer_po": po.po_number,
                    "po_date": po.po_date.isoformat(), "sold_to": po.customer_id, "ship_to": po.ship_to_id,
                    "order_created_on": po.order_created_at.isoformat(timespec="minutes"),
                    "pricing_date": po.po_date.isoformat(), "material": ln.material,
                    "customer_material": master.knmt.get((po.customer_id, ln.material), ""),
                    "gtin": mat.gtin, "order_qty": ln.qty, "sales_uom": "CS", "net_price": f"{sap_net:.2f}",
                    "customer_expected_price": f"{ln.idoc_price:.2f}", "price_unit": 1, "price_uom": "CS",
                    "net_value": f"{sap_net * ln.qty:.2f}", "currency": "USD", "delivery_block": BLOCK_CODE,
                    "shipping_condition": "02" if po.pickup else "01",
                    "requested_ship_date": po.requested_ship_date.isoformat(), "idoc_number": str(idoc),
                    "manual_price_change": "N"})
            if po.version > 1:              # revised PO changes the same sales order: billed once
                continue
            gi = po.requested_ship_date
            billing_by_day[gi].append({
                "sales_order": po.sales_order, "item": item, "customer_po": po.po_number,
                "sold_to": po.customer_id, "delivery": f"8{po.sales_order[1:]}", "goods_issue_date": gi.isoformat(),
                "billing_doc": "", "billing_date": "", "billed_qty": ln.qty, "uom": "CS",
                "billed_net_price": f"{sap_net:.2f}", "billed_net_value": f"{sap_net * ln.qty:.2f}",
                "was_blocked": "Y" if ln.blocked else "N",
                "block_released_at": release_at.isoformat(timespec="minutes") if ln.blocked else "",
                "released_by": "SALES01" if ln.blocked else ""})
            stats["billed_lines"] += 1
            risky = ln.customer_net is not None and ln.truth is not None and sap_net > ln.customer_net
            label = {"customer_id": po.customer_id, "customer_po": po.po_number, "sales_order": po.sales_order,
                     "item": item, "line_no": ln.line_no, "goods_issue_date": gi.isoformat(),
                     "risky": bool(risky and sap_net - ln.customer_net > Decimal("0.01")),
                     "variance_usd": f"{max(Decimal('0'), sap_net - ln.customer_net) * ln.qty:.2f}"
                     if ln.customer_net is not None else "0.00",
                     "was_blocked": ln.blocked, "categories": list(ln.categories), "deducted": False,
                     "deducted_amount": "0.00"}
            billing_labels.append(label)
            # AR deduction history: customers short-pay when our invoice price exceeds their price
            if risky:
                p = cust.deduction_rate * (0.6 if ln.blocked else 1.0)
                if rng.random() < p:
                    label["deducted"] = True
                    label["deducted_amount"] = f"{(sap_net - ln.customer_net) * ln.qty:.2f}"
                    deductions.append({
                        "customer_id": po.customer_id, "customer_po": po.po_number, "sales_order": po.sales_order,
                        "item": item, "invoice_date": (gi + timedelta(days=1)).isoformat(),
                        "deduction_date": (gi + timedelta(days=rng.randint(20, 45))).isoformat(),
                        "deducted_amount": f"{(sap_net - ln.customer_net) * ln.qty:.2f}",
                        "reason_code": "PRICE"})
    exp = out / "inbox" / "sap_exports"
    for d, rows in sorted(blocked_by_day.items()):
        _write(exp / f"blocked_orders_{d:%Y%m%d}_2330.csv", BLOCKED_COLS, rows)
    for d, rows in sorted(billing_by_day.items()):
        _write(exp / f"billing_ready_{d:%Y%m%d}_2345.csv", BILLING_COLS, rows)
    # the system sees deductions as an AR export (FI short-pays with a reason code); it only uses rows dated
    # before the billing run it is scoring, so later deductions never leak into a score
    last = max((d for d in billing_by_day), default=None)
    if last is not None:
        _write(exp / f"ar_deductions_{last:%Y%m%d}_2350.csv",
               ["customer_id", "customer_po", "sales_order", "item", "invoice_date", "deduction_date",
                "deducted_amount", "reason_code"], deductions)
    _write(out / "master" / "ar_deductions_history.csv",
           ["customer_id", "customer_po", "sales_order", "item", "invoice_date", "deduction_date",
            "deducted_amount", "reason_code"], deductions)
    stats["deductions"] = len(deductions)
    stats["billing_labels"] = billing_labels
    return stats


def write_master_data(master: Master, out: Path, as_of: datetime) -> None:
    exp = out / "inbox" / "sap_exports"
    stamp = f"{as_of:%Y%m%d}"
    edpar, kna1, knvp = [], [], []
    for cid in sorted(master.customers):
        c = master.customers[cid]
        edpar.append({"external_id": c.duns, "id_qualifier": "1", "partner_function": "BT",
                      "sap_number": cid, "customer_id": cid})
        kna1.append({"kunnr": cid, "name": c.name, "city": "", "state": "", "partner_id": c.partner_id})
        for s in c.ship_tos:
            edpar.append({"external_id": s.duns, "id_qualifier": "1", "partner_function": "ST",
                          "sap_number": s.ship_to_id, "customer_id": cid})
            kna1.append({"kunnr": s.ship_to_id, "name": s.name, "city": s.city, "state": s.state,
                         "partner_id": c.partner_id})
            knvp.append({"sold_to": cid, "partner_function": "WE", "ship_to": s.ship_to_id})
    _write(exp / f"master_{stamp}_edpar.csv", list(edpar[0]), edpar)
    _write(exp / f"master_{stamp}_kna1.csv", list(kna1[0]), kna1)
    _write(exp / f"master_{stamp}_knvp.csv", list(knvp[0]), knvp)
    knmt = [{"customer_id": c, "customer_item": item, "material": m} for (c, m), item in sorted(master.knmt.items())]
    _write(exp / f"master_{stamp}_knmt.csv", ["customer_id", "customer_item", "material"], knmt)
    mara = [{"material": m.material, "description": m.description, "base_uom": "EA", "gtin": m.gtin}
            for m in master.materials.values()]
    _write(exp / f"master_{stamp}_mara.csv", list(mara[0]), mara)
    marm = [{"material": m.material, "alt_uom": "CS", "numerator": m.pack, "denominator": 1}
            for m in master.materials.values()]
    _write(exp / f"master_{stamp}_marm.csv", list(marm[0]), marm)
    # contact persons (SAP KNVK-like); "approved for price emails" is maintained in this app, exported here
    knvk = [{"contact_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"contact:{c['email']}")), "customer_id": c["customer_id"],
             "name": c["name"], "email": c["email"], "role": c["contact_role"],
             "approved_for_price_email": "Y" if c["is_approved"] else "N"} for c in master.contacts]
    _write(exp / f"master_{stamp}_knvk.csv", list(knvk[0]), knvk)
