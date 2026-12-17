"""Comfort diller uchun alohida narxlar: komplekt, model qismlari (aralash), shkaflar va prixojkalar.

Narxlar faqat «Yangi buyurtma» da diller = Comfort tanlanganda o'zi qo'yiladi. Boshqa dillerlarda
katalog (eski) narxlari amal qiladi. Standart ro'yxat kodda, admin o'zgartirgani `comfort_prices/{key}`
da saqlanadi (`deleted: true` — ro'yxatdan olib tashlangan).
"""
from __future__ import annotations

import re

from ..store import Store
from ..utils import clean_text, is_valid_key, money, now_str, parse_number, product_key
from .errors import NotFound, ServiceError

COMFORT_CLIENT = "comfort"

KIND_KOMPLEKT = "komplekt"
PART_KINDS = ("shkaf", "krovat", "tryumo", "tumba")
KIND_LABELS = {"komplekt": "Komplekt", "shkaf": "Shkaf", "krovat": "Krovat", "tryumo": "Tryumo",
               "tumba": "Tumba", "prixojka": "Prixojka", "alohida": "Alohida shkaf"}
KINDS = tuple(KIND_LABELS)


def is_comfort(client_name: str) -> bool:
    return str(client_name or "").strip().lower() == COMFORT_CLIENT


def _models(spec: str) -> list[str]:
    """'06,07,09' -> ['BF 06', 'BF 07', 'BF 09']"""
    return [f"BF {x.strip()}" for x in spec.split(",") if x.strip()]


# --- Komplekt narxlari (butun mebel: omborda sanaladi) ---
_KOMPLEKT = [
    ("06,07,09", 342), ("12,14,15,18", 327), ("244,264,274,294", 322), ("246,266,276,296", 342),
    ("2761,2961", 402), ("341,351,381,391", 332), ("34,35,38,39", 272), ("44,45", 417),
    ("544,574,594", 352), ("5441,5741,5941", 417), ("707,708,709", 492), ("752,762,772,792", 277),
    ("713,753,763,773,793", 297), ("87", 302),
]
# --- Alohida (aralash) narxlar: shkaf, krovat, tryumo, tumba. Bu qismlar omborda sanalmaydi ---
_PARTS = [
    ("01,12,13,14,15", {"shkaf": 184, "krovat": 99, "tumba": 20, "tryumo": 70}),
    ("06,07,09", {"shkaf": 199, "tryumo": 80, "tumba": 18, "krovat": 99}),
    ("226,246,276,296", {"shkaf": 189, "krovat": 94, "tryumo": 75, "tumba": 20}),
    ("2461,2661,2761,2961", {"shkaf": 259, "krovat": 94, "tryumo": 75, "tumba": 20}),
    ("244,264,274,294", {"shkaf": 164}),
    ("31,32,33,34,35,37,38,39", {"shkaf": 164, "krovat": 89, "tumba": 15, "tryumo": 65}),
    ("311,321,331,341,351,371,381,391", {"shkaf": 219}),
    ("44,45", {"shkaf": 229, "krovat": 104, "tumba": 20, "tryumo": 85}),
    ("5441,5741,5941", {"shkaf": 254, "krovat": 104, "tryumo": 90, "tumba": 18}),
    ("707,708,709", {"shkaf": 224, "krovat": 114, "tumba": 25, "tryumo": 120}),
    ("713,753,763,773,793", {"shkaf": 154, "krovat": 109, "tryumo": 70, "tumba": 20}),
    ("712,752,762,772,792", {"shkaf": 134}),
    ("87", {"shkaf": 174, "krovat": 94, "tryumo": 65, "tumba": 18}),
]
_PART_NAMES = {"tryumo": {"5441": "Tryumo + pufik", "5741": "Tryumo + pufik", "5941": "Tryumo + pufik"}}
# --- Alohida sotiladigan shkaflar (butun mebel) ---
_SHKAFLAR = [
    ("D 100", 259), ("D 106", 259), ("D 109", 259), ("D 50", 189), ("D 59", 189), ("D 002", 184),
    ("D 003", 194), ("D 004", 224), ("D 006", 224), ("D 005", 199),
    ("BF 2641 oynasiz", 204), ("BF 491", 299), ("BF 641", 299), ("BF 64", 229),
]
# --- Prixojkalar (butun mebel) ---
_PRIXOJKA = [
    ("40", 65), ("50 ochiq", 75), ("60", 75), ("70", 85), ("80 ochiq", 85), ("80 eshikli", 95), ("90", 115),
    ("100", 125), ("110", 125), ("120", 135), ("130", 135), ("140", 150), ("150", 160), ("160", 170),
    ("New 150", 170), ("D 140 N", 165),
]


def _key(name: str, kind: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", product_key(name)).upper() + "_" + kind.upper()


def default_items() -> dict[str, dict]:
    out: dict[str, dict] = {}
    order = 0

    def add(name: str, kind: str, price, stock: str = "", label: str = ""):
        nonlocal order
        order += 1
        key = _key(name, kind)
        out[key] = {"key": key, "model": name, "kind": kind, "price": money(price), "stock": stock,
                    "name": label or (f"{name} · {KIND_LABELS[kind].lower()}" if kind != "alohida" else f"Shkaf {name}"),
                    "sort": order}

    for spec, price in _KOMPLEKT:
        for m in _models(spec):
            add(m, KIND_KOMPLEKT, price, stock=product_key(m))
    for spec, parts in _PARTS:
        for m in _models(spec):
            for kind in PART_KINDS:
                if kind in parts:
                    special = _PART_NAMES.get(kind, {}).get(m.split()[-1])
                    add(m, kind, parts[kind], label=f"{m} · {special.lower()}" if special else "")
    for name, price in _SHKAFLAR:
        add(name, "alohida", price, stock=product_key(name))
    for name, price in _PRIXOJKA:
        add(name, "prixojka", price, stock=product_key(f"Prixojka {name}"), label=f"Prixojka {name}")
    return out


DEFAULTS = default_items()


class ComfortPriceService:
    """Comfort narxlar ro'yxati (faqat admin ko'radi va o'zgartiradi)."""

    def __init__(self, store: Store):
        self.store = store

    async def items(self) -> list[dict]:
        saved = await self.store.get("comfort_prices") or {}
        merged = {k: dict(v) for k, v in DEFAULTS.items()}
        if isinstance(saved, dict):
            for k, v in saved.items():
                if not isinstance(v, dict):
                    continue
                if v.get("deleted"):
                    merged.pop(k, None)
                    continue
                base = merged.get(k, {"key": k, "sort": 10_000})
                base.update({f: v[f] for f in ("name", "model", "kind", "price", "stock", "sort") if f in v})
                base["key"] = k
                merged[k] = base
        rows = list(merged.values())
        rows.sort(key=lambda r: (KINDS.index(r.get("kind")) if r.get("kind") in KINDS else 99,
                                 r.get("sort", 0), r.get("name", "")))
        return rows

    async def lookup(self) -> dict[str, dict]:
        rows = await self.items()
        out = {r["key"]: r for r in rows}
        for r in rows:  # nom bo'yicha ham topiladi ("BF 07 · krovat")
            out.setdefault(_norm(r["name"]), r)
        return out

    async def set_price(self, actor_id, key: str, price) -> dict:
        rows = {r["key"]: r for r in await self.items()}
        if key not in rows:
            raise NotFound("Narx topilmadi.")
        p = parse_number(price)
        if p is None or p < 0 or p > 1_000_000:
            raise ServiceError("Narx noto'g'ri.")
        await self.store.update(f"comfort_prices/{key}", {"price": money(p), "updated_at": now_str(),
                                                           "updated_by": str(actor_id)})
        await self._audit(actor_id, "comfort_price", {"key": key, "old": rows[key].get("price"), "new": money(p)})
        return dict(rows[key], price=money(p))

    async def add(self, actor_id, *, name: str, kind: str, price, whole: bool = False) -> dict:
        name = clean_text(name, 60)
        if not name or not any(c.isalnum() for c in name):
            raise ServiceError("Nomini kiriting.")
        if kind not in KINDS:
            raise ServiceError("Turi noto'g'ri.")
        p = parse_number(price)
        if p is None or p <= 0 or p > 1_000_000:
            raise ServiceError("Narxini kiriting ($, 0 dan katta).")
        key = _key(name, kind)
        if not is_valid_key(key):
            raise ServiceError("Nomi noto'g'ri.")
        rows = {r["key"]: r for r in await self.items()}
        if key in rows:
            raise ServiceError("Bu nom ro'yxatda allaqachon bor.")
        label = name if kind in ("alohida", "prixojka") else f"{name} · {KIND_LABELS[kind].lower()}"
        if kind == "prixojka" and not name.lower().startswith("prixojka"):
            label = f"Prixojka {name}"
        stock = product_key(name) if (kind in ("komplekt", "alohida", "prixojka") or whole) else ""
        rec = {"name": label, "model": name, "kind": kind, "price": money(p), "stock": stock,
               "sort": 10_000, "deleted": None, "updated_at": now_str(), "updated_by": str(actor_id)}
        await self.store.update(f"comfort_prices/{key}", rec)
        await self._audit(actor_id, "comfort_price_add", {"key": key, "price": money(p)})
        return dict(rec, key=key)

    async def remove(self, actor_id, key: str) -> None:
        rows = {r["key"]: r for r in await self.items()}
        if key not in rows:
            raise NotFound("Narx topilmadi.")
        await self.store.update(f"comfort_prices/{key}", {"deleted": True, "updated_at": now_str(),
                                                           "updated_by": str(actor_id)})
        await self._audit(actor_id, "comfort_price_delete", {"key": key})

    async def _audit(self, actor_id, action: str, details: dict) -> None:
        await self.store.push("audit_log", {"action": action, "details": details, "by": str(actor_id),
                                            "at": now_str()})


def _norm(name: str) -> str:
    return re.sub(r"[^0-9a-z]", "", str(name or "").lower())


__all__ = ["ComfortPriceService", "is_comfort", "DEFAULTS", "KINDS", "KIND_LABELS"]
