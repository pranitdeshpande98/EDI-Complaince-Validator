"""Master data: customers (from partner configs), ship-tos, DUNS/EDPAR, materials, KNMT, contacts."""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from decimal import Decimal

from synthgen.core import gtin_check_digit, rand_money

CITIES = [("Dallas", "TX"), ("Houston", "TX"), ("San Antonio", "TX"), ("Austin", "TX"), ("Fort Worth", "TX"),
          ("El Paso", "TX"), ("Waco", "TX"), ("Tyler", "TX"), ("Lubbock", "TX"), ("Corpus Christi", "TX"),
          ("Shreveport", "LA"), ("Baton Rouge", "LA"), ("Lafayette", "LA"), ("Oklahoma City", "OK"),
          ("Tulsa", "OK"), ("Little Rock", "AR"), ("Laredo", "TX"), ("Amarillo", "TX"), ("Midland", "TX"),
          ("Beaumont", "TX")]

PRODUCTS = ["Corn Tortillas", "Flour Tortillas", "Chicken Breast Fillets", "Chicken Thighs", "Chicken Wings",
            "Ground Turkey", "Breaded Chicken Tenders", "Rotisserie Seasoning", "Salsa Roja", "Salsa Verde",
            "Refried Beans", "Black Beans", "Pinto Beans", "Queso Fresco", "Cotija Cheese", "Crema Mexicana",
            "Chorizo", "Pork Carnitas", "Beef Barbacoa", "Tamales Pork", "Tamales Chicken", "Tortilla Chips",
            "Tostadas", "Taco Shells", "Enchilada Sauce", "Mole Paste", "Chipotle Peppers", "Jalapeno Slices",
            "Pickled Onions", "Cilantro Lime Rice", "Spanish Rice", "Frozen Burritos", "Breakfast Tacos",
            "Chicken Nuggets", "Chicken Sausage", "Egg Patties", "Liquid Eggs", "Hard Boiled Eggs",
            "Chicken Broth", "Bone Broth", "Pozole", "Menudo", "Sopes", "Gorditas", "Empanadas Beef",
            "Empanadas Chicken", "Churros", "Horchata Mix", "Agua Fresca Mix", "Tres Leches Cake"]


@dataclass
class ShipTo:
    ship_to_id: str
    customer_id: str
    name: str
    city: str
    state: str
    duns: str
    pickup_capable: bool
    freight_override: Decimal | None = None   # ZOKF override → ship-to-specific price rows


@dataclass
class Customer:
    customer_id: str
    partner_id: str
    name: str
    duns: str
    slug: str
    default_freight: Decimal
    pickup_program: bool
    d240: Decimal | None
    f340: Decimal | None
    price_factor: Decimal
    lag_days: int
    deduction_rate: float
    assortment: list[str] = field(default_factory=list)
    ship_tos: list[ShipTo] = field(default_factory=list)


@dataclass
class Material:
    material: str
    description: str
    pack: int            # EA per CS
    gtin: str
    base_price: Decimal  # ZOKG list price per CS


@dataclass
class Master:
    customers: dict[str, Customer]
    materials: dict[str, Material]
    knmt: dict[tuple[str, str], str]      # (customer, material) -> buyer item
    contacts: list[dict]
    partners: dict                        # partner_id -> PartnerConfig

    def ship_to(self, ship_to_id: str) -> ShipTo:
        idx = self.__dict__.get("_st_index")
        if idx is None:
            idx = {s.ship_to_id: s for c in self.customers.values() for s in c.ship_tos}
            self.__dict__["_st_index"] = idx
        return idx[ship_to_id]


def _duns(rng: random.Random, used: set[str]) -> str:
    while True:
        d = "0" + "".join(str(rng.randint(0, 9)) for _ in range(8))
        if d not in used:
            used.add(d)
            return d


def build_master(rng: random.Random, partners: dict) -> Master:
    used_duns: set[str] = set()
    materials: dict[str, Material] = {}
    for i, desc in enumerate(PRODUCTS):
        mat = str(10400 + i * 7)
        body = "1" + "0799999" + f"{i + 1:05d}"          # fictional GS1 company prefix 0799999
        materials[mat] = Material(mat, desc, rng.choice([6, 12, 12, 24]), body + gtin_check_digit(body),
                                  rand_money(rng, 14.0, 48.0))
    mat_ids = sorted(materials)

    customers: dict[str, Customer] = {}
    knmt: dict[tuple[str, str], str] = {}
    contacts: list[dict] = []
    pickup_partners = {"hillcountry", "metrofs"}
    for pid in sorted(partners):
        cfg = partners[pid]
        for st in cfg.sold_to:
            cid = st.customer_id
            pickup = pid in pickup_partners or rng.random() < 0.25
            cust = Customer(
                customer_id=cid, partner_id=pid, name=st.name, duns=_duns(rng, used_duns),
                slug=f"{cid}_{pid}", default_freight=rand_money(rng, 0.90, 2.20),
                pickup_program=pickup,
                d240=rand_money(rng, 0.15, 0.40) if rng.random() < 0.35 else None,
                f340=rand_money(rng, 0.40, 0.90) if pickup else None,
                price_factor=Decimal(str(round(rng.uniform(0.95, 1.06), 3))),
                lag_days=rng.randint(0, 14), deduction_rate=round(rng.uniform(0.2, 0.8), 2),
            )
            cust.assortment = sorted(rng.sample(mat_ids, rng.randint(25, 40)))
            n_ship = rng.randint(3, 8)
            cities = rng.sample(CITIES, n_ship)
            for j, (city, state) in enumerate(cities, start=1):
                sid = "2" + cid[1:] + f"{j:02d}"
                override = None
                if rng.random() < 0.3:
                    override = max(Decimal("0.40"), cust.default_freight + rand_money(rng, -0.40, 0.60))
                cust.ship_tos.append(ShipTo(sid, cid, f"{cfg.name} DC {city}", city, state,
                                            _duns(rng, used_duns), pickup and rng.random() < 0.5, override))
            if cfg.lines.product_id_type == "IN":
                for m in cust.assortment:
                    knmt[(cid, m)] = f"MF{rng.randint(10000, 99999)}"
            contacts.append({"customer_id": cid, "name": f"Buyer {cid[-3:]}",
                             "email": f"buyer.{cid}@{pid}.example", "contact_role": "BUYER",
                             "is_approved": True})
            # a second contact that is NOT approved for price emails (recipient guard tests); no rng used
            contacts.append({"customer_id": cid, "name": f"Category Manager {cid[-3:]}",
                             "email": f"category.{cid}@{pid}.example", "contact_role": "CATEGORY_MANAGER",
                             "is_approved": False})
            customers[cid] = cust
    return Master(customers, materials, knmt, contacts, partners)
