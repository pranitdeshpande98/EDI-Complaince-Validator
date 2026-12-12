"""Price timeline: events → per-key segments → Excel sheet versions + truth/SAP lookups.

A key is (customer, ship_to or None, material). Ship-to-specific keys exist only for ship-tos with a
freight override; every other ship-to uses the customer's blank-ship-to row.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from synthgen.core import END_OF_TIME, GenConfig, money, rand_money
from synthgen.master import Customer, Master

CODES = ["ZOKG", "ZOKF", "ZOKT", "F340", "C310", "A260", "D240"]


@dataclass
class Event:
    key: str                      # doc key / event id
    kind: str                     # COST, TARIFF, FREIGHT, C310, A260
    valid_from: date
    maintained_on: date
    valid_to: date | None = None  # windows (C310, A260)
    customers: list[str] | None = None   # None = all customers
    materials: list[str] = field(default_factory=list)
    amounts: dict[str, Decimal] = field(default_factory=dict)   # material (or ship_to) -> amount/delta
    late: bool = False

    def applies(self, customer_id: str) -> bool:
        return self.customers is None or customer_id in self.customers


@dataclass
class Segment:
    customer_id: str
    ship_to_id: str | None
    material: str
    valid_from: date
    valid_to: date
    maintained_on: date
    conditions: dict[str, Decimal]
    reason: str
    event_key: str | None
    late: bool = False


def net_and_waterfall(conditions: dict[str, Decimal], pickup: bool) -> tuple[Decimal, dict[str, Decimal]]:
    applied = {
        "ZOKG": conditions["ZOKG"],
        "ZOKF": Decimal("0.00") if pickup else conditions["ZOKF"],
        "ZOKT": conditions["ZOKT"],
        "F340": conditions["F340"] if pickup else Decimal("0.00"),
        "C310": conditions["C310"],
        "A260": conditions["A260"],
        "D240": conditions["D240"],
    }
    net = (applied["ZOKG"] + applied["ZOKF"] + applied["ZOKT"]
           - applied["F340"] - applied["C310"] - applied["A260"] - applied["D240"])
    return money(net), applied


class PriceBook:
    def __init__(self, cfg: GenConfig, master: Master, rng: random.Random):
        self.cfg, self.master, self.rng = cfg, master, rng
        self.events: list[Event] = []
        self._segments: dict[tuple, list[Segment]] = {}
        self._build_events()

    # ------------------------------------------------------------------ events
    def _day(self, frac: float) -> date:
        return self.cfg.start + timedelta(days=int(self.cfg.days * frac))

    def _build_events(self) -> None:
        rng, m = self.rng, self.master
        mats = sorted(m.materials)
        cust_ids = sorted(m.customers)

        def cost(key, frac, late):
            vf = self._day(frac)
            chosen = rng.sample(mats, 3 if late else 8)
            amounts = {x: money(m.materials[x].base_price * Decimal(str(rng.uniform(0.02, 0.06))))
                       for x in chosen}
            mo = vf + timedelta(days=rng.randint(2, 4)) if late else vf - timedelta(days=rng.randint(7, 14))
            self.events.append(Event(key, "COST", vf, mo, materials=chosen, amounts=amounts, late=late))

        cost("PCL-COST-1", 0.25, False)
        n_late = max(1, round(5 * self.cfg.days / 182))        # ~10% of mismatches at full size
        for i in range(n_late):
            cost(f"PCL-LATE-{i + 1}", 0.05 + 0.9 * (i + 0.5) / n_late, True)

        vf = self._day(0.33)
        tariffed = rng.sample(mats, 15)
        self.events.append(Event(f"DOC-TARIFF-{vf.isoformat()}", "TARIFF", vf, vf - timedelta(days=7),
                                 materials=tariffed, amounts={x: rand_money(rng, 0.60, 1.80) for x in tariffed}))
        if self.cfg.days >= 60:                                 # tariff increase, entered late
            vf2 = self._day(0.71)
            up = rng.sample(tariffed, 3)
            prev = self.events[-1].amounts
            self.events.append(Event(f"DOC-TARIFF-{vf2.isoformat()}", "TARIFF", vf2, vf2 + timedelta(days=3),
                                     materials=up, amounts={x: prev[x] + rand_money(rng, 0.20, 0.50) for x in up},
                                     late=True))

        vf3 = self._day(0.55)
        fc = rng.sample(cust_ids, 3)
        amounts = {}
        for cid in fc:
            amounts[cid] = rand_money(rng, 0.10, 0.30)
            for st in m.customers[cid].ship_tos:
                if st.freight_override is not None:
                    amounts[st.ship_to_id] = rand_money(rng, 0.10, 0.30)
        self.events.append(Event("DOC-FREIGHT-CHANGE", "FREIGHT", vf3, vf3 - timedelta(days=10),
                                 customers=fc, amounts=amounts))

        win = max(2, min(14, self.cfg.days // 3))
        busy: dict[tuple, list[tuple[date, date]]] = {}     # no overlapping deals of one kind per item

        def free(cid: str, code: str, s: date, e: date) -> list[str]:
            return [x for x in m.customers[cid].assortment
                    if all(e < a - timedelta(days=1) or s > b + timedelta(days=1)
                           for a, b in busy.get((cid, code, x), []))]

        def take(cid: str, code: str, s: date, e: date, n: int) -> list[str]:
            pool = free(cid, code, s, e)
            chosen = rng.sample(pool, min(n, len(pool)))
            for x in chosen:
                busy.setdefault((cid, code, x), []).append((s, e))
            return chosen

        for cid in cust_ids:
            cust = m.customers[cid]
            for i in range(max(2, self.cfg.days // 30)):
                s = self.cfg.start + timedelta(days=rng.randint(-10, max(0, self.cfg.days - win)))
                chosen = take(cid, "C310", s, s + timedelta(days=win - 1), rng.randint(3, 6))
                if not chosen:
                    continue
                self.events.append(Event(f"DEAL-{cid}-C310-{s.isoformat()}-{i}", "C310", s,
                                         s - timedelta(days=10), s + timedelta(days=win - 1), [cid], chosen,
                                         {x: rand_money(rng, 0.50, 2.00) for x in chosen}))
            if m.partners[cust.partner_id].doc_type == "875":
                for i in range(max(1, self.cfg.days // 45)):
                    s = self.cfg.start + timedelta(days=rng.randint(0, max(0, self.cfg.days - 7)))
                    chosen = take(cid, "A260", s, s + timedelta(days=6), rng.randint(2, 4))
                    if not chosen:
                        continue
                    self.events.append(Event(f"DEAL-{cid}-A260-{s.isoformat()}-{i}", "A260", s,
                                             s - timedelta(days=10), s + timedelta(days=6), [cid], chosen,
                                             {x: rand_money(rng, 0.25, 0.75) for x in chosen}))

    # ------------------------------------------------------------- conditions
    def conditions_at(self, cust: Customer, ship_to_id: str | None, material: str, d: date) -> dict[str, Decimal]:
        mat = self.master.materials[material]
        zokg = money(mat.base_price * cust.price_factor)
        zokt = Decimal("0.00")
        c310 = Decimal("0.00")
        a260 = Decimal("0.00")
        st = self.master.ship_to(ship_to_id) if ship_to_id else None
        zokf = st.freight_override if st is not None else cust.default_freight
        for ev in self.events:
            if not ev.applies(cust.customer_id) or ev.valid_from > d:
                continue
            if ev.kind == "COST" and material in ev.amounts:
                zokg += ev.amounts[material]
            elif ev.kind == "TARIFF" and material in ev.amounts:
                zokt = ev.amounts[material]
            elif ev.kind == "FREIGHT":
                zokf += ev.amounts.get(ship_to_id if st is not None else cust.customer_id, Decimal("0"))
            elif ev.kind in ("C310", "A260") and material in ev.amounts and d <= ev.valid_to:
                if ev.kind == "C310":
                    c310 += ev.amounts[material]
                else:
                    a260 += ev.amounts[material]
        return {"ZOKG": money(zokg), "ZOKF": money(zokf), "ZOKT": money(zokt),
                "F340": cust.f340 or Decimal("0.00"), "C310": money(c310), "A260": money(a260),
                "D240": cust.d240 or Decimal("0.00")}

    # --------------------------------------------------------------- segments
    def row_key(self, customer_id: str, ship_to_id: str | None, material: str) -> tuple:
        """The Excel row key a PO resolves to: ship-to row if one exists, else the blank row."""
        if ship_to_id is not None and self.master.ship_to(ship_to_id).freight_override is not None:
            return (customer_id, ship_to_id, material)
        return (customer_id, None, material)

    def segments(self, key: tuple) -> list[Segment]:
        if key in self._segments:
            return self._segments[key]
        cid, sid, mat = key
        cust = self.master.customers[cid]
        start = self.cfg.history_start
        bounds: dict[date, tuple[date, str, str | None, bool]] = {
            start: (start - timedelta(days=10), "AGREEMENT", f"AGR-{cid}", False)}
        for ev in self.events:
            if not ev.applies(cid):
                continue
            relevant = (mat in ev.amounts) or (ev.kind == "FREIGHT" and (sid or cid) in ev.amounts)
            if not relevant:
                continue
            reason = {"COST": "COST", "TARIFF": "TARIFF", "FREIGHT": "FREIGHT"}.get(ev.kind, "PROMO")
            for b in [ev.valid_from] + ([ev.valid_to + timedelta(days=1)] if ev.valid_to else []):
                if b < start:
                    continue
                prev = bounds.get(b)
                if prev is None or ev.maintained_on > prev[0]:
                    bounds[b] = (ev.maintained_on, reason, ev.key, ev.late and b == ev.valid_from)
        out: list[Segment] = []
        days = sorted(bounds)
        for i, b in enumerate(days):
            vt = days[i + 1] - timedelta(days=1) if i + 1 < len(days) else END_OF_TIME
            cond = self.conditions_at(cust, sid, mat, b)
            mo, reason, evk, late = bounds[b]
            if out and out[-1].conditions == cond:
                out[-1].valid_to = vt
                continue
            out.append(Segment(cid, sid, mat, b, vt, mo, cond, reason, evk, late))
        self._segments[key] = out
        return out

    def truth(self, customer_id: str, ship_to_id: str | None, material: str, d: date) -> Segment | None:
        if material not in self.master.customers[customer_id].assortment:
            return None
        for s in self.segments(self.row_key(customer_id, ship_to_id, material)):
            if s.valid_from <= d <= s.valid_to:
                return s
        return None

    def known(self, customer_id: str, ship_to_id: str | None, material: str, d: date, known_at: date) -> Segment | None:
        """What SAP had: the latest segment maintained by `known_at` that starts on or before `d`."""
        if material not in self.master.customers[customer_id].assortment:
            return None
        cands = [s for s in self.segments(self.row_key(customer_id, ship_to_id, material))
                 if s.valid_from <= d and s.maintained_on <= known_at]
        return max(cands, key=lambda s: s.valid_from) if cands else None

    def previous(self, seg: Segment) -> Segment | None:
        segs = self.segments((seg.customer_id, seg.ship_to_id, seg.material))
        i = segs.index(seg)
        return segs[i - 1] if i > 0 else None

    def all_keys(self) -> list[tuple]:
        keys = []
        for cid in sorted(self.master.customers):
            cust = self.master.customers[cid]
            for mat in cust.assortment:
                keys.append((cid, None, mat))
                for st in cust.ship_tos:
                    if st.freight_override is not None:
                        keys.append((cid, st.ship_to_id, mat))
        return keys

    def sheet_versions(self) -> list[date]:
        out, d = [], self.cfg.start - timedelta(days=14)
        while d <= self.cfg.end:
            out.append(d)
            d += timedelta(days=14)
        return out

    def sheet_rows(self, version_date: date) -> list[Segment]:
        """Rows visible in the workbook on `version_date` (valid_to as known then)."""
        rows: list[Segment] = []
        horizon = version_date - timedelta(days=31)
        for key in self.all_keys():
            known = [s for s in self.segments(key) if s.maintained_on <= version_date]
            for i, s in enumerate(known):
                vt = known[i + 1].valid_from - timedelta(days=1) if i + 1 < len(known) else END_OF_TIME
                if vt < horizon:
                    continue
                rows.append(Segment(s.customer_id, s.ship_to_id, s.material, s.valid_from, vt,
                                    s.maintained_on, s.conditions, s.reason, s.event_key, s.late))
        return rows
