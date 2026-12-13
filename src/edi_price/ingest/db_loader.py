"""Load master data (partner configs + SAP master export) into Postgres. Idempotent upserts."""
from __future__ import annotations

import psycopg

from edi_price.config.models import PartnerConfig
from edi_price.ingest.sap_exports import MasterData


def load_master(dsn: str, partners: dict[str, PartnerConfig], md: MasterData) -> dict[str, int]:
    counts: dict[str, int] = {}
    with psycopg.connect(dsn.replace("+psycopg", "")) as conn, conn.cursor() as cur:
        for p in partners.values():
            cur.execute("INSERT INTO master.partners VALUES (%s,%s,%s,%s,%s,%s,%s,true) "
                        "ON CONFLICT (partner_id) DO UPDATE SET name = EXCLUDED.name",
                        (p.partner_id, p.name, p.isa_sender.qualifier, p.isa_sender.id, p.gs_id, p.doc_type,
                         p.x12_version))
            for s in p.sold_to:
                cur.execute("INSERT INTO master.customers VALUES (%s,%s,%s,true) "
                            "ON CONFLICT (customer_id) DO UPDATE SET name = EXCLUDED.name",
                            (s.customer_id, p.partner_id, s.name))
        counts["customers"] = sum(len(p.sold_to) for p in partners.values())
        n = 0
        for sold_to, ship_tos in md.ship_tos.items():
            for st in sorted(ship_tos):
                cur.execute("INSERT INTO master.ship_tos (ship_to_id, customer_id, name) VALUES (%s,%s,%s) "
                            "ON CONFLICT (ship_to_id) DO NOTHING", (st, sold_to, md.names.get(st, st)))
                n += 1
        counts["ship_tos"] = n
        for (ext, fn), r in md.edpar.items():
            cur.execute("INSERT INTO master.edpar VALUES (%s,'1',%s,%s,%s) ON CONFLICT DO NOTHING",
                        (ext, fn, r["sap_number"], r["customer_id"]))
        counts["edpar"] = len(md.edpar)
        for m, r in md.materials.items():
            cur.execute("INSERT INTO master.materials VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (m, r["description"], r["base_uom"], r["gtin"] or None))
        for (m, uom), f in md.conversions.items():
            cur.execute("INSERT INTO master.uom_conversions VALUES (%s,%s,%s,1) ON CONFLICT DO NOTHING", (m, uom, f))
        for (c, item), m in md.knmt.items():
            cur.execute("INSERT INTO master.customer_materials VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (c, item, m))
        counts["materials"] = len(md.materials)
        n = 0
        for cid, contacts in md.contacts.items():
            for c in contacts:
                cur.execute("INSERT INTO master.customer_contacts (contact_id, customer_id, name, email, contact_role, "
                            "is_approved) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (contact_id) DO UPDATE SET "
                            "is_approved = EXCLUDED.is_approved, name = EXCLUDED.name",
                            (c.contact_id, cid, c.name, c.email, c.role, c.approved_for_price_email))
                n += 1
        counts["contacts"] = n
    return counts
