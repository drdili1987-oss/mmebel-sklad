"""Buyurtmalar: yaratish, o'zgartirish, bekor qilish, status va yetkazib berish.

Status o'zgarishlari tranzaksiya orqali — bir buyurtmani ikki kishi bir vaqtda
"yetkazildi" yoki "bekor qilindi" qila olmaydi.
"""
from __future__ import annotations

import uuid

from ..constants import (
    ACTIVE_STATUSES,
    ALLOWED_TRANSITIONS,
    DELIVERED_STATUSES,
    SELF_PICKUP_DRIVER,
    ST_CANCELLED,
    ST_DELIVERED,
    ST_PICKED_UP,
    ST_PREPARING,
    ST_READY,
)
from ..store import Store
from ..utils import (
    clean_text,
    is_valid_key,
    iter_records,
    money,
    month_key,
    normalize_due_date,
    now_str,
    parse_date,
    parse_number,
    product_key,
    product_label,
)
from .comfort import _norm, is_comfort
from .errors import Conflict, NotFound, ServiceError, run_tx
from .finance import order_amount, order_client, order_gross, order_net, to_usd

MAX_AMOUNT = 10_000
MAX_ITEMS = 30
MAX_ITEM_QTY = 100


def items_label(items: list[dict]) -> str:
    """Ko'p mebelli zakaz nomi: 'BF 07 · krovat + BF 246 · tryumo ×2 + Shkaf D 100'."""
    parts = []
    for it in items:
        t = str(it.get("name") or "")
        if it.get("variant"):
            t += f" ({it['variant']})"
        if to_qty(it.get("qty")) > 1:
            t += f" ×{to_qty(it.get('qty'))}"
        parts.append(t)
    return " + ".join(parts)[:300]


def to_qty(v) -> int:
    n = parse_number(v)
    return int(n) if n and n > 0 else 1


def order_items(o: dict) -> list[dict]:
    items = o.get("items")
    if isinstance(items, dict):   # Firebase ro'yxatni ba'zan {"0": ..} ko'rinishida qaytaradi
        items = [items[k] for k in sorted(items, key=lambda x: int(x) if str(x).isdigit() else 0)]
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def public_items(o: dict) -> list[dict]:
    """Narxsiz ko'rinish (omborchi, xodim, yig'uvchi)."""
    return [{k: it[k] for k in ("name", "variant", "qty", "kind") if it.get(k) not in (None, "")}
            for it in order_items(o)]


class OrderService:
    def __init__(self, store: Store, inventory, finance):
        self.store = store
        self.inventory = inventory
        self.finance = finance

    # ---------- o'qish ----------
    async def all(self) -> dict[str, dict]:
        return {k: v for k, v in iter_records(await self.store.get("orders") or {})}

    async def get(self, order_id: str) -> dict:
        if not order_id or not is_valid_key(order_id):
            raise NotFound("Buyurtma topilmadi.")
        o = await self.store.get(f"orders/{order_id}")
        if not isinstance(o, dict):
            raise NotFound("Buyurtma topilmadi.")
        return o

    async def find(self, raw_id: str) -> tuple[str, dict]:
        """ID ni katta-kichik harfga qaramay topadi."""
        raw = clean_text(raw_id, 64)
        if "(" in raw and raw.endswith(")"):
            raw = raw.rsplit("(", 1)[1][:-1].strip()
        for candidate in (raw, raw.upper()):
            if is_valid_key(candidate):
                o = await self.store.get(f"orders/{candidate}")
                if isinstance(o, dict):
                    return candidate, o
        for k, v in (await self.all()).items():
            if k.lower() == raw.lower():
                return k, v
        raise NotFound("Bunday ID li buyurtma topilmadi.")

    async def active(self) -> list[tuple[str, dict]]:
        rows = [(k, v) for k, v in (await self.all()).items() if v.get("status") in ACTIVE_STATUSES]
        rows.sort(key=lambda kv: (parse_date(kv[1].get("due_date")) or parse_date("01.01.2100"),
                                  kv[1].get("created_at", "")))
        return rows

    async def for_diller(self, tg_id: int, client_name: str | None) -> list[tuple[str, dict]]:
        target = (client_name or "").strip().lower()
        out = []
        for k, v in (await self.all()).items():
            own = str(v.get("client_tg_id", "")) == str(tg_id)
            by_name = bool(target) and order_client(v).lower() == target
            if own or by_name:
                out.append((k, dict(v, _own=own)))
        out.sort(key=lambda kv: kv[1].get("created_at", ""), reverse=True)
        return out

    # ---------- yaratish ----------
    async def _new_id(self, pid: str) -> str:
        # ID qisqa va faqat harf-raqam: Firebase kaliti va Telegram tugmalari (64 bayt) uchun
        base = "".join(c for c in pid if c.isascii() and c.isalnum())[:14] or "X"
        for _ in range(5):
            oid = f"{base}-{uuid.uuid4().hex[:5].upper()}"
            if not await self.store.get(f"orders/{oid}/status"):
                return oid
        raise ServiceError("ID yaratib bo'lmadi, qayta urinib ko'ring.")

    async def create(self, actor_id, *, client_name: str, product: str, amount, due_date: str,
                     comment: str = "", source: str = "admin", client_tg_id=None,
                     custom_price=None, allow_past: bool = False, variant=None, changed: bool = False,
                     serial=None, collect=None, known_only: bool = False, items=None) -> dict:
        client_name = clean_text(client_name, 80)
        if not client_name or not is_valid_key(client_name):
            raise ServiceError("Mijoz nomi bo'sh yoki unda . $ # [ ] / belgilari bor.")
        if items is not None:
            return await self._create_multi(actor_id, client_name=client_name, items=items, due_date=due_date,
                                            comment=comment, source=source, allow_past=allow_past,
                                            changed=changed, serial=serial, collect=collect,
                                            client_tg_id=client_tg_id)
        serial_txt = await self._check_serial(serial, client_name)
        collect_v, collect_uzs = await self._collect_fields(collect)
        name = clean_text(product, 60)
        pid = product_key(name)
        if not pid or not any(c.isalnum() for c in pid) or any(ord(c) < 32 for c in name):
            raise ServiceError("Mebel nomini kiriting.")
        qty = parse_number(amount)
        if qty is None or qty != int(qty) or not (0 < qty <= MAX_AMOUNT):
            raise ServiceError(f"Soni 1 dan {MAX_AMOUNT} gacha butun son bo'lishi kerak.")
        qty = int(qty)
        due = normalize_due_date(due_date, allow_past=allow_past)
        if not due:
            raise ServiceError("Sana noto'g'ri. Format: KK.OO.YYYY (bugundan oldin bo'lmasin).")

        product_rec = await self.inventory.get(pid)
        known = product_rec is not None or pid in {product_key(m) for m in await self.finance.catalog.models()}
        if not known:
            # Shablonda yo'q / o'zgartirilgan mebel: nomi qanday yozilgan bo'lsa shunday saqlanadi,
            # narxi bazada yo'q — shuning uchun qo'lda kiritilishi shart (aks holda qarz 0 bo'lib qoladi)
            if source == "diller" or known_only:
                raise ServiceError("Bu mebel katalogda yo'q. Ro'yxatdan tanlang.")
            if custom_price in (None, ""):
                raise ServiceError("Bu mebel shablonda yo'q — 1 dona narxini kiriting.")
            pid = name
            unit = parse_number(custom_price)
            if unit is None or unit < 0 or unit > 1_000_000:
                raise ServiceError("Narx noto'g'ri.")
            unit = money(unit)
        elif custom_price not in (None, ""):
            # Admin narxni o'zi kiritgan bo'lsa (masalan, o'zgarishli mebel) — katalog narxi bilan almashtirilmaydi
            unit = self._parse_price(custom_price)
        else:
            unit = self.inventory.unit_price(product_rec)

        variant_txt = await self.finance.catalog.normalize_variant(variant)
        if variant_txt and source == "diller":
            raise ServiceError("Variantni faqat admin tanlaydi.")
        oid = await self._new_id(pid)
        deducted = await self.inventory.reserve(pid, qty)
        ts = now_str()
        record = {
            "order_id": oid,
            "client_name": client_name,
            "product_id": pid,
            "amount": qty,
            "due_date": due,
            "comment": clean_text(comment, 500),
            "status": ST_PREPARING,
            "source": source,
            "created_at": ts,
            "created_by": str(actor_id),
            "month": month_key(),
            "price": unit,
            "total_price": money(unit * qty),
            "deducted_qty": deducted,
        }
        if variant_txt:
            record["variant"] = variant_txt
        if serial_txt:
            record["serial"] = serial_txt
        if collect_v is not None:
            record["collect"] = collect_v
            record["collect_uzs"] = collect_uzs
        if changed is True and source != "diller":
            record["changed"] = True  # admin belgilagan: omborchi/xodimda «O'zgarishli» bo'limiga tushadi
        if client_tg_id is not None:
            record["client_tg_id"] = str(client_tg_id)
        try:
            await self.store.set(f"orders/{oid}", record)
        except Exception:
            await self.inventory.release(pid, deducted)  # omborni qaytarib qo'yamiz
            raise
        await self._remember_serial(client_name, serial_txt)
        await self._audit(actor_id, oid, "create", {"amount": qty, "client": client_name})
        return dict(record, product_name=(product_rec or {}).get("nomi", pid),
                    product_model=(product_rec or {}).get("modeli", ""))

    # ---------- ko'p mebelli zakaz (Comfort: komplekt + aralash narx) ----------
    async def _parse_items(self, client_name: str, raw) -> list[dict]:
        """Bloklarni tekshiradi. Comfort ro'yxatidagi mebel narxi bo'sh bo'lsa — ro'yxat narxi (auto)."""
        if not is_comfort(client_name):
            raise ServiceError("Bir nechta mebelli zakaz (bloklar) faqat Comfort uchun.")
        if not isinstance(raw, list):
            raise ServiceError("Mebellar ro'yxati noto'g'ri.")
        raw = [r for r in raw if isinstance(r, dict) and str(r.get("name") or r.get("key") or "").strip()]
        if not raw:
            raise ServiceError("Kamida bitta mebel kiriting.")
        if len(raw) > MAX_ITEMS:
            raise ServiceError(f"Bitta zakazda {MAX_ITEMS} tadan ko'p mebel bo'lmasin.")
        prices = await self.finance.comfort.lookup()
        out = []
        for n, r in enumerate(raw, 1):
            ref = prices.get(str(r.get("key") or "")) or prices.get(_norm(r.get("name")))
            name = ref["name"] if ref else clean_text(r.get("name"), 60)
            if not name or any(ord(c) < 32 for c in name):
                raise ServiceError(f"{n}-mebel: nomini kiriting.")
            qty = parse_number(r.get("qty", 1))
            if qty is None or qty != int(qty) or not (0 < qty <= MAX_ITEM_QTY):
                raise ServiceError(f"{name}: soni 1 dan {MAX_ITEM_QTY} gacha butun son bo'lsin.")
            if r.get("price") in (None, ""):
                if not ref:
                    raise ServiceError(f"{name}: Comfort narxlar ro'yxatida yo'q — narxini kiriting.")
                unit = money(ref["price"])
            else:
                unit = self._parse_price(r.get("price"))
            variant = await self.finance.catalog.normalize_variant(r.get("variant"))
            item = {"name": name, "qty": int(qty), "price": unit, "sum": money(unit * int(qty)),
                    "auto": bool(ref) and unit == money(ref["price"])}
            if ref:
                item["key"] = ref["key"]
                item["kind"] = ref.get("kind", "")
                if ref.get("stock"):
                    item["stock"] = ref["stock"]   # butun mebel — omborda sanaladi (qismlar sanalmaydi)
            if variant:
                item["variant"] = variant
            out.append(item)
        return out

    async def _reserve_items(self, items: list[dict]) -> None:
        for it in items:
            it["deducted"] = await self.inventory.reserve(it["stock"], it["qty"]) if it.get("stock") else 0

    async def _release_items(self, items: list[dict]) -> int:
        back = 0
        for it in items:
            n = to_qty(it.get("deducted")) if parse_number(it.get("deducted")) else 0
            if it.get("stock") and n:
                await self.inventory.release(it["stock"], n)
                back += n
        return back

    @staticmethod
    def _items_fields(items: list[dict]) -> dict:
        total = money(sum(it["sum"] for it in items))
        return {"items": items, "product_id": items_label(items), "amount": 1, "price": total,
                "total_price": total, "deducted_qty": 0}

    async def _create_multi(self, actor_id, *, client_name: str, items, due_date: str, comment: str, source: str,
                            allow_past: bool, changed: bool, serial, collect, client_tg_id) -> dict:
        if source == "diller":
            raise ServiceError("Bunday zakazni faqat admin ochadi.")
        parsed = await self._parse_items(client_name, items)
        serial_txt = await self._check_serial(serial, client_name)
        collect_v, collect_uzs = await self._collect_fields(collect)
        due = normalize_due_date(due_date, allow_past=allow_past)
        if not due:
            raise ServiceError("Sana noto'g'ri. Format: KK.OO.YYYY (bugundan oldin bo'lmasin).")
        oid = await self._new_id(parsed[0].get("key", "").split("_")[0] or product_key(parsed[0]["name"]))
        await self._reserve_items(parsed)
        record = {
            "order_id": oid, "client_name": client_name, "due_date": due, "comment": clean_text(comment, 500),
            "status": ST_PREPARING, "source": source, "created_at": now_str(), "created_by": str(actor_id),
            "month": month_key(), "multi": True, **self._items_fields(parsed),
        }
        if serial_txt:
            record["serial"] = serial_txt
        if collect_v is not None:
            record["collect"] = collect_v
            record["collect_uzs"] = collect_uzs
        if changed is True:
            record["changed"] = True
        if client_tg_id is not None:
            record["client_tg_id"] = str(client_tg_id)
        try:
            await self.store.set(f"orders/{oid}", record)
        except Exception:
            await self._release_items(parsed)
            raise
        await self._remember_serial(client_name, serial_txt)
        await self._audit(actor_id, oid, "create", {"items": len(parsed), "client": client_name,
                                                    "total": record["total_price"]})
        return dict(record, product_name=record["product_id"], product_model="")

    async def _edit_items(self, order: dict, raw) -> tuple[dict, dict]:
        parsed = await self._parse_items(order_client(order), raw)
        old = order_items(order)
        await self._release_items(old)          # avval eski ayirilganlar omborga qaytadi
        await self._reserve_items(parsed)
        fields = self._items_fields(parsed)
        return fields, {"items": fields["product_id"], "price": f"{fields['total_price']:g}$"}

    @staticmethod
    def _parse_price(price) -> float:
        unit = parse_number(price)
        if unit is None or unit < 0 or unit > 1_000_000:
            raise ServiceError("Narx noto'g'ri.")
        return money(unit)

    async def _collect_fields(self, collect) -> tuple[float | None, int | None]:
        """Mijozdan olinadigan qoldiq «ming so'm» da kiritiladi (48 534 = 48 534 000 so'm).
        Qaytaradi: (joriy kursdagi $ ekvivalenti, so'm). Bo'sh bo'lsa — belgilanmagan."""
        if collect in (None, ""):
            return None, None
        v = parse_number(collect)
        if v is None or v < 0 or v > 10_000_000:
            raise ServiceError("Mijozdan olinadigan qoldiq summasi noto'g'ri.")
        rate = await self.finance.current_rate()
        return to_usd(v, rate), int(round(v * 1000))

    # ---------- tartib raqam: keyingisini taklif qilish ----------
    @staticmethod
    def _serial_num(txt) -> int | None:
        t = str(txt or "").strip()
        return int(t) if t.isdigit() and len(t) <= 9 else None

    @staticmethod
    def _serial_key(client_name: str) -> str:
        return clean_text(client_name, 80).strip().lower()

    async def _remember_serial(self, client_name: str, serial_txt: str) -> None:
        """Diller bo'yicha eng katta raqamni saqlaydi (zakaz arxivga o'tsa ham raqamlash orqaga ketmasin)."""
        n = self._serial_num(serial_txt)
        key = self._serial_key(client_name)
        if n is None or not key or not is_valid_key(key):
            return

        def tx(cur):
            cur_n = cur.get("n", 0) if isinstance(cur, dict) else 0
            if n <= cur_n:
                return cur
            return {"n": n, "width": len(str(serial_txt).strip()), "at": now_str()}

        await run_tx(self.store, f"serial_last/{key}", tx)

    async def next_serial(self, client_name: str) -> str:
        """Keyingi tartib raqam = shu dillerdagi eng katta raqam + 1. O'chirib qayta yozilgan eski raqam
        (masalan, 50) hisobni kamaytirmaydi. Bekor qilingan zakaz raqami qayta ishlatiladi."""
        key = self._serial_key(client_name)
        if not key or not is_valid_key(key):
            return ""
        best, width = 0, 0
        saved = await self.store.get(f"serial_last/{key}")
        if isinstance(saved, dict) and isinstance(saved.get("n"), int):
            best, width = saved["n"], int(saved.get("width") or 0)
        for o in (await self.all()).values():
            if o.get("status") == ST_CANCELLED or order_client(o).lower() != key:
                continue
            n = self._serial_num(o.get("serial"))
            if n is not None and n > best:
                best, width = n, len(str(o.get("serial")).strip())
        if not best:
            return "1"
        return str(best + 1).zfill(width)   # «007» → «008»

    async def _check_serial(self, serial, client_name: str, exclude_id: str | None = None) -> str:
        """Tartib raqam qo'lda kiritiladi; bitta diller ichida takrorlanmaydi."""
        if serial in (None, ""):
            return ""
        txt = clean_text(str(serial), 20)
        if not txt or any(c in txt for c in ".$#[]/"):
            raise ServiceError("Tartib raqam noto'g'ri (masalan: 001).")
        target = client_name.strip().lower()
        for oid, o in (await self.all()).items():
            if oid == exclude_id or o.get("status") == ST_CANCELLED:
                continue
            if str(o.get("serial", "")).strip().lower() == txt.lower() and order_client(o).lower() == target:
                raise Conflict(f"«{txt}» tartib raqami {order_client(o)} uchun allaqachon bor ({product_label(o)}, "
                               f"ID {oid}). Boshqa raqam kiriting.")
        return txt

    # ---------- status ----------
    async def _transition(self, order_id: str, allowed_from: set[str] | frozenset, to: str) -> str:
        prev = {}

        def tx(cur):
            if cur not in allowed_from or to not in ALLOWED_TRANSITIONS.get(cur, ()):
                raise Conflict(f"Buyurtma holati '{cur or '—'}' — bu amalni bajarib bo'lmaydi.")
            prev["status"] = cur
            return to

        await run_tx(self.store, f"orders/{order_id}/status", tx)
        return prev["status"]

    async def cancel(self, actor_id, order_id: str, *, only_preparing: bool = False,
                     owner_tg_id: int | None = None) -> dict:
        order = await self.get(order_id)
        if owner_tg_id is not None:
            if str(order.get("client_tg_id", "")) != str(owner_tg_id) or order.get("source", "diller") != "diller":
                raise ServiceError("Faqat o'zingiz bergan zakazni bekor qila olasiz.")
        allowed = {ST_PREPARING} if only_preparing else set(ACTIVE_STATUSES)
        await self._transition(order_id, allowed, ST_CANCELLED)
        if order_items(order):
            qty = await self._release_items(order_items(order))
        else:
            deducted = parse_number(order.get("deducted_qty"))
            qty = int(deducted) if deducted is not None and deducted >= 0 else order_amount(order)
            await self.inventory.release(order.get("product_id", ""), qty)
        await self.store.update(f"orders/{order_id}", {"cancelled_at": now_str(), "cancelled_by": str(actor_id),
                                                        "deducted_qty": 0})
        await self._audit(actor_id, order_id, "cancel", {"returned": qty})
        return dict(order, status=ST_CANCELLED, returned_qty=qty)

    async def set_ready(self, actor_id, order_id: str) -> dict:
        order = await self.get(order_id)
        await self._transition(order_id, set(ACTIVE_STATUSES), ST_READY)
        await self.store.update(f"orders/{order_id}", {"ready_at": now_str(), "ready_by": str(actor_id)})
        await self._audit(actor_id, order_id, "ready", {})
        return dict(order, status=ST_READY)

    async def set_preparing(self, actor_id, order_id: str) -> dict:
        order = await self.get(order_id)
        await self._transition(order_id, {ST_READY}, ST_PREPARING)
        await self._audit(actor_id, order_id, "unready", {})
        return dict(order, status=ST_PREPARING)

    async def deliver(self, actor_id, order_id: str, *, driver: str, price) -> dict:
        """Haydovchi yetkazib berdi yoki diller o'zi olib ketdi (driver == SELF_PICKUP_DRIVER)."""
        driver = clean_text(driver, 60)
        if not driver or not is_valid_key(driver):
            raise ServiceError("Haydovchi nomi noto'g'ri.")
        fee = parse_number(price, 0.0)
        if fee is None or fee < 0 or fee > 100_000:
            raise ServiceError("Narx noto'g'ri.")
        fee = money(fee)
        pickup = driver == SELF_PICKUP_DRIVER
        to = ST_PICKED_UP if pickup else ST_DELIVERED

        order = await self.get(order_id)
        await self._transition(order_id, set(ACTIVE_STATUSES), to)
        ts = now_str()
        price_label = f"{fee:g}$"
        await self.store.update(f"orders/{order_id}", {
            "driver": driver,
            "delivery_price": price_label,
            "pickup_discount": fee if pickup else 0,
            "month": month_key(),
            "delivered_at": ts,
            "delivered_by": str(actor_id),
        })
        client = order_client(order)
        await self.store.push(f"deliveries/{month_key()}", {
            "order_id": order_id, "client": client, "driver": driver, "price": price_label,
            "product_id": order.get("product_id", ""), "variant": order.get("variant", ""),
            "amount": order.get("amount", 1),
            "timestamp": ts, "comment": order.get("comment", ""),
        })
        updated = dict(order, status=to, driver=driver, delivery_price=price_label,
                       pickup_discount=fee if pickup else 0, delivered_at=ts)
        net = order_net(updated)
        if net > 0 and client and is_valid_key(client):
            note = (f"Olib ketdi (chegirma: {fee:g}$): " if pickup and fee else "Yetkazildi: ") + \
                   f"{product_label(order)} ({order_amount(order)} ta) (Buyurtma: {order_id})"
            await self.store.push(f"transactions/clients/{client}", {
                "type": "Chiqim", "amount": net, "timestamp": ts, "note": note,
            })
        if not pickup and fee > 0:
            await self.finance.adjust_driver(actor_id, driver, fee, "Kirim",
                                             f"Yetkazib berish haqi (Buyurtma: {order_id})")
        debt = await self.finance.recalc(client) if client else 0.0
        await self._audit(actor_id, order_id, "deliver", {"driver": driver, "price": fee})
        return dict(updated, net=net, gross=order_gross(updated), debt=debt)

    # ---------- tahrirlash ----------
    async def edit(self, actor_id, order_id: str, *, amount=None, due_date=None, comment=None, changed=None,
                   serial=None, collect=None, product=None, price=None, items=None) -> dict:
        """Admin tahriri. Faol buyurtmada hammasi; yetkazilganda — tartib raqam, qoldiq va narx."""
        order = await self.get(order_id)
        updates: dict = {}
        changes: dict = {}
        if order_items(order):
            if product not in (None, "") or amount is not None or price not in (None, ""):
                raise ServiceError("Bu zakazda bir nechta mebel bor — mebellar va narxlarni bloklar orqali o'zgartiring.")
            if items is not None:
                if order.get("status") not in ACTIVE_STATUSES:
                    raise Conflict("Mebellarni faqat faol buyurtmada o'zgartirish mumkin.")
                f, ch = await self._edit_items(order, items)
                updates.update(f)
                changes.update(ch)
        elif items is not None:
            raise ServiceError("Bu zakaz bitta mebelli — mebelni oddiy tahrir orqali o'zgartiring.")
        # Tartib raqam va qoldiq summani yetkazilgandan keyin ham to'g'rilash mumkin (PDF/hisob uchun)
        if serial is not None:
            s_txt = await self._check_serial(serial, order_client(order), exclude_id=order_id)
            if s_txt != order.get("serial", ""):
                updates["serial"] = s_txt
                changes["serial"] = s_txt or "—"
        if collect is not None:
            c_val, c_uzs = await self._collect_fields(collect)
            old_uzs = order.get("collect_uzs")
            if old_uzs is None and order.get("collect") not in (None, ""):
                old_uzs = int(round(float(order["collect"]) * 1000))     # eski yozuv: «48 534» = 48 534 000 so'm
            if c_uzs != (int(old_uzs) if old_uzs not in (None, "") else None):
                updates["collect"] = c_val
                updates["collect_uzs"] = c_uzs
                changes["collect"] = f"{c_uzs:,}".replace(",", " ") + " so'm" if c_uzs is not None else "—"
        status = order.get("status")
        only_meta = (amount is None and due_date is None and comment is None and changed is None and product is None
                     and items is None)
        if status not in ACTIVE_STATUSES and not only_meta:
            raise Conflict("Mebel, soni, muddat va izohni faqat faol buyurtmada o'zgartirish mumkin.")
        if price not in (None, "") and status not in ACTIVE_STATUSES and status not in DELIVERED_STATUSES:
            raise Conflict("Hisob-kitob qilingan yoki bekor qilingan buyurtma narxini o'zgartirib bo'lmaydi.")
        unit = money(order.get("price") or 0)
        cur_pid = order.get("product_id", "")
        if product not in (None, ""):
            name = clean_text(product, 60)
            new_pid = product_key(name)
            if not new_pid or not any(c.isalnum() for c in new_pid) or any(ord(c) < 32 for c in name):
                raise ServiceError("Mebel nomini kiriting.")
            if new_pid != product_key(cur_pid):
                rec = await self.inventory.get(new_pid)
                known = rec is not None or new_pid in {product_key(m) for m in await self.finance.catalog.models()}
                if not known and price in (None, ""):
                    if not money(order.get("price") or 0):
                        raise ServiceError("Bu mebel shablonda yo'q — 1 dona narxini kiriting.")
                    price = order.get("price")   # shablonda yo'q nom — eski narx saqlanadi
                stored_pid = new_pid if known else name
                qty_now = order_amount(order)
                old_ded = parse_number(order.get("deducted_qty"))
                old_ded = int(old_ded) if old_ded is not None and old_ded >= 0 else qty_now
                await self.inventory.release(cur_pid, old_ded)        # eski mebel omborga qaytadi
                new_ded = await self.inventory.reserve(stored_pid, qty_now)
                if price in (None, ""):
                    unit = self.inventory.unit_price(rec)
                updates.update({"product_id": stored_pid, "deducted_qty": new_ded, "price": unit,
                                "total_price": money(unit * qty_now)})
                changes["product_id"] = stored_pid
                cur_pid = stored_pid
        if price not in (None, ""):
            new_unit = self._parse_price(price)
            if new_unit != money(order.get("price") or 0) or "price" in updates:
                unit = new_unit
                updates.update({"price": unit, "total_price": money(unit * order_amount(order))})
                changes["price"] = f"{unit:g}$"
        if amount is not None:
            qty = parse_number(amount)
            if qty is None or qty != int(qty) or not (0 < qty <= MAX_AMOUNT):
                raise ServiceError(f"Soni 1 dan {MAX_AMOUNT} gacha butun son bo'lishi kerak.")
            qty = int(qty)
            old_qty = order_amount(order)
            if qty != old_qty:
                pid = cur_pid
                old_ded = parse_number(updates.get("deducted_qty", order.get("deducted_qty")))
                old_ded = int(old_ded) if old_ded is not None and old_ded >= 0 else old_qty
                # Avval eski ayirilganini qaytaramiz, keyin yangisini band qilamiz
                await self.inventory.release(pid, old_ded)
                new_ded = await self.inventory.reserve(pid, qty)
                updates.update({"amount": qty, "deducted_qty": new_ded, "total_price": money(unit * qty)})
                changes["amount"] = qty
        if due_date is not None:
            due = normalize_due_date(due_date)
            if not due:
                raise ServiceError("Sana noto'g'ri. Format: KK.OO.YYYY (bugundan oldin bo'lmasin).")
            if due != order.get("due_date"):
                updates["due_date"] = due
                changes["due_date"] = due
        if comment is not None:
            c = clean_text(comment, 500)
            if c != order.get("comment", ""):
                updates["comment"] = c
                changes["comment"] = c
        if isinstance(changed, bool) and changed != bool(order.get("changed")):
            updates["changed"] = changed
            changes["changed"] = "ha" if changed else "yo'q"
        if not updates:
            return dict(order, _changes={})
        updates["updated_at"] = now_str()
        await self.store.update(f"orders/{order_id}", updates)
        if updates.get("serial"):
            await self._remember_serial(order_client(order), updates["serial"])
        await self._audit(actor_id, order_id, "edit", changes)
        return dict(order, **updates, _changes=changes)

    # ---------- arxiv ----------
    async def archive_old(self, days: int = 60, limit: int = 500) -> int:
        """Yopilgan (hisob-kitob qilingan / bekor qilingan) eski buyurtmalarni `orders_archive/{oy}` ga ko'chiradi.

        Ular qarzga kirmaydi, shuning uchun hisob-kitob o'zgarmaydi; asosiy `orders` tuguni kichik qoladi.
        """
        from datetime import timedelta

        from ..constants import ST_SETTLED
        from ..utils import now, parse_datetime
        cutoff = (now() - timedelta(days=days)).replace(tzinfo=None)
        updates: dict = {}
        moved = 0
        for oid, o in (await self.all()).items():
            if o.get("status") not in (ST_SETTLED, ST_CANCELLED):
                continue
            ref = parse_datetime(o.get("cancelled_at") or o.get("delivered_at") or o.get("created_at"))
            if not ref or ref > cutoff:
                continue
            month = str(o.get("created_at", ""))[:7] or "eski"
            updates[f"orders_archive/{month}/{oid}"] = dict(o, archived_at=now_str())
            updates[f"orders/{oid}"] = None
            moved += 1
            if moved >= limit:
                break
        if updates:
            await self.store.update("", updates)
        return moved

    async def _audit(self, actor_id, order_id: str, action: str, details: dict) -> None:
        await self.store.push("audit_log", {"action": f"order_{action}", "order_id": order_id,
                                            "details": details, "by": str(actor_id), "at": now_str()})


__all__ = ["OrderService", "order_items", "items_label", "public_items"]
