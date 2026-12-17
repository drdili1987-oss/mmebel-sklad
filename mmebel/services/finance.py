"""Moliya: diller qarzlari, hisob-kitob, to'lovlar, haydovchi balanslari.

Qarz yagona funksiya — `compute_account` orqali hisoblanadi (avval kodda 4 marta takrorlangan edi).
`debts/{mijoz}` tuguni faqat kesh: har o'zgarishdan keyin qayta hisoblab yoziladi.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date

from ..constants import (
    DEBT_EXCLUDED_STATUSES,
    SELF_PICKUP_DRIVER,
    ST_PREPARING,
    ST_READY,
    ST_SETTLED,
)
from ..store import Store
from ..utils import (
    clean_text, is_valid_key, iter_records, money, now_str, parse_date, parse_number, product_key, product_label,
)
from .errors import Conflict, NotFound, ServiceError, run_tx

MAX_PAYMENT = 10_000_000
# Mijozlardan olinadigan pul so'mda va «ming so'm» birligida kiritiladi (48 534 = 48 534 000 so'm).
# Dillerning qarzi dollarda hisoblanadi: har bir to'lov o'sha kunning kursi bilan o'giriladi va qotib qoladi.
# Eski yozuvlar (cur maydoni yo'q) o'zgarmaydi — ularni faqat egasi tasdiqlagan ro'yxat bo'yicha ko'chiramiz (migrate_legacy).
LEGACY_RATE = 12000.0
MIN_RATE, MAX_RATE = 1000.0, 100000.0


def entry_usd(h: dict) -> float:
    """accounting_history «qisman» yozuvining dollardagi qiymati (manfiy bo'lishi mumkin — tuzatish)."""
    return money(h.get("partial_payment") or 0)


def entry_uzs(h: dict) -> int:
    """To'lovning so'mdagi qiymati (so'mda kiritilmagan yozuvlar uchun 0)."""
    if h.get("cur") == "uzs":
        return int(round(float(h.get("uzs") or 0)))
    return 0


def to_usd(ming, rate: float) -> float:
    """«ming so'm» ni dollarga o'giradi."""
    return money(float(ming) * 1000 / float(rate))
MAX_PENDING_PER_DILLER = 3  # adminlarni xabar bilan "bombardimon" qilmaslik uchun


def order_client(o: dict) -> str:
    return str(o.get("client_name") or o.get("client") or "").strip()


def order_amount(o: dict) -> int:
    n = parse_number(o.get("amount"))
    return int(n) if n and n > 0 else 1


def order_gross(o: dict, products: dict | None = None) -> float:
    total = parse_number(o.get("total_price"))
    if total:
        return money(total)
    price = parse_number(o.get("price"))
    if price:
        return money(price * order_amount(o))
    if products:
        p = products.get(product_key(o.get("product_id", "")))
        if isinstance(p, dict):
            unit = parse_number(p.get("narxi"))
            if unit:
                return money(unit * order_amount(o))
    return 0.0


def order_discount(o: dict) -> float:
    if o.get("driver") == SELF_PICKUP_DRIVER:
        return money(o.get("pickup_discount") or 0)
    return 0.0


def order_net(o: dict, products: dict | None = None) -> float:
    return money(max(0.0, order_gross(o, products) - order_discount(o)))


@dataclass
class Account:
    client: str
    debt: float = 0.0
    partial_total: float = 0.0
    pending: list[dict] = field(default_factory=list)      # tayyorlanayotgan (qarzga kirmaydi)
    unsettled: list[dict] = field(default_factory=list)    # yetkazilgan, hisob-kitob qilinmagan
    accounted_ids: set[str] = field(default_factory=set)

    def to_dict(self) -> dict:
        return {
            "client": self.client,
            "debt": self.debt,
            "partial_total": self.partial_total,
            "pending": self.pending,
            "unsettled": self.unsettled,
        }


def compute_account(client: str, orders: dict, history: dict | None, products: dict | None) -> Account:
    acc = Account(client=client)
    target = client.strip().lower()
    hist = list(iter_records(history or {}))

    for _, h in hist:
        if h.get("accounting_type") == "toliq" and h.get("order_id"):
            acc.accounted_ids.add(str(h["order_id"]))
    partial_by_order: dict[str, float] = {}
    uzs_by_order: dict[str, int] = {}
    for _, h in hist:
        if h.get("accounting_type") != "qisman" or h.get("settled"):
            continue
        oid = str(h.get("order_id") or "")
        if oid and oid in acc.accounted_ids:
            continue
        amt = entry_usd(h)
        acc.partial_total += amt
        if oid:
            partial_by_order[oid] = partial_by_order.get(oid, 0.0) + amt
            uzs_by_order[oid] = uzs_by_order.get(oid, 0) + entry_uzs(h)

    total = 0.0
    for oid, o in iter_records(orders or {}):
        if order_client(o).lower() != target:
            continue
        status = o.get("status", "")
        row = {
            "order_id": oid,
            "product_id": o.get("product_id", ""), "variant": o.get("variant", ""),
            "amount": order_amount(o),
            "status": status,
            "due_date": o.get("due_date", ""),
            "comment": o.get("comment", ""),
            "created_at": o.get("created_at", ""),
            "delivered_at": o.get("delivered_at", ""),
            "driver": o.get("driver", ""),
            "delivery_price": o.get("delivery_price", ""),
            "serial": o.get("serial", ""),
            "worker_name": o.get("worker_name") or "",
            "collect_uzs": o.get("collect_uzs"),
            "gross": order_gross(o, products),
            "discount": order_discount(o),
            "net": order_net(o, products),
            "paid_partial": money(partial_by_order.get(oid, 0.0)),
            "paid_uzs": int(uzs_by_order.get(oid, 0)),
        }
        if status in (ST_PREPARING, ST_READY):
            acc.pending.append(row)
            continue
        if status in DEBT_EXCLUDED_STATUSES or oid in acc.accounted_ids:
            continue
        total += row["net"]
        acc.unsettled.append(row)

    acc.pending.sort(key=lambda r: (r["due_date"] or "", r["created_at"] or ""))
    acc.unsettled.sort(key=lambda r: r["delivered_at"] or r["created_at"] or "", reverse=True)
    acc.partial_total = money(acc.partial_total)
    acc.debt = money(total - acc.partial_total)
    return acc


class FinanceService:
    def __init__(self, store: Store, catalog):
        self.comfort = None   # ComfortPriceService (Services da ulanadi)
        self.store = store
        self.catalog = catalog

    # ---------- qarzlar ----------
    async def account(self, client: str, *, save: bool = True) -> Account:
        if not is_valid_key(client):
            raise ServiceError("Mijoz nomi noto'g'ri.")
        orders = await self.store.get("orders") or {}
        history = await self.store.get(f"accounting_history/{client}") or {}
        products = await self.store.get("mebellar") or {}
        acc = compute_account(client, orders, history, products)
        if save:
            await self.store.set(f"debts/{client}", acc.debt)
        return acc

    async def recalc(self, client: str) -> float:
        if not client or not is_valid_key(client):
            return 0.0
        return (await self.account(client)).debt

    async def all_debts(self) -> list[dict]:
        orders = await self.store.get("orders") or {}
        history_all = await self.store.get("accounting_history") or {}
        products = await self.store.get("mebellar") or {}
        names = {c: c for c in await self.catalog.clients()}
        for _, o in iter_records(orders):
            c = order_client(o)
            if c and c.lower() not in {n.lower() for n in names}:
                names[c] = c
        out, updates = [], {}
        for client in names:
            if not is_valid_key(client):
                continue
            hist = history_all.get(client) if isinstance(history_all, dict) else None
            acc = compute_account(client, orders, hist, products)
            updates[client] = acc.debt
            out.append({"client": client, "debt": acc.debt, "unsettled": len(acc.unsettled),
                        "pending": len(acc.pending)})
        if updates:
            await self.store.update("debts", updates)
        out.sort(key=lambda r: r["debt"], reverse=True)
        return out

    async def history(self, client: str) -> list[dict]:
        if not is_valid_key(client):
            raise ServiceError("Mijoz nomi noto'g'ri.")
        raw = await self.store.get(f"accounting_history/{client}") or {}
        rows = [dict(v, id=k, usd=entry_usd(v), uzs_amount=entry_uzs(v)) for k, v in iter_records(raw)]
        rows.sort(key=lambda r: r.get("accounting_date", ""), reverse=True)
        return rows

    async def delete_payment(self, actor_id, client: str, hid: str) -> dict:
        """Admin: adashib kiritilgan qisman to'lovni tarixdan o'chiradi. Nusxasi `deleted_payments` da saqlanadi
        (kim, qachon o'chirgani bilan). Hisob-kitobda ishlatilgan (yopilgan) to'lovni o'chirib bo'lmaydi."""
        if not is_valid_key(client) or not is_valid_key(hid):
            raise NotFound("To'lov topilmadi.")
        rec = await self.store.get(f"accounting_history/{client}/{hid}")
        if not isinstance(rec, dict) or rec.get("accounting_type") != "qisman":
            raise NotFound("Qisman to'lov topilmadi.")
        if rec.get("settled"):
            raise Conflict("Bu to'lov hisob-kitobda ishlatilgan (buyurtma yopilgan), o'chirib bo'lmaydi.")
        oid = rec.get("order_id")
        if oid and (await self.store.get(f"orders/{oid}/status")) == ST_SETTLED:
            raise Conflict("To'lov bog'langan buyurtma allaqachon yopilgan, o'chirib bo'lmaydi.")
        await self.store.push(f"deleted_payments/{client}", {**rec, "orig_id": hid, "deleted_by": str(actor_id),
                                                             "deleted_at": now_str()})
        await self.store.delete(f"accounting_history/{client}/{hid}")
        debt = await self.recalc(client)
        return {"deleted": hid, "usd": entry_usd(rec), "debt": debt}

    # ---------- dollar kursi (faqat admin kiritadi; yangisi kiritilguncha shu kurs amal qiladi) ----------
    async def current_rate(self) -> float:
        cur = await self.store.get("fx/current")
        try:
            r = float((cur or {}).get("rate") or 0)
        except (TypeError, ValueError):
            r = 0.0
        return r if MIN_RATE <= r <= MAX_RATE else LEGACY_RATE

    async def fx_info(self) -> dict:
        cur = await self.store.get("fx/current") or {}
        log = [dict(v) for _, v in iter_records(await self.store.get("fx_log") or {})]
        log.sort(key=lambda r: r.get("at", ""), reverse=True)
        return {"rate": await self.current_rate(), "is_set": bool(cur.get("rate")), "at": cur.get("at", ""),
                "legacy_rate": LEGACY_RATE, "log": log[:20]}

    async def set_rate(self, actor_id, rate) -> dict:
        r = parse_number(rate)
        if r is None or not (MIN_RATE <= r <= MAX_RATE):
            raise ServiceError(f"Kurs {MIN_RATE:g} dan {MAX_RATE:g} gacha bo'lishi kerak (1$ necha so'm).")
        rec = {"rate": round(float(r), 2), "at": now_str(), "by": str(actor_id)}
        await self.store.set("fx/current", rec)
        await self.store.push("fx_log", rec)
        return await self.fx_info()

    async def settle_order(self, actor_id, client: str, order_id: str) -> dict:
        acc = await self.account(client, save=False)
        row = next((r for r in acc.unsettled if r["order_id"] == order_id), None)
        if not row:
            raise Conflict("Bu buyurtma hisob-kitob uchun mavjud emas (allaqachon yopilgan yoki yetkazilmagan).")
        received, consumed = await self._settle_row(actor_id, client, row)
        new_debt = await self.recalc(client)
        return {"order_id": order_id, "net": row["net"], "received": received, "from_advance": consumed,
                "debt": new_debt}

    async def _settle_row(self, actor_id, client: str, row: dict) -> tuple[float, float]:
        """Bitta yetkazilgan buyurtmani yopadi. (olingan pul, umumiy to'lovdan yechilgan) qaytaradi."""
        order_id = row["order_id"]

        def tx(cur):
            if cur in DEBT_EXCLUDED_STATUSES:
                raise Conflict("Buyurtma holati o'zgargan, qaytadan oching.")
            return ST_SETTLED

        await run_tx(self.store, f"orders/{order_id}/status", tx)
        order = await self.store.get(f"orders/{order_id}") or {}
        ts = now_str()
        # Buyurtmaga bog'lanmagan (umumiy) qisman to'lovlar avval shu buyurtmani yopishga ketadi.
        # Aks holda bitta pul qarzni ikki marta kamaytirardi: umumiy to'lov sifatida ham, «To'landi» sifatida ham.
        remaining = money(max(0.0, row["net"] - row["paid_partial"]))
        consumed = await self._consume_unlinked(client, remaining, order_id, ts)
        await self.store.push(f"accounting_history/{client}", {
            "order_id": order_id, "client_name": client,
            "product_id": order.get("product_id", ""), "variant": order.get("variant", ""),
            "amount": order.get("amount", "1"),
            "due_date": order.get("due_date", ""), "price": order.get("price", 0),
            "total_price": order.get("total_price", 0), "comment": order.get("comment", ""),
            "accounting_type": "toliq", "accounting_date": ts, "status": ST_SETTLED,
            "by": str(actor_id),
        })
        received = money(max(0.0, remaining - consumed))
        if received > 0:
            await self.store.push(f"transactions/clients/{client}", {
                "type": "Kirim", "amount": received, "timestamp": ts,
                "note": f"Hisob kitob qilindi: {order_id} ({product_label(order)})",
            })
        return received, consumed

    async def _free_unlinked_total(self, client: str) -> float:
        history = await self.store.get(f"accounting_history/{client}") or {}
        return money(sum(entry_usd(h) for _, h in iter_records(history)
                         if h.get("accounting_type") == "qisman" and not h.get("settled") and not h.get("order_id")))

    async def last_settlement(self, client: str) -> dict | None:
        """Oxirgi hisob-kitob (sanalar oralig'i) — eslatma uchun."""
        raw = await self.store.get(f"settlements/{client}") or {}
        rows = [v for _, v in iter_records(raw) if isinstance(v, dict)]
        return max(rows, key=lambda v: v.get("at", "")) if rows else None

    async def _record_settlement(self, actor_id, client: str, start: str, end: str, count: int,
                                 received: float, kind: str, order_ids: list[str]) -> None:
        await self.store.push(f"settlements/{client}", {
            "from": start, "to": end, "count": count, "received": received, "kind": kind,
            "at": now_str(), "by": str(actor_id), "order_ids": list(order_ids),
        })

    async def settlement_batches(self, client: str) -> list[dict]:
        """Barcha hisob-kitoblar, yangisi birinchi. Sana oralig'i saqlangan yangi yozuvlar + eskilari
        (oralig'i noma'lum: faqat yopilgan kun bo'yicha guruhlanadi)."""
        if not is_valid_key(client):
            raise ServiceError("Mijoz nomi noto'g'ri.")
        out: list[dict] = []
        known: set[str] = set()
        raw = await self.store.get(f"settlements/{client}") or {}
        for _, v in iter_records(raw):
            if not isinstance(v, dict):
                continue
            ids = [str(x) for x in (v.get("order_ids") or [])]
            known.update(ids)
            out.append({"at": v.get("at", ""), "from": v.get("from", ""), "to": v.get("to", ""),
                        "count": int(v.get("count") or len(ids)), "received": money(v.get("received") or 0),
                        "by": str(v.get("by", "")), "kind": v.get("kind", ""), "order_ids": ids, "legacy": False})
        history = await self.store.get(f"accounting_history/{client}") or {}
        legacy: dict[str, dict] = {}
        for _, h in iter_records(history):
            oid = str(h.get("order_id") or "")
            if h.get("accounting_type") != "toliq" or not oid or oid in known:
                continue
            at = str(h.get("accounting_date", ""))
            g = legacy.setdefault(at[:10], {"at": at, "from": "", "to": "", "count": 0, "received": None,
                                            "by": str(h.get("by", "")), "kind": "eski", "order_ids": [], "legacy": True})
            g["order_ids"].append(oid)
            g["count"] += 1
            g["at"] = max(g["at"], at)
        out += legacy.values()
        out.sort(key=lambda b: b["at"], reverse=True)
        return out

    async def settle_range(self, actor_id, client: str, start: date | None, end: date | None, *,
                           confirm: bool = False) -> dict:
        """Yetkazilgan sana oralig'idagi (ikkala chegara ham kiradi) hali yopilmagan buyurtmalarni yopadi.

        confirm=False — faqat ko'rinish (hech narsa o'zgarmaydi). Oldin yopilganlar qayta olinmaydi.
        """
        if not start or not end:
            raise ServiceError("Sanalarni to'g'ri kiriting (dan va gacha).")
        if start > end:
            raise ServiceError("Boshlanish sanasi tugash sanasidan keyin bo'lmasin.")
        acc = await self.account(client, save=False)
        rows = []
        for r in acc.unsettled:
            d = parse_date(r.get("delivered_at"))
            if d and start <= d <= end:
                rows.append(r)
        rows.sort(key=lambda r: str(r.get("delivered_at") or ""))
        net_total = money(sum(r["net"] for r in rows))
        paid_total = money(sum(r["paid_partial"] for r in rows))
        remaining = money(net_total - paid_total)       # halol natija: ortiqcha to'langan bo'lsa manfiy bo'lishi mumkin
        from_advance = money(min(max(0.0, remaining), await self._free_unlinked_total(client)))
        preview = {
            "from": start.isoformat(), "to": end.isoformat(), "count": len(rows),
            "net_total": net_total, "paid_total": paid_total,
            "paid_uzs": int(sum(r.get("paid_uzs") or 0 for r in rows)),
            "from_advance": from_advance, "to_receive": money(remaining - from_advance),
            "overpaid": [r["order_id"] for r in rows if r["paid_partial"] > r["net"] + 0.005],
            "rows": [{"order_id": r["order_id"], "serial": r.get("serial", ""), "product_id": r["product_id"],
                      "variant": r.get("variant", ""), "amount": r["amount"], "delivered_at": r["delivered_at"],
                      "net": r["net"], "paid_usd": r["paid_partial"], "paid_uzs": r.get("paid_uzs") or 0}
                     for r in rows],
        }
        if not confirm:
            return preview
        if not rows:
            raise Conflict("Bu sanalarda hisob-kitob qilinmagan yetkazilgan buyurtma yo'q.")
        settled = skipped = 0
        received = 0.0
        done_ids: list[str] = []
        for r in rows:
            try:
                rec, _ = await self._settle_row(actor_id, client, r)
            except Conflict:      # bu orada boshqa joydan yopilgan bo'lsa — o'tkazib yuboramiz
                skipped += 1
                continue
            settled += 1
            done_ids.append(r["order_id"])
            received = money(received + rec)
        if settled:
            await self._record_settlement(actor_id, client, preview["from"], preview["to"], settled, received,
                                          "davr", done_ids)
        debt = await self.recalc(client)
        return {**preview, "settled": settled, "skipped": skipped, "received": received, "debt": debt}

    async def _consume_unlinked(self, client: str, need: float, order_id: str, ts: str) -> float:
        """Umumiy (buyurtmaga bog'lanmagan) qisman to'lovlardan `need` gacha yechadi (eskisidan boshlab).

        Yechilgan yozuv `settled` deb belgilanadi; ortib qolgan qismi yangi umumiy yozuv bo'lib qoladi.
        """
        if need <= 0:
            return 0.0
        history = await self.store.get(f"accounting_history/{client}") or {}
        free = [(hid, h) for hid, h in iter_records(history)
                if h.get("accounting_type") == "qisman" and not h.get("settled") and not h.get("order_id")]
        free.sort(key=lambda kv: kv[1].get("accounting_date", ""))
        updates: dict = {}
        used = 0.0
        for hid, h in free:
            if used >= need:
                break
            amt = entry_usd(h)
            if amt <= 0:
                continue
            take = min(amt, money(need - used))
            used = money(used + take)
            updates[f"accounting_history/{client}/{hid}/settled"] = ts
            updates[f"accounting_history/{client}/{hid}/settled_by_order"] = order_id
            if take < amt:
                key = self.store.new_key(f"accounting_history/{client}")
                rest = {
                    "order_id": "", "client_name": client, "partial_payment": money(amt - take), "cur": "usd",
                    "comment": f"Umumiy to'lov qoldig'i ({order_id} yopilgandan keyin)",
                    "accounting_type": "qisman", "accounting_date": h.get("accounting_date", ts),
                    "status": "Qisman to'ladi", "by": h.get("by", ""),
                }
                if h.get("cur") == "uzs" and h.get("rate"):    # so'mdagi to'lov: qoldig'i ham o'sha kurs bilan
                    rate = float(h["rate"])
                    rest.update(cur="uzs", rate=rate, uzs=int(round((amt - take) * rate)))
                updates[f"accounting_history/{client}/{key}"] = rest
        if updates:
            await self.store.update("", updates)
        return used

    async def convert_uzs(self, ming) -> dict:
        """«ming so'm» kiritilgan summani joriy kurs bilan dollarga o'giradi (saqlamaydi)."""
        v = parse_number(ming)
        if v is None or v == 0 or abs(v) > MAX_PAYMENT:
            raise ServiceError("So'm summasi noto'g'ri.")
        rate = await self.current_rate()
        return {"uzs": int(round(v * 1000)), "rate": rate, "usd": to_usd(v, rate)}

    async def partial_payment(self, actor_id, client: str, amount, order_id: str | None = None,
                              note: str = "", *, uzs_ming=None, fx: dict | None = None) -> float:
        """To'lovni yozadi. `uzs_ming` (ming so'm) berilsa — joriy kurs bilan $ ga o'giriladi va kurs qotadi;
        `fx` ({"uzs","rate","usd"}) berilsa — tayyor o'girma ishlatiladi (yig'uvchi to'lovi). Aks holda `amount` — dollar."""
        extra: dict = {"cur": "usd"}
        if fx is None and uzs_ming not in (None, ""):
            fx = await self.convert_uzs(uzs_ming)
        if fx is not None:
            amt = money(fx["usd"])
            extra = {"cur": "uzs", "uzs": int(fx["uzs"]), "rate": float(fx["rate"])}
            if fx["uzs"] <= 0 or amt <= 0:
                raise ServiceError("To'lov summasi musbat son bo'lishi kerak.")
        else:
            amt = parse_number(amount)
            if amt is None or amt <= 0 or amt > MAX_PAYMENT:
                raise ServiceError("To'lov summasi musbat son bo'lishi kerak.")
            amt = money(amt)
        order = {}
        if order_id:
            order = await self.store.get(f"orders/{order_id}") or {}
            if not order or order_client(order).lower() != client.strip().lower():
                raise NotFound("Buyurtma topilmadi.")
        ts = now_str()
        await self.store.push(f"accounting_history/{client}", {
            "order_id": order_id or "", "client_name": client,
            "product_id": order.get("product_id", ""), "variant": order.get("variant", ""),
            "amount": order.get("amount", ""),
            "due_date": order.get("due_date", ""), "partial_payment": amt,
            "comment": clean_text(note, 200) or order.get("comment", ""),
            "accounting_type": "qisman", "accounting_date": ts, "status": "Qisman to'ladi",
            "by": str(actor_id), **extra,
        })
        await self.store.push(f"transactions/clients/{client}", {
            "type": "Kirim", "amount": amt, "timestamp": ts,
            "note": f"Qisman to'lov: {order_id or 'umumiy'}" + (f" ({product_label(order)})" if order else ""),
        })
        return await self.recalc(client)

    async def adjust_order_payment(self, actor_id, client: str, order_id: str, delta: float, note: str = "",
                                   *, fx: dict | None = None) -> float:
        """Buyurtmaga bog'langan to'lovni tuzatish (musbat yoki manfiy farq) — tasdiqlangan tahrirlar uchun.
        `fx` — so'm farqi (manfiy bo'lishi mumkin): {"uzs","rate","usd"}."""
        extra: dict = {"cur": "usd"}
        if fx is not None:
            delta = money(fx["usd"])
            extra = {"cur": "uzs", "uzs": int(fx["uzs"]), "rate": float(fx["rate"])}
        delta = money(delta)
        if not delta:
            return await self.recalc(client)
        order = await self.store.get(f"orders/{order_id}") or {}
        ts = now_str()
        await self.store.push(f"accounting_history/{client}", {
            "order_id": order_id, "client_name": client, "product_id": order.get("product_id", ""),
            "variant": order.get("variant", ""), "amount": order.get("amount", ""), "partial_payment": delta,
            "comment": clean_text(note, 200), "accounting_type": "qisman", "accounting_date": ts,
            "status": "To'lov tuzatildi", "by": str(actor_id), **extra,
        })
        await self.store.push(f"transactions/clients/{client}", {
            "type": "Kirim" if delta > 0 else "Chiqim", "amount": abs(delta), "timestamp": ts,
            "note": f"To'lov tuzatildi: {order_id} ({clean_text(note, 120)})",
        })
        return await self.recalc(client)

    async def settle_all(self, actor_id, client: str) -> dict:
        acc = await self.account(client, save=False)
        history = await self.store.get(f"accounting_history/{client}") or {}
        ts = now_str()
        updates: dict = {}
        settled = 0
        for row in acc.unsettled:
            oid = row["order_id"]
            key = self.store.new_key(f"accounting_history/{client}")
            updates[f"accounting_history/{client}/{key}"] = {
                "order_id": oid, "client_name": client, "product_id": row["product_id"], "variant": row.get("variant", ""),
                "amount": row["amount"], "due_date": row["due_date"], "total_price": row["gross"],
                "comment": row["comment"], "accounting_type": "toliq", "accounting_date": ts,
                "status": ST_SETTLED, "note": "Barchasini hisob kitob qilish", "by": str(actor_id),
            }
            updates[f"orders/{oid}/status"] = ST_SETTLED
            settled += 1
        # Buyurtmaga bog'lanmagan qisman to'lovlar ham shu hisob-kitobga kiradi — aks holda qarz manfiy bo'lib qolardi.
        # Hali tayyorlanayotgan buyurtmalar uchun avans to'lovlari saqlanib qoladi.
        pending_ids = {r["order_id"] for r in acc.pending}
        for hid, h in iter_records(history):
            oid = str(h.get("order_id") or "")
            if h.get("accounting_type") == "qisman" and not h.get("settled") \
                    and oid not in acc.accounted_ids and oid not in pending_ids:
                updates[f"accounting_history/{client}/{hid}/settled"] = ts
        received = money(max(0.0, acc.debt))
        if updates:
            await self.store.update("", updates)
        dates = sorted(d for r in acc.unsettled if (d := parse_date(r.get("delivered_at"))))
        if settled and dates:
            await self._record_settlement(actor_id, client, dates[0].isoformat(), dates[-1].isoformat(),
                                          settled, received, "hammasi", [r["order_id"] for r in acc.unsettled])
        if received > 0:
            await self.store.push(f"transactions/clients/{client}", {
                "type": "Kirim", "amount": received, "timestamp": ts,
                "note": f"Barchasini hisob kitob qilish ({settled} ta buyurtma)",
            })
        new_debt = await self.recalc(client)
        return {"settled": settled, "received": received, "debt": new_debt}

    async def client_transactions(self, client: str) -> list[dict]:
        raw = await self.store.get(f"transactions/clients/{client}") or {}
        rows = [dict(v, id=k) for k, v in iter_records(raw)]
        rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return rows

    # ---------- diller to'lov xabarnomalari ----------
    async def create_pending_payment(self, diller_tg_id: int, diller_name: str, client: str, amount) -> dict:
        amt = parse_number(amount)
        if amt is None or amt <= 0 or amt > MAX_PAYMENT:
            raise ServiceError("To'lov summasi musbat son bo'lishi kerak.")
        if not is_valid_key(client):
            raise ServiceError("Mijoz nomi aniqlanmadi. Admin bilan bog'laning.")
        mine = [p for p in await self.pending_payments() if str(p.get("diller_tg_id")) == str(diller_tg_id)]
        if len(mine) >= MAX_PENDING_PER_DILLER:
            raise ServiceError(f"Sizda tasdiq kutilayotgan {len(mine)} ta to'lov bor. "
                               "Admin ularni ko'rib chiqqach, yangisini yuboring.")
        pay_id = uuid.uuid4().hex[:8].upper()
        record = {"pay_id": pay_id, "diller_tg_id": int(diller_tg_id), "diller_name": clean_text(diller_name, 80),
                  "client_name": client, "amount": money(amt), "timestamp": now_str(), "status": "pending"}
        await self.store.set(f"pending_payments/{pay_id}", record)
        return record

    async def pending_payments(self) -> list[dict]:
        raw = await self.store.get("pending_payments") or {}
        rows = [dict(v, pay_id=v.get("pay_id") or k) for k, v in iter_records(raw) if v.get("status") == "pending"]
        rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return rows

    async def resolve_payment(self, actor_id, pay_id: str, approve: bool) -> tuple[dict, float | None]:
        pay = await self.store.get(f"pending_payments/{pay_id}")
        if not isinstance(pay, dict):
            raise NotFound("To'lov topilmadi.")
        target = "confirmed" if approve else "rejected"

        def tx(cur):
            if cur != "pending":
                raise Conflict(f"Bu to'lov allaqachon ko'rib chiqilgan ({cur}).")
            return target

        await run_tx(self.store, f"pending_payments/{pay_id}/status", tx)
        await self.store.update(f"pending_payments/{pay_id}", {"resolved_by": str(actor_id), "resolved_at": now_str()})
        new_debt = None
        if approve:
            new_debt = await self.partial_payment(
                actor_id, pay["client_name"], pay["amount"],
                note=f"Diller to'lov bildirdi: {pay.get('diller_name', '')} (ID: {pay_id})",
            )
        return pay, new_debt

    # ---------- haydovchilar ----------
    async def driver_balances(self) -> list[dict]:
        raw = await self.store.get("driver_balances") or {}
        names = list(await self.catalog.drivers())
        for k in raw if isinstance(raw, dict) else {}:
            if k not in names:
                names.append(k)
        return [{"driver": n, "balance": money((raw or {}).get(n, 0) if isinstance(raw, dict) else 0)}
                for n in names]

    async def driver_balance(self, driver: str) -> float:
        if not is_valid_key(driver):
            raise ServiceError("Haydovchi nomi noto'g'ri.")
        return money(await self.store.get(f"driver_balances/{driver}") or 0)

    async def adjust_driver(self, actor_id, driver: str, delta: float, kind: str, note: str) -> float:
        if not is_valid_key(driver):
            raise ServiceError("Haydovchi nomi noto'g'ri.")
        delta = money(delta)
        new = await self.store.transaction(f"driver_balances/{driver}", lambda cur: money(money(cur or 0) + delta))
        await self.store.push(f"transactions/drivers/{driver}", {
            "type": kind, "amount": abs(delta), "timestamp": now_str(), "note": clean_text(note, 200),
            "by": str(actor_id),
        })
        return money(new)

    async def driver_payment(self, actor_id, driver: str, amount, direction: str) -> float:
        amt = parse_number(amount)
        if amt is None or amt <= 0 or amt > MAX_PAYMENT:
            raise ServiceError("Summa musbat son bo'lishi kerak.")
        if direction == "give":
            return await self.adjust_driver(actor_id, driver, -amt, "Chiqim", "Pul berildi")
        if direction == "receive":
            return await self.adjust_driver(actor_id, driver, amt, "Kirim", "Pul qaytardi / Haqqi yozildi")
        raise ServiceError("Noma'lum amal.")

    async def driver_history(self, driver: str) -> list[dict]:
        raw = await self.store.get(f"transactions/drivers/{driver}") or {}
        rows = [dict(v, id=k) for k, v in iter_records(raw)]
        rows.sort(key=lambda r: r.get("timestamp", ""), reverse=True)
        return rows



__all__ = ["FinanceService", "compute_account", "order_net", "order_gross", "order_amount", "order_client"]
