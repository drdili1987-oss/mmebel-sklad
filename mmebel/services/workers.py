"""Mebel yig'uvchilar (haydovchilar): profil, buyurtmaga tayinlash, mijozga topshirish, ostatka va kassa.

Pul oqimi:
  * yig'uvchi mijozdan NAQD olgan ostatka — uning kassasiga (sexga topshirishi kerak bo'lgan qarz);
  * KARTA orqali kelgani zavod hisobiga tushgan — yig'uvchi kassasiga qo'shilmaydi;
  * har ikkalasi ham diller (masalan, Comfort) qarzidan avtomatik ayriladi (buyurtmaga bog'langan to'lov).
  * yig'uvchi kassani admin yoki omborchiga topshiradi -> qabul qiluvchi tasdiqlaydi;
    omborchiga topshirilgan pul omborchi kassasiga o'tadi, u ham adminga topshiradi.

Bazada:
  workers/{wid}            {name, phone, uid, active, created_at, created_by}
  worker_phones/{digits}   wid   (bot orqali raqam ulashilganda profilga bog'lash uchun)
  wpay/{pid}               mijozdan olingan to'lov yozuvi (naqd/karta, rasmlar, izoh)
  cash/{holder}            kassa qoldig'i ($), holder = w_{wid} | u_{uid}
  cash_log/{holder}/{k}    kassa tarixi
  cash_transfers/{tid}     topshirish so'rovi (pending -> approved/rejected)
  uploads/{uid}/{key}      yuklangan rasm (Telegram file_id) — faqat o'z rasmini biriktira oladi
"""
from __future__ import annotations

import time

from ..constants import (
    ACTIVE_STATUSES,
    DELIVERED_STATUSES,
    ROLE_ADMIN,
    ROLE_MIJOZ,
    ROLE_OMBORCHI,
    ROLE_YIGUVCHI,
    ST_CANCELLED,
    ST_SETTLED,
)
from ..store import Store
from ..utils import (
    clean_text,
    is_valid_key,
    iter_records,
    money,
    month_key,
    now_str,
    parse_number,
)
from .errors import Conflict, NotFound, ServiceError, run_tx
from .finance import LEGACY_RATE, MAX_RATE, MIN_RATE, order_client, to_usd

MAX_PHOTOS = 5
MAX_UZS = 100_000_000             # bitta olingan summaning chegarasi (so'm): undan ko'p — xato yozilgan nol
MAX_MING = MAX_UZS // 1000
AMOUNT_TOO_BIG = (f"Kiritilgan summa {MAX_UZS:,} so'mdan oshib ketdi. Bu noreal narx! "
                  "Iltimos, kiritilgan raqamlarni tekshirib qaytadan yozing.").replace(",", " ")
METHODS = {"naqd": "Naqd", "karta": "Karta"}
TO_ROLES = {ROLE_ADMIN: "adminga", ROLE_OMBORCHI: "omborchiga"}
UPLOAD_TTL = 24 * 3600

UZ_MONTHS = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentyabr", "oktyabr",
             "noyabr", "dekabr"]


def human_date(ts: str) -> str:
    """'2026-11-11 14:03:00' -> '11-noyabr 2026'."""
    try:
        y, m, d = str(ts)[:10].split("-")
        return f"{int(d)}-{UZ_MONTHS[int(m) - 1]} {y}"
    except (ValueError, IndexError):
        return str(ts)[:10]


def fmt_usd(v) -> str:
    v = money(v)
    s = f"{v:,.2f}".rstrip("0").rstrip(".").replace(",", " ")
    return f"{s}$"


def fmt_uzs(v) -> str:
    return f"{int(round(float(v or 0))):,}".replace(",", " ") + " so'm"


def _uzs_of(p: dict) -> int:
    """To'lovning so'mdagi qiymati: yangisida `uzs`, eskisida summa ming so'm deb olinadi."""
    return int(round(float(p["uzs"]))) if p.get("uzs") is not None else int(round(float(p.get("amount") or 0) * 1000))


def worker_holder(wid: str) -> str:
    return f"w_{wid}"


def staff_holder(uid) -> str:
    return f"u_{uid}"


class WorkerService:
    def __init__(self, store: Store, users, orders, finance):
        self.store = store
        self.users = users
        self.orders = orders
        self.finance = finance

    # ---------- profil ----------
    async def all(self) -> dict[str, dict]:
        return {k: v for k, v in iter_records(await self.store.get("workers") or {})}

    async def get(self, wid: str) -> dict:
        if not wid or not is_valid_key(wid):
            raise NotFound("Yig'uvchi topilmadi.")
        w = await self.store.get(f"workers/{wid}")
        if not isinstance(w, dict):
            raise NotFound("Yig'uvchi topilmadi.")
        return w

    async def by_uid(self, uid) -> tuple[str, dict] | None:
        for wid, w in (await self.all()).items():
            if str(w.get("uid") or "") == str(uid):
                return wid, w
        return None

    async def require_self(self, uid) -> tuple[str, dict]:
        found = await self.by_uid(uid)
        if not found:
            raise ServiceError("Sizga yig'uvchi profili biriktirilmagan. Admin yoki omborchiga murojaat qiling.")
        if found[1].get("active") is False:
            raise ServiceError("Profilingiz o'chirilgan. Admin bilan bog'laning.")
        return found

    async def create(self, actor_id, name: str, phone: str) -> tuple[str, dict]:
        from .sessions import normalize_phone
        name = clean_text(name, 60)
        if not name or not is_valid_key(name):
            raise ServiceError("Ismni kiriting (. $ # [ ] / belgilarisiz).")
        digits = normalize_phone(phone)
        if not digits:
            raise ServiceError("Telefon raqamini to'liq kiriting, masalan: +998 90 123 45 67")
        existing = await self.all()
        for wid, w in existing.items():
            if w.get("phone") == digits:
                raise Conflict(f"Bu raqam bilan yig'uvchi bor: {w.get('name')}.")
            if str(w.get("name", "")).strip().lower() == name.lower():
                raise Conflict("Bu ismli yig'uvchi bor. Familiyasini ham qo'shing.")
        wid = self.store.new_key("workers")
        rec = {"name": name, "phone": digits, "uid": "", "active": True, "created_at": now_str(),
               "created_by": str(actor_id)}
        await self.store.update("", {f"workers/{wid}": rec, f"worker_phones/{digits}": wid})
        uid = await self.store.get(f"phones/{digits}")  # odam botga raqamini allaqachon ulashgan bo'lsa
        if uid:
            await self.link(wid, str(uid))
            rec["uid"] = str(uid)
        await self._audit(actor_id, "worker_create", {"worker": name, "phone": digits})
        return wid, rec

    async def update(self, actor_id, wid: str, *, name=None, phone=None, active=None) -> dict:
        from .sessions import normalize_phone
        w = await self.get(wid)
        updates: dict = {}
        if name is not None:
            n = clean_text(name, 60)
            if not n or not is_valid_key(n):
                raise ServiceError("Ism noto'g'ri.")
            updates[f"workers/{wid}/name"] = n
        if phone is not None:
            digits = normalize_phone(phone)
            if not digits:
                raise ServiceError("Telefon raqami noto'g'ri.")
            if digits != w.get("phone"):
                other = await self.store.get(f"worker_phones/{digits}")
                if other and other != wid:
                    raise Conflict("Bu raqam boshqa yig'uvchiga biriktirilgan.")
                if w.get("phone"):
                    updates[f"worker_phones/{w['phone']}"] = None
                updates[f"worker_phones/{digits}"] = wid
                updates[f"workers/{wid}/phone"] = digits
        if isinstance(active, bool):
            updates[f"workers/{wid}/active"] = active
        if updates:
            await self.store.update("", updates)
            await self._audit(actor_id, "worker_update", {"worker_id": wid})
        return await self.get(wid)

    async def link(self, wid: str, uid: str) -> None:
        """Profilni Telegram foydalanuvchiga bog'laydi; rol berilmagan bo'lsa — «Yig'uvchi» bo'ladi."""
        await self.store.set(f"workers/{wid}/uid", str(uid))
        if await self.users.role(uid) == ROLE_MIJOZ:
            await self.store.update(f"users/{uid}", {"role": ROLE_YIGUVCHI, "role_updated_at": now_str(),
                                                    "role_updated_by": "worker_profile"})
            self.users.invalidate()

    async def link_by_phone(self, uid, digits: str) -> bool:
        wid = await self.store.get(f"worker_phones/{digits}")
        if not wid:
            return False
        w = await self.store.get(f"workers/{wid}")
        if not isinstance(w, dict) or (w.get("uid") and str(w["uid"]) != str(uid)):
            return False
        await self.link(str(wid), str(uid))
        return True

    async def ensure_for_user(self, actor_id, uid) -> str:
        """Admin foydalanuvchiga «Yig'uvchi» rolini bersa — profil avtomatik ochiladi."""
        found = await self.by_uid(uid)
        if found:
            return found[0]
        u = await self.users.get(str(uid)) or {}
        base = clean_text(u.get("name") or f"Yig'uvchi {uid}", 50)
        base = "".join(c for c in base if c not in ".$#[]/") or f"Yig'uvchi {uid}"
        names = {str(w.get("name", "")).lower() for w in (await self.all()).values()}
        name = base if base.lower() not in names else f"{base} {str(uid)[-4:]}"
        wid = self.store.new_key("workers")
        rec = {"name": name, "phone": u.get("phone", ""), "uid": str(uid), "active": True,
               "created_at": now_str(), "created_by": str(actor_id)}
        updates = {f"workers/{wid}": rec}
        if u.get("phone") and not await self.store.get(f"worker_phones/{u['phone']}"):
            updates[f"worker_phones/{u['phone']}"] = wid
        await self.store.update("", updates)
        return wid

    # ---------- tayinlash ----------
    async def assign(self, actor_id, order_id: str, wid: str, fee=None) -> dict:
        w = await self.get(wid)
        if w.get("active") is False:
            raise ServiceError("Bu yig'uvchi profili o'chirilgan.")
        fee_v = parse_number(fee, 0.0) if fee not in (None, "") else 0.0
        if fee_v is None or fee_v < 0 or fee_v > 100_000:
            raise ServiceError("Yetkazish haqi noto'g'ri.")
        order = await self.orders.get(order_id)
        prev = {}

        def tx(cur):
            if not isinstance(cur, dict):
                raise NotFound("Buyurtma topilmadi.")
            defect_open = bool((cur.get("defect") or {}).get("open"))
            if cur.get("status") not in ACTIVE_STATUSES and not defect_open:
                raise Conflict("Faqat faol yoki tugallanmagan buyurtmani yig'uvchiga yuborish mumkin.")
            if (cur.get("ret") or {}).get("status") == "pending":
                raise Conflict("Skladga qaytarish tasdiqlanishi kutilmoqda — avval tasdiqlang yoki rad eting.")
            prev["wid"] = cur.get("worker_id", "")
            ts = now_str()
            out = dict(cur, worker_id=wid, worker_name=w["name"], assigned_at=ts, assigned_by=str(actor_id),
                       wids={**(cur.get("wids") or {}), wid: True})
            if not defect_open:  # tugallanmaganda dostavka allaqachon yozilgan
                out["delivery_fee"] = money(fee_v)
            out.pop("returned", None)
            return out

        await run_tx(self.store, f"orders/{order_id}", tx)
        await self._audit(actor_id, "order_assign", {"order_id": order_id, "worker": w["name"],
                                                     "prev": prev.get("wid", "")})
        return dict(order, worker_id=wid, worker_name=w["name"], delivery_fee=money(fee_v), _worker=w,
                    _prev_worker=prev.get("wid", ""))

    async def unassign(self, actor_id, order_id: str) -> dict:
        def tx(cur):
            if not isinstance(cur, dict) or (cur.get("status") not in ACTIVE_STATUSES
                                             and not (cur.get("defect") or {}).get("open")):
                raise Conflict("Buyurtma yetkazilgan yoki bekor qilingan.")
            if (cur.get("ret") or {}).get("status") == "pending":
                raise Conflict("Skladga qaytarish tasdiqlanishi kutilmoqda.")
            out = dict(cur)
            for k in ("worker_id", "worker_name", "assigned_at", "assigned_by", "delivery_fee"):
                out.pop(k, None)
            return out

        res = await run_tx(self.store, f"orders/{order_id}", tx)
        await self._audit(actor_id, "order_unassign", {"order_id": order_id})
        return res

    async def release_user(self, uid) -> None:
        """Foydalanuvchi o'chirilishidan oldin: kassada pul yoki yig'uvchida buyurtma qolgan bo'lsa — to'xtatadi.
        Yig'uvchi profili faol emas qilinadi (tarix va kassa yozuvlari saqlanadi)."""
        uid = str(uid)
        if money(await self.store.get(f"cash/{staff_holder(uid)}") or 0) != 0:
            raise Conflict("Kassasida pul bor — avval topshirib/qabul qilib, hisobni 0 qiling.")
        found = await self.by_uid(uid)
        if not found:
            return
        wid, _ = found
        if money(await self.store.get(f"cash/{worker_holder(wid)}") or 0) != 0:
            raise Conflict("Yig'uvchi kassasida pul bor — avval pulni topshirtiring/hisobni 0 qiling.")
        active, _done = await self.orders_for(wid)
        if active:
            raise Conflict("Yig'uvchida buyurtma bor — avval ularni topshirtiring yoki skladga qaytaring.")
        await self.store.update(f"workers/{wid}", {"active": False, "uid": ""})

    async def orders_for(self, wid: str, days: int = 45) -> tuple[list, list]:
        """(faol — yetkazilishi kerak, oxirgi yetkazilganlar)."""
        from datetime import timedelta

        from ..utils import now, parse_datetime
        cutoff = (now() - timedelta(days=days)).replace(tzinfo=None)
        active, done = [], []
        for oid, o in (await self.orders.all()).items():
            mine_now = str(o.get("worker_id", "")) == wid
            if not mine_now and wid not in (o.get("wids") or {}):
                continue
            st = o.get("status", "")
            if mine_now and (st in ACTIVE_STATUSES or (o.get("defect") or {}).get("open")):
                active.append((oid, o))
            elif st in ACTIVE_STATUSES:
                continue  # skladga qaytgan / boshqa yig'uvchiga o'tgan
            elif st in DELIVERED_STATUSES or o.get("handover"):
                ref = parse_datetime(o.get("delivered_at"))
                if not ref or ref >= cutoff:
                    done.append((oid, o))
        active.sort(key=lambda kv: (kv[1].get("assigned_at", ""), kv[0]))
        done.sort(key=lambda kv: kv[1].get("delivered_at", ""), reverse=True)
        return active, done

    # ---------- rasmlar ----------
    async def save_upload(self, uid, file_id: str) -> str:
        key = self.store.new_key(f"uploads/{uid}")
        await self.store.set(f"uploads/{uid}/{key}", {"file_id": file_id, "at": int(time.time())})
        return key

    async def _resolve_uploads(self, uid, keys) -> list[str]:
        if keys in (None, ""):
            return []
        if not isinstance(keys, list) or len(keys) > MAX_PHOTOS:
            raise ServiceError(f"Ko'pi bilan {MAX_PHOTOS} ta rasm.")
        out = []
        for k in keys:
            k = str(k)
            rec = await self.store.get(f"uploads/{uid}/{k}") if is_valid_key(k) else None
            if not isinstance(rec, dict) or time.time() - (rec.get("at") or 0) > UPLOAD_TTL:
                raise ServiceError("Rasm topilmadi yoki eskirgan. Qayta yuklang.")
            out.append(rec["file_id"])
        return out

    async def cleanup_uploads(self) -> int:
        """Biriktirilmay qolgan eski yuklamalar (kalitlar) — Telegram'dagi rasm o'zi qoladi."""
        raw = await self.store.get("uploads") or {}
        cutoff = time.time() - UPLOAD_TTL
        old = {f"uploads/{uid}/{k}": None for uid, recs in (raw.items() if isinstance(raw, dict) else [])
               if isinstance(recs, dict) for k, v in recs.items()
               if not isinstance(v, dict) or (v.get("at") or 0) < cutoff}
        if old:
            await self.store.update("", old)
        return len(old)

    # ---------- topshirish va to'lov ----------
    async def handover(self, uid, order_id: str, *, correct: bool, amount, method: str, note: str = "",
                       photos=None, card_amount=None, cash_amount=None) -> dict:
        """Yig'uvchi: «Mebel mijozga topshirildi» + ostatka. Buyurtma «Biz yetkazib berdik» bo'ladi.

        method: «naqd» (Ha/Yo'q), «karta» yoki «aralash» — TZ v4 15.2B: kartaga + naqd alohida summalar.
        Qoldiqda o'zgarish bo'lsa (Yo'q yoki aralash jami ≠ kutilgan) — pul darhol yoziladi va buyurtma
        «Qoldiq summadagi o'zgarishlar» ga tekshirish uchun tushadi (TZ v4 16, A varianti).
        """
        wid, w = await self.require_self(uid)
        order = await self.orders.get(order_id)
        if str(order.get("worker_id", "")) != wid:
            raise NotFound("Bu buyurtma sizga biriktirilmagan.")
        self._guard_ret(order)
        if (order.get("defect") or {}).get("open"):
            return await self._complete_defect(uid, wid, w, order_id, order, correct=correct, amount=amount,
                                               method=method, note=note, photos=photos,
                                               card_amount=card_amount, cash_amount=cash_amount)
        if order.get("status") not in ACTIVE_STATUSES:
            raise Conflict("Bu buyurtma allaqachon topshirilgan yoki bekor qilingan.")
        expected = await self.remaining_uzs(order_id, order)
        pays, ok = await self._prepare_payments(uid, order, correct=correct, amount=amount, method=method, note=note,
                                                photos=photos, card_amount=card_amount, cash_amount=cash_amount,
                                                expected_uzs=expected)
        delivered = await self.orders.deliver(uid, order_id, driver=w["name"], price=order.get("delivery_fee") or 0)
        recs = [await self._record_payment(uid, wid, w, order_id, delivered, p, kind="handover") for p in pays]
        await self.store.update(f"orders/{order_id}", {
            "handover": {"at": recs[0]["ts"], "correct": ok, "pay_id": recs[0]["pay_id"],
                         "pay_ids": [r["pay_id"] for r in recs], "mixed": method == "aralash"},
            "review": self._review_rec(ok, uid, w, expected, pays, note, method),
            f"wids/{wid}": True})
        debt = await self.finance.recalc(order_client(order)) if order_client(order) else 0.0
        return self._handover_result(recs, pays, ok, expected, method, dict(delivered, debt=debt), w)

    async def _prepare_payments(self, uid, order: dict, *, correct, amount, method, note, photos, card_amount,
                                cash_amount, expected_uzs) -> tuple[list[dict], bool]:
        """Bitta (naqd/karta) yoki ikkita (aralash: karta + naqd) to'lov. Qaytaradi: (to'lovlar, qoldiq to'g'rimi)."""
        if method != "aralash":
            pay = await self._validate_payment(uid, order, correct=correct, amount=amount, method=method, note=note,
                                               photos=photos, expected_uzs=expected_uzs)
            return [pay], pay["correct"]
        card_m, cash_m = parse_number(card_amount), parse_number(cash_amount if cash_amount not in (None, "") else 0)
        if card_m is None or card_m <= 0:
            raise ServiceError("Kartaga tushgan summani kiriting (ming so'mda).")
        if cash_m is None or cash_m < 0:
            raise ServiceError("Naqd olingan summani kiriting (olinmagan bo'lsa 0).")
        if card_m + cash_m > MAX_MING:
            raise ServiceError(AMOUNT_TOO_BIG)
        total_uzs = int(round(card_m * 1000)) + int(round(cash_m * 1000))
        ok = not expected_uzs or total_uzs == int(expected_uzs)
        note = clean_text(note, 500)
        if not ok and not note:
            raise ServiceError(f"Jami {fmt_uzs(total_uzs)}, kutilgan qoldiq {fmt_uzs(expected_uzs)} — farq sababini izohga yozing.")
        # Har bir qism alohida tekshiriladi (kutilgan summa bilan solishtirmasdan — jami yuqorida tekshirildi)
        card = await self._validate_payment(uid, order, correct=True, amount=card_m, method="karta", note=note,
                                            photos=photos, expected_uzs=0)
        pays = [card]
        if cash_m > 0:
            pays.append(await self._validate_payment(uid, order, correct=True, amount=cash_m, method="naqd",
                                                     note=note, photos=None, expected_uzs=0))
        for p in pays:
            p.update(correct=ok, expected_uzs=int(expected_uzs or 0), mixed=True)
        return pays, ok

    @staticmethod
    def _review_rec(ok: bool, uid, w: dict, expected, pays: list[dict], note: str, method: str):
        """Qoldiqda o'zgarish bo'lsa — admin/omborchi tekshiruvi uchun yozuv (pul allaqachon yozilgan)."""
        if ok:
            return None
        return {"status": "pending", "expected_uzs": int(expected or 0),
                "received_uzs": sum(int(p["uzs"]) for p in pays),
                "card_uzs": sum(int(p["uzs"]) for p in pays if p["method"] == "karta"),
                "cash_uzs": sum(int(p["uzs"]) for p in pays if p["method"] == "naqd"),
                "method": method, "note": clean_text(note, 500), "worker_name": w["name"], "worker_uid": str(uid),
                "at": now_str()}

    @staticmethod
    def _handover_result(recs, pays, ok, expected, method, order, w) -> dict:
        first = recs[0]
        return {**first, "order": order, "worker": w, "correct": ok, "method": method,
                "uzs": sum(int(p["uzs"]) for p in pays), "amount": money(sum(p["amount"] for p in pays)),
                "card_uzs": sum(int(p["uzs"]) for p in pays if p["method"] == "karta"),
                "cash_uzs": sum(int(p["uzs"]) for p in pays if p["method"] == "naqd"),
                "expected_uzs": int(expected or 0), "photos": [f for p in pays for f in (p.get("photos") or [])],
                "pay_ids": [r["pay_id"] for r in recs]}

    @staticmethod
    def _guard_ret(order: dict) -> None:
        if (order.get("ret") or {}).get("status") == "pending":
            raise Conflict("Skladga qaytarish tasdiqlanishi kutilmoqda.")

    async def paid_for(self, order_id: str) -> float:
        return money(sum(p.get("amount") or 0 for p in await self.payments(order_id=order_id)))

    @staticmethod
    def expected_uzs(order: dict, rate: float) -> int | None:
        """Mijozdan olinadigan qoldiq so'mda: admin so'mda kiritgan bo'lsa shu, eski buyurtmada $ × kurs."""
        if order.get("collect_uzs") not in (None, ""):
            return int(round(float(order["collect_uzs"])))
        if order.get("collect") in (None, ""):
            return None
        return int(round(float(order["collect"]) * 1000))     # eski yozuv: «48 534» = 48 534 000 so'm (kurs ishtirok etmaydi)

    async def paid_uzs_for(self, order_id: str, rate: float) -> int:
        tot = 0
        for p in await self.payments(order_id=order_id):
            if p.get("uzs") is not None:
                tot += int(round(float(p["uzs"])))
            else:
                tot += int(round(money(p.get("amount") or 0) * 1000))      # eski yozuv: ming so'm
        return tot

    async def remaining_uzs(self, order_id: str, order: dict) -> int | None:
        """Mijozdan yana olinishi kerak (so'm): kutilgan qoldiq − barcha yig'uvchilar olgan pul."""
        rate = await self.finance.current_rate()
        exp = self.expected_uzs(order, rate)
        if exp is None:
            return None
        return max(0, exp - await self.paid_uzs_for(order_id, rate))

    async def remaining(self, order_id: str, order: dict) -> float | None:
        """Mijozdan yana olinishi kerak: kutilgan qoldiq − barcha yig'uvchilar olgan pul."""
        if order.get("collect") in (None, ""):
            return None
        return money(max(0.0, money(order["collect"]) - await self.paid_for(order_id)))

    # ---------- 3.4 kamchilik (tugallanmagan mebel) ----------
    async def report_defect(self, uid, order_id: str, *, amount, method: str, note: str = "", photos=None) -> dict:
        """Mebel mijozda, lekin kamchilik bor: qisman olingan pul yoziladi, buyurtma «Tugallanmagan» bo'ladi.

        Mebel mijozga yetkazilgan hisoblanadi (diller qarziga kiradi), olingan pul undan ayiriladi.
        Yig'uvchidan olinadi — admin/omborchi boshqa (yoki o'sha) yig'uvchiga qayta yuboradi.
        """
        wid, w = await self.require_self(uid)
        order = await self.orders.get(order_id)
        if str(order.get("worker_id", "")) != wid:
            raise NotFound("Bu buyurtma sizga biriktirilmagan.")
        self._guard_ret(order)
        defect_open = bool((order.get("defect") or {}).get("open"))
        if order.get("status") not in ACTIVE_STATUSES and not defect_open:
            raise Conflict("Bu buyurtma allaqachon topshirilgan yoki bekor qilingan.")
        if not clean_text(note, 500):
            raise ServiceError("Kamchilik nima ekanligini izohga yozing.")
        left = await self.remaining_uzs(order_id, order)
        pay = await self._validate_payment(uid, order, correct=False, amount=amount, method=method, note=note,
                                           photos=photos, expected_uzs=left)
        if left is not None and pay["uzs"] > left:
            raise ServiceError(f"Mijozdan olinadigan qoldiq {fmt_uzs(left)} — undan ko'p yozib bo'lmaydi.")
        if not defect_open:
            order = await self.orders.deliver(uid, order_id, driver=w["name"], price=order.get("delivery_fee") or 0)
        rec = await self._record_payment(uid, wid, w, order_id, order, pay, kind="defect")
        ts = rec["ts"]
        updates = {"defect": {"open": True, "note": pay["note"], "at": ts, "worker_id": wid, "worker_name": w["name"],
                              "history": [*((order.get("defect") or {}).get("history") or []),
                                          {"at": ts, "worker_name": w["name"], "note": pay["note"],
                                           "amount": pay["amount"]}]},
                   "worker_id": None, "worker_name": None, "assigned_at": None, "assigned_by": None,
                   f"wids/{wid}": True}  # topshirilganlar ro'yxatida qolishi va tahrirlay olishi uchun
        if not order.get("handover"):
            updates["handover"] = {"at": ts, "correct": False, "pay_id": rec["pay_id"], "defect": True}
        await self.store.update(f"orders/{order_id}", updates)
        debt = await self.finance.recalc(order_client(order)) if order_client(order) else 0.0
        left_after = await self.remaining_uzs(order_id, order)
        return {**rec, "order": dict(order, debt=debt), "worker": w, "left": left_after}

    async def _complete_defect(self, uid, wid, w, order_id, order, *, correct, amount, method, note, photos,
                               card_amount=None, cash_amount=None) -> dict:
        left = await self.remaining_uzs(order_id, order)
        pays, ok = await self._prepare_payments(uid, order, correct=correct, amount=amount, method=method, note=note,
                                                photos=photos, card_amount=card_amount, cash_amount=cash_amount,
                                                expected_uzs=left)
        recs = [await self._record_payment(uid, wid, w, order_id, order, p, kind="completion") for p in pays]
        defect = dict(order.get("defect") or {})
        defect.update(open=False, closed_at=recs[0]["ts"], closed_by=w["name"])
        await self.store.update(f"orders/{order_id}", {
            "defect": defect,
            "handover": {"at": recs[0]["ts"], "correct": ok, "pay_id": recs[0]["pay_id"],
                         "pay_ids": [r["pay_id"] for r in recs], "mixed": method == "aralash"},
            "review": self._review_rec(ok, uid, w, left, pays, note, method)})
        debt = await self.finance.recalc(order_client(order)) if order_client(order) else 0.0
        return self._handover_result(recs, pays, ok, left, method, dict(order, debt=debt), w)

    # ---------- TZ v4 16: «Qoldiq summadagi o'zgarishlar» — tekshiruv ----------
    async def resolve_review(self, actor_id, actor_name: str, order_id: str, approve: bool, reason: str = "") -> dict:
        """Pul topshirishda allaqachon yozilgan. Tasdiqlash = «tekshirildi»; rad etish — sabab yig'uvchiga boradi,
        u summani «✏️ Tahrirlash» orqali to'g'rilaydi."""
        reason = clean_text(reason, 300)
        if not approve and not reason:
            raise ServiceError("Rad etish sababini yozing — yig'uvchiga yuboriladi.")

        def tx(cur):
            if not isinstance(cur, dict):
                raise NotFound("Buyurtma topilmadi.")
            rv = dict(cur.get("review") or {})
            if rv.get("status") != "pending":
                raise Conflict("Bu o'zgarish allaqachon ko'rib chiqilgan.")
            rv.update(status="approved" if approve else "rejected", resolved_by=str(actor_id),
                      resolved_name=actor_name, resolved_at=now_str())
            if reason:
                rv["reason"] = reason
            return dict(cur, review=rv)

        res = await run_tx(self.store, f"orders/{order_id}", tx)
        await self._audit(actor_id, "review_resolve", {"order_id": order_id, "approve": approve})
        return {**res["review"], "order_id": order_id, "order": res}

    # ---------- 3.1 skladga qaytarish ----------
    async def request_return(self, uid, order_id: str, *, expense_yes, expense=None, note: str = "") -> dict:
        wid, w = await self.require_self(uid)
        order = await self.orders.get(order_id)
        if str(order.get("worker_id", "")) != wid:
            raise NotFound("Bu buyurtma sizga biriktirilmagan.")
        self._guard_ret(order)
        if order.get("status") not in ACTIVE_STATUSES:
            raise Conflict("Topshirilgan buyurtmani skladga qaytarib bo'lmaydi.")
        if not isinstance(expense_yes, bool):
            raise ServiceError("Xarajat bo'ldimi — «Ha» yoki «Yo'q» ni tanlang.")
        note = clean_text(note, 500)
        exp = 0.0
        if expense_yes:
            exp = parse_number(expense)
            if exp is None or exp <= 0 or exp > 100_000:
                raise ServiceError("Xarajat summasini kiriting.")
            exp = money(exp)
            if not note:
                raise ServiceError("Sababini yozing: nima uchun qaytdi, qanday xarajat chiqdi.")
        ret = {"status": "pending", "worker_id": wid, "worker_name": w["name"], "worker_uid": str(uid),
               "expense": exp, "note": note, "at": now_str()}
        await self.store.update(f"orders/{order_id}", {"ret": ret})
        await self._audit(uid, "return_request", {"order_id": order_id, "expense": exp})
        return {**ret, "order_id": order_id, "order": order}

    async def resolve_return(self, actor_id, actor_name: str, order_id: str, approve: bool) -> dict:
        snap: dict = {}

        def tx(cur):
            if not isinstance(cur, dict):
                raise NotFound("Buyurtma topilmadi.")
            ret = dict(cur.get("ret") or {})
            if ret.get("status") != "pending":
                raise Conflict("Bu so'rov allaqachon ko'rib chiqilgan.")
            snap.update(ret)
            ret.update(status="approved" if approve else "rejected", resolved_by=str(actor_id),
                       resolved_name=actor_name, resolved_at=now_str())
            out = dict(cur, ret=ret)
            if approve:
                for k in ("worker_id", "worker_name", "assigned_at", "assigned_by", "delivery_fee"):
                    out.pop(k, None)
                out.update(returned=True, returned_at=ret["resolved_at"])
            return out

        res = await run_tx(self.store, f"orders/{order_id}", tx)
        exp = money(snap.get("expense") or 0)
        if approve and exp > 0:
            ts = res["ret"]["resolved_at"]
            label = f"{res.get('product_id', '')}" + (f", №{res['serial']}" if res.get("serial") else "")
            # Xarajatni sex ko'taradi: yig'uvchi o'z qo'lidagi puldan to'lagan — qarzidan ayiriladi
            await self._cash_add(worker_holder(snap["worker_id"]), -int(round(exp * 1000)), {
                "kind": "expense", "order_id": order_id,
                "text": f"{human_date(ts)}: skladga qaytarish xarajati {fmt_uzs(exp * 1000)} fabrika hisobidan ({label})"})
            await self.store.push("expenses", {"order_id": order_id, "worker_id": snap["worker_id"],
                                               "worker_name": snap.get("worker_name", ""), "amount": exp,
                                               "note": snap.get("note", ""), "approved_by": actor_name, "ts": ts,
                                               "month": month_key(), "client": order_client(res)})
        await self._audit(actor_id, "return_resolve", {"order_id": order_id, "approve": approve})
        return {**res["ret"], "order_id": order_id, "order": res}

    # ---------- 3.2 topshirgandan keyin tahrir ----------
    async def request_edit(self, uid, pay_id: str, *, amount, note: str = "") -> dict:
        wid, w = await self.require_self(uid)
        p = await self.payment(pay_id)
        if p.get("worker_id") != wid:
            raise NotFound("To'lov topilmadi.")
        order = await self.orders.get(p["order_id"])
        if order.get("status") == ST_SETTLED:
            raise Conflict("Bu buyurtma bo'yicha hisob-kitob yopilgan — o'zgartirish uchun admin bilan bog'laning.")
        if (p.get("edit_req") or {}).get("status") == "pending":
            raise Conflict("Oldingi o'zgartirish hali tasdiqlanmagan.")
        new = parse_number(amount)
        if new is not None and new > MAX_MING:
            raise ServiceError(AMOUNT_TOO_BIG)
        if new is None or new < 0:
            raise ServiceError("Olingan summani kiriting (0 yoki undan katta).")
        uzs_mode = p.get("uzs") is not None      # so'mda olingan to'lov: summa «ming so'm», kurs — o'sha to'lovniki
        new_uzs = old_uzs = rate = None
        if uzs_mode:
            rate = float(p.get("rate") or await self.finance.current_rate())
            old_uzs, new_uzs = int(round(float(p["uzs"]))), int(round(new * 1000))
            if new_uzs == old_uzs:
                raise ServiceError("Summa o'zgarmagan.")
            new = to_usd(new, rate)
        new = money(new)
        if not uzs_mode and new == money(p.get("amount") or 0):
            raise ServiceError("Summa o'zgarmagan.")
        note = clean_text(note, 300)
        if not note:
            raise ServiceError("Nima uchun o'zgartirayotganingizni yozing.")
        req = {"status": "pending", "old_amount": money(p.get("amount") or 0), "new_amount": new, "note": note,
               "at": now_str(), "by": str(uid), "worker_name": w["name"]}
        if uzs_mode:
            req.update(old_uzs=old_uzs, new_uzs=new_uzs, rate=rate)
        await self.store.set(f"wpay/{pay_id}/edit_req", req)
        return {**req, "pay_id": pay_id, "payment": p, "order": order}

    async def resolve_edit(self, actor_id, actor_name: str, pay_id: str, approve: bool, reason: str = "") -> dict:
        if not is_valid_key(pay_id):
            raise NotFound("To'lov topilmadi.")
        if approve:   # tuzatish kassani minusga tushirsa (pul allaqachon topshirib yuborilgan) — avval topshirishni tuzatish kerak
            cur = await self.store.get(f"wpay/{pay_id}")
            rq = (cur or {}).get("edit_req") or {} if isinstance(cur, dict) else {}
            if rq.get("status") == "pending" and cur.get("method") == "naqd" and cur.get("worker_id"):
                d_uzs = (int(rq["new_uzs"]) - int(rq["old_uzs"]) if rq.get("new_uzs") is not None
                         else int(round((money(rq.get("new_amount")) - money(rq.get("old_amount"))) * 1000)))
                bal = await self.balance(worker_holder(cur["worker_id"]))
                if d_uzs < 0 and bal + d_uzs < 0:
                    raise Conflict(f"Yig'uvchi kassasida {fmt_uzs(bal)} bor, tuzatish uni {fmt_uzs(-d_uzs)} ga kamaytiradi — "
                                   "kassa minusga tushadi. Pul allaqachon topshirib yuborilgan: avval «Topshirishni tuzatish» "
                                   "orqali topshirilgan summani to'g'rilang, so'ng buni tasdiqlang.")
        snap: dict = {}

        def tx(cur):
            if not isinstance(cur, dict):
                raise NotFound("To'lov topilmadi.")
            req = dict(cur.get("edit_req") or {})
            if req.get("status") != "pending":
                raise Conflict("Bu so'rov allaqachon ko'rib chiqilgan.")
            snap.update(cur)
            req.update(status="approved" if approve else "rejected", resolved_by=str(actor_id),
                       resolved_name=actor_name, resolved_at=now_str())
            if not approve and clean_text(reason, 300):
                req["reject_reason"] = clean_text(reason, 300)
            out = dict(cur, edit_req=req)
            if approve:
                out["amount"] = req["new_amount"]
                if req.get("new_uzs") is not None:
                    out["uzs"] = req["new_uzs"]
                # Audit: kim, qachon, qaysi qiymatdan qaysi qiymatga
                out["history"] = [*(cur.get("history") or []),
                                  {"field": "amount", "from": req["old_amount"], "to": req["new_amount"],
                                   "from_uzs": req.get("old_uzs"), "to_uzs": req.get("new_uzs"),
                                   "by": req.get("worker_name", ""), "requested_at": req.get("at", ""),
                                   "approved_by": actor_name, "approved_at": req["resolved_at"], "note": req.get("note", "")}]
            return out

        res = await run_tx(self.store, f"wpay/{pay_id}", tx)
        if approve:
            old, new = money(snap["edit_req"]["old_amount"]), money(snap["edit_req"]["new_amount"])
            delta = money(new - old)
            client = snap.get("client", "")
            req = snap["edit_req"]
            fx = None
            if req.get("new_uzs") is not None:
                fx = {"uzs": int(req["new_uzs"]) - int(req["old_uzs"]), "rate": req["rate"], "usd": delta}
            if delta and client and is_valid_key(client):
                await self.finance.adjust_order_payment(actor_id, client, snap["order_id"], delta, fx=fx,
                                                        note=f"Yig'uvchi tahriri: {fmt_usd(old)} → {fmt_usd(new)}")
            if delta and snap.get("method") == "naqd":
                if req.get("new_uzs") is not None:
                    d_uzs, o_uzs, n_uzs = int(req["new_uzs"]) - int(req["old_uzs"]), int(req["old_uzs"]), int(req["new_uzs"])
                else:      # eski (so'mi yozilmagan) to'lov: summa ming so'm deb olinadi
                    o_uzs, n_uzs = int(round(old * 1000)), int(round(new * 1000))
                    d_uzs = n_uzs - o_uzs
                await self._cash_add(worker_holder(snap["worker_id"]), d_uzs, {
                    "kind": "edit", "order_id": snap["order_id"], "pay_id": pay_id,
                    "text": f"{human_date(res['edit_req']['resolved_at'])}: olingan summa tuzatildi "
                            f"{fmt_uzs(o_uzs)} → {fmt_uzs(n_uzs)} ({snap.get('product_id', '')})"})
        await self._audit(actor_id, "pay_edit_resolve", {"pay_id": pay_id, "approve": approve})
        return res

    async def approvals(self) -> dict:
        """Admin/omborchi tasdiqlashi kerak bo'lganlar: skladga qaytish va to'lov tahrirlari."""
        returns, defects, returned, reviews = [], [], [], []
        for oid, o in (await self.orders.all()).items():
            if (o.get("review") or {}).get("status") == "pending":
                reviews.append({"order_id": oid, "serial": o.get("serial", ""), "product_id": o.get("product_id", ""),
                                "variant": o.get("variant", ""), "client": order_client(o), **o["review"]})
            if (o.get("ret") or {}).get("status") == "pending":
                returns.append({"order_id": oid, "serial": o.get("serial", ""), "product_id": o.get("product_id", ""),
                                "variant": o.get("variant", ""), "client": order_client(o), **o["ret"]})
            if (o.get("defect") or {}).get("open"):
                defects.append(oid)
            if o.get("returned") and o.get("status") in ACTIVE_STATUSES and not o.get("worker_id"):
                returned.append(oid)
        edits = [{"pay_id": k, "order_id": v.get("order_id"), "serial": v.get("serial", ""),
                  "product_id": v.get("product_id", ""), "client": v.get("client", ""), "method": v.get("method"),
                  **v["edit_req"],
                  "old_uzs": v["edit_req"].get("old_uzs") if v["edit_req"].get("old_uzs") is not None
                  else int(round(float(v["edit_req"].get("old_amount") or 0) * 1000)),
                  "new_uzs": v["edit_req"].get("new_uzs") if v["edit_req"].get("new_uzs") is not None
                  else int(round(float(v["edit_req"].get("new_amount") or 0) * 1000))}
                 for k, v in iter_records(await self.store.get("wpay") or {})
                 if (v.get("edit_req") or {}).get("status") == "pending"]
        return {"returns": returns, "edits": edits, "reviews": reviews, "defect_count": len(defects),
                "returned_count": len(returned)}

    async def _validate_payment(self, uid, order: dict, *, correct, amount, method, note, photos,
                                extra: bool = False, expected_uzs=...) -> dict:
        """`amount` — mijozdan olingan pul, «ming so'm» (48 534 = 48 534 000 so'm). Joriy kurs bilan $ ga o'giriladi."""
        if not isinstance(correct, bool):
            raise ServiceError("Qoldiq summa to'g'ri olindimi — «Ha» yoki «Yo'q» ni tanlang.")
        if method not in METHODS:
            raise ServiceError("To'lov turi: naqd yoki karta.")
        ming = parse_number(amount)
        if ming is not None and ming > MAX_MING:
            raise ServiceError(AMOUNT_TOO_BIG)
        if ming is None or ming < 0:
            raise ServiceError("Olingan summani kiriting (0 yoki undan katta, ming so'mda).")
        if extra and ming <= 0:
            raise ServiceError("Summa 0 dan katta bo'lishi kerak.")
        note = clean_text(note, 500)
        rate = await self.finance.current_rate()
        uzs = int(round(ming * 1000))
        usd = to_usd(ming, rate) if ming > 0 else 0.0
        if expected_uzs is ...:
            expected_uzs = self.expected_uzs(order, rate)
        expected_uzs = int(expected_uzs or 0)
        if not correct and not note:
            raise ServiceError("Nima uchun farq borligini izohga yozing.")
        if correct and expected_uzs and uzs != expected_uzs:
            # TZ 15.1: «Qoldiq to'g'ri olindi» — summa qulflangan, faqat kutilgan qoldiq yoziladi
            raise ServiceError(f"«To'g'ri olindi» tanlanganda summa {fmt_uzs(expected_uzs)} bo'ladi va o'zgarmaydi. "
                               "Boshqa summa olingan bo'lsa — «Yo'q» (qoldiqda o'zgarish bo'ldi) ni tanlang.")
        files = await self._resolve_uploads(uid, photos)
        if method == "karta" and uzs > 0 and not files:
            raise ServiceError("Karta orqali to'lov uchun kamida 1 ta skrinshot yuklang.")
        return {"correct": correct, "amount": usd, "uzs": uzs, "rate": rate, "method": method, "note": note,
                "photos": files, "expected": to_usd(expected_uzs / 1000, rate) if expected_uzs else 0.0,
                "expected_uzs": expected_uzs}

    async def _record_payment(self, uid, wid: str, w: dict, order_id: str, order: dict, pay: dict, *,
                              kind: str) -> dict:
        ts = now_str()
        client = order_client(order)
        pid = self.store.new_key("wpay")
        pay = {k: v for k, v in pay.items() if k != "kind_note"}
        rec = {"pay_id": pid, "order_id": order_id, "client": client, "serial": order.get("serial", ""),
               "product_id": order.get("product_id", ""), "variant": order.get("variant", ""),
               "worker_id": wid, "worker_name": w["name"], "kind": kind, "ts": ts, "by": str(uid),
               "month": month_key(), **pay}
        await self.store.set(f"wpay/{pid}", rec)
        amt = pay["amount"]
        if amt > 0 and client and is_valid_key(client):
            label = "naqd" if pay["method"] == "naqd" else "karta"
            await self.finance.partial_payment(uid, client, amt, order_id=order_id,
                                               fx={"uzs": pay["uzs"], "rate": pay["rate"], "usd": amt},
                                               note=f"Mijozdan ostatka ({label}) — {w['name']}"
                                                    + (f". {pay['note']}" if pay["note"] else ""))
        if amt > 0 and pay["method"] == "naqd":
            await self._cash_add(worker_holder(wid), pay["uzs"], {
                "kind": "collect", "order_id": order_id, "pay_id": pid, "serial": order.get("serial", ""),
                "text": f"{human_date(ts)}: mijozdan {fmt_uzs(pay['uzs'])} naqd olindi ({order.get('product_id', '')}"
                        + (f", №{order['serial']}" if order.get("serial") else "") + ")"})
        return rec

    async def payments(self, *, wid: str | None = None, order_id: str | None = None) -> list[dict]:
        rows = [dict(v, id=k) for k, v in iter_records(await self.store.get("wpay") or {})
                if (not wid or v.get("worker_id") == wid) and (not order_id or v.get("order_id") == order_id)]
        rows.sort(key=lambda r: r.get("ts", ""), reverse=True)
        return rows

    async def payment(self, pid: str) -> dict:
        if not is_valid_key(pid):
            raise NotFound("To'lov topilmadi.")
        rec = await self.store.get(f"wpay/{pid}")
        if not isinstance(rec, dict):
            raise NotFound("To'lov topilmadi.")
        return rec

    # ---------- kassa ----------
    # Kassa so'mda yuritiladi (`cash_uzs`, `cash_log_uzs`). Eski dollarlik `cash`/`cash_log` zaxira sifatida qoladi.
    async def balance(self, holder: str) -> int:
        return int(round(float(await self.store.get(f"cash_uzs/{holder}") or 0)))

    async def log(self, holder: str, limit: int = 200) -> list[dict]:
        rows = [dict(v, id=k) for k, v in iter_records(await self.store.get(f"cash_log_uzs/{holder}") or {})]
        rows.sort(key=lambda r: r.get("ts", ""), reverse=True)
        return rows[:limit]

    async def _cash_add(self, holder: str, delta_uzs, entry: dict) -> int:
        d = int(round(float(delta_uzs)))
        new = await self.store.transaction(f"cash_uzs/{holder}", lambda cur: int(round(float(cur or 0))) + d)
        await self.store.push(f"cash_log_uzs/{holder}", {**entry, "amount": d, "ts": now_str(), "balance": int(new)})
        return int(new)

    # ---------- yetkazilgan buyurtmani tarixdan butunlay o'chirish (faqat admin) ----------
    async def purge_order(self, actor_id, order_id: str) -> dict:
        """Yetkazilgan/bekor qilingan buyurtmani butunlay o'chiradi: diller hisobidagi to'lovlari, yig'uvchi to'lovlari
        (naqdi yig'uvchi kassasidan ayiriladi). Hisob-kitob qilingan (yopilgan) buyurtma o'chirilmaydi."""
        order = await self.orders.get(order_id)
        if order.get("status") not in DELIVERED_STATUSES and order.get("status") != ST_CANCELLED:
            raise ServiceError("Faqat yetkazilgan yoki bekor qilingan buyurtmani o'chirib bo'ladi.")
        client = order_client(order)
        hist_path = f"accounting_history/{client}"
        hist = [(k, h) for k, h in iter_records(await self.store.get(hist_path) or {}) if h.get("order_id") == order_id] \
            if client and is_valid_key(client) else []
        if order.get("status") == ST_SETTLED or any(h.get("accounting_type") != "qisman" or h.get("settled") for _, h in hist):
            raise ServiceError("Hisob-kitob qilingan buyurtmani o'chirib bo'lmaydi.")
        pays = await self.payments(order_id=order_id)
        reversed_uzs = 0
        for p in pays:
            if p.get("method") == "naqd" and p.get("worker_id"):
                u = int(round(float(p["uzs"]))) if p.get("uzs") is not None else int(round(float(p.get("amount") or 0) * 1000))
                if u:
                    await self._cash_add(worker_holder(p["worker_id"]), -u, {
                        "kind": "order_deleted", "order_id": order_id,
                        "text": f"{human_date(now_str())}: buyurtma o'chirildi, {fmt_uzs(u)} kassadan ayirildi ({order.get('product_id', '')}"
                                + (f", №{order['serial']}" if order.get("serial") else "") + ")"})
                    reversed_uzs += u
            await self.store.delete(f"wpay/{p['id']}")
        for k, _ in hist:
            await self.store.delete(f"{hist_path}/{k}")
        if client and is_valid_key(client):
            for k, t in iter_records(await self.store.get(f"transactions/clients/{client}") or {}):
                if f": {order_id}" in str(t.get("note", "")):
                    await self.store.delete(f"transactions/clients/{client}/{k}")
        await self.store.delete(f"orders/{order_id}")
        await self._audit(actor_id, "order_purge", {"order_id": order_id, "client": client, "serial": order.get("serial", ""),
                                                    "product_id": order.get("product_id", ""), "status": order.get("status", ""),
                                                    "cash_reversed_uzs": reversed_uzs, "payments": len(pays)})
        if client and is_valid_key(client):
            await self.finance.recalc(client)
        return {"deleted": order_id, "cash_reversed_uzs": reversed_uzs}

    # ---------- eski dollarlik kassani so'mga o'tkazish (admin tasdig'i bilan; zaxira `cash`/`cash_log` saqlanadi) ----------
    async def _legacy_cash_entries(self, holder: str) -> list[dict]:
        pays = {k: v for k, v in iter_records(await self.store.get("wpay") or {})}
        rows = [dict(v, id=k) for k, v in iter_records(await self.store.get(f"cash_log/{holder}") or {})]
        rows.sort(key=lambda r: r.get("ts", ""))
        out = []
        for r in rows:
            if r.get("kind") == "fx_fix":
                continue            # buzilgan kurs bo'yicha tuzatish — hisoblanmaydi
            pay = pays.get(r.get("pay_id", "")) or {}
            if r.get("kind") == "collect" and pay.get("uzs") is not None:
                u = int(round(float(pay["uzs"])))
            else:
                u = int(round(float(r.get("amount") or 0) * 1000))
            out.append(dict(r, uzs_amount=u))
        return out

    async def cash_migration_preview(self) -> list[dict]:
        holders = set((await self.store.get("cash") or {}).keys()) | set((await self.store.get("cash_log") or {}).keys())
        done = await self.store.get("cash_migrated") or {}
        workers = await self.all()
        res = []
        for holder in sorted(holders):
            ents = await self._legacy_cash_entries(holder)
            if holder.startswith("w_"):
                name = (workers.get(holder[2:]) or {}).get("name", holder)
            else:
                name = ((await self.users.get(holder[2:])) or {}).get("name") or holder
            res.append({"holder": holder, "name": name, "old_usd": money((await self.store.get(f"cash/{holder}")) or 0),
                        "new_uzs": sum(e["uzs_amount"] for e in ents), "entries": len(ents), "done": bool(done.get(holder))})
        return res

    async def cash_migration_apply(self, actor_id, holders) -> dict:
        n = 0
        for holder in holders or []:
            if not isinstance(holder, str) or not holder.startswith(("w_", "u_")) or not is_valid_key(holder):
                continue
            if (await self.store.get(f"cash_migrated/{holder}")):
                continue
            ents = await self._legacy_cash_entries(holder)
            add = sum(e["uzs_amount"] for e in ents)
            base = await self.balance(holder)
            run = 0
            for e in ents:
                run += e["uzs_amount"]
                await self.store.push(f"cash_log_uzs/{holder}", {
                    "kind": e.get("kind", ""), "text": e.get("text", ""), "ts": e.get("ts", ""), "amount": e["uzs_amount"],
                    "balance": run, "migrated": True, "order_id": e.get("order_id", "")})
            await self.store.set(f"cash_uzs/{holder}", base + add)
            await self.store.set(f"cash_migrated/{holder}", {"at": now_str(), "by": str(actor_id), "added": add})
            n += 1
        await self._audit(actor_id, "cash_to_uzs", {"holders": n})
        return {"migrated": n}

    # ---------- eski «ming so'm $ deb yozilgan» to'lovlarni so'mga o'tkazish (faqat admin tasdig'i bilan) ----------
    async def legacy_payments(self) -> list[dict]:
        """So'm maydoni yo'q (eski) yig'uvchi to'lovlari — admin qaysilari ming so'm bo'lganini belgilaydi."""
        rows = [{"pay_id": p["id"], "order_id": p.get("order_id", ""), "client": p.get("client", ""),
                 "serial": p.get("serial", ""), "product_id": p.get("product_id", ""), "worker_name": p.get("worker_name", ""),
                 "ts": p.get("ts", ""), "amount": money(p.get("amount") or 0), "method": p.get("method", "")}
                for p in await self.payments() if p.get("uzs") is None and (p.get("amount") or 0) > 0]
        rows.sort(key=lambda r: r["ts"])
        return rows

    async def migrate_legacy(self, actor_id, pay_ids, rate=None) -> dict:
        """Tanlangan to'lovlarda `amount` aslida ming so'm edi: so'mga (×1000) o'tkazib, berilgan kurs bilan $ ga o'giradi.
        Asl qiymat `orig_amount` da saqlanadi (qaytarish mumkin). Diller hisobi va naqd kassa ham to'g'rilanadi."""
        r = parse_number(rate) if rate not in (None, "") else LEGACY_RATE
        if r is None or not (MIN_RATE <= r <= MAX_RATE):
            raise ServiceError("Kurs noto'g'ri.")
        done, skipped = 0, []
        for pid in pay_ids or []:
            p = await self.store.get(f"wpay/{pid}") if is_valid_key(str(pid)) else None
            if not isinstance(p, dict) or p.get("uzs") is not None or not (p.get("amount") or 0) > 0:
                skipped.append(str(pid))
                continue
            old = money(p["amount"])
            usd = to_usd(old, r)
            uzs = int(round(old * 1000))
            await self.store.update(f"wpay/{pid}", {"orig_amount": old, "amount": usd, "uzs": uzs, "rate": r, "migrated": True})
            client, oid = p.get("client", ""), p.get("order_id", "")
            if client and is_valid_key(client):
                hist = await self.store.get(f"accounting_history/{client}") or {}
                for hid, h in iter_records(hist):
                    if (h.get("order_id") == oid and h.get("accounting_type") == "qisman" and not h.get("cur")
                            and not h.get("settled") and money(h.get("partial_payment") or 0) == old):
                        await self.store.update(f"accounting_history/{client}/{hid}", {
                            "orig_partial": old, "partial_payment": usd, "cur": "uzs", "uzs": uzs, "rate": r, "migrated": True})
                        break
            order = await self.store.get(f"orders/{oid}") if oid else None
            if isinstance(order, dict) and order.get("collect") not in (None, "") and order.get("collect_uzs") is None:
                await self.store.update(f"orders/{oid}", {"orig_collect": order["collect"], "collect_uzs": int(round(money(order["collect"]) * 1000)),
                                                          "collect": to_usd(order["collect"], r)})
            done += 1
        await self._audit(actor_id, "legacy_to_uzs", {"count": done, "rate": r})
        return {"migrated": done, "skipped": skipped}

    async def transfers(self, *, status: str | None = None) -> list[dict]:
        rows = [dict(v, id=k) for k, v in iter_records(await self.store.get("cash_transfers") or {})
                if not status or v.get("status") == status]
        for r in rows:      # eski (dollarlik) so'rovlar: summa ming so'm deb olinadi
            if r.get("unit") != "uzs":
                r["amount"] = int(round(float(r.get("amount") or 0) * 1000))
                r["unit"] = "uzs"
        rows.sort(key=lambda r: r.get("ts", ""), reverse=True)
        return rows

    async def request_transfer(self, *, holder: str, from_name: str, from_kind: str, from_uid, to_role: str,
                               amount) -> dict:
        if to_role not in TO_ROLES or (from_kind == "omborchi" and to_role != ROLE_ADMIN):
            raise ServiceError("Kimga topshirishni tanlang.")
        bal = await self.balance(holder)
        ming = parse_number(amount) if amount not in (None, "") else bal / 1000      # summa «ming so'm»da
        if ming is None or ming <= 0:
            raise ServiceError("Topshiriladigan summa 0 dan katta bo'lishi kerak.")
        amt = int(round(ming * 1000))
        if amt > bal:
            raise ServiceError(f"Kassangizda {fmt_uzs(bal)} bor — undan ko'p topshirib bo'lmaydi.")
        if any(t.get("from_holder") == holder for t in await self.transfers(status="pending")):
            raise Conflict("Oldingi topshirish hali tasdiqlanmagan. Tasdiqlanishini kuting.")
        tid = self.store.new_key("cash_transfers")
        rec = {"transfer_id": tid, "from_holder": holder, "from_name": from_name, "from_kind": from_kind,
               "from_uid": str(from_uid), "to_role": to_role, "amount": amt, "unit": "uzs", "status": "pending", "ts": now_str()}
        await self.store.set(f"cash_transfers/{tid}", rec)
        return rec

    async def resolve_transfer(self, actor_id, actor_role: str, actor_name: str, tid: str, approve: bool) -> dict:
        if not is_valid_key(tid):
            raise NotFound("So'rov topilmadi.")
        cur = await self.store.get(f"cash_transfers/{tid}")
        if approve and isinstance(cur, dict) and cur.get("status") == "pending" \
                and await self.balance(cur.get("from_holder", "")) <= 0:
            raise Conflict("Topshiruvchining kassasida pul qolmagan — so'rovni rad eting.")
        snapshot = {}

        def tx(cur):
            if not isinstance(cur, dict):
                raise NotFound("So'rov topilmadi.")
            if cur.get("status") != "pending":
                raise Conflict("Bu so'rov allaqachon ko'rib chiqilgan.")
            if actor_role != ROLE_ADMIN and cur.get("to_role") != actor_role:
                raise ServiceError("Bu pul sizga topshirilmagan.")
            if str(cur.get("from_uid")) == str(actor_id):
                raise ServiceError("O'z topshirishingizni o'zingiz tasdiqlay olmaysiz.")
            snapshot.update(cur)
            return dict(cur, status="approved" if approve else "rejected", resolved_by=str(actor_id),
                        resolved_name=actor_name, resolved_role=actor_role, resolved_at=now_str())

        res = await run_tx(self.store, f"cash_transfers/{tid}", tx)
        if not approve:
            return res
        # Tasdiqlashgacha kassa o'zgargan bo'lishi mumkin — mavjudidan ko'p yechilmaydi
        snap_amt = int(snapshot["amount"]) if snapshot.get("unit") == "uzs" else int(round(float(snapshot["amount"]) * 1000))
        amt = min(snap_amt, await self.balance(snapshot["from_holder"]))
        who = TO_ROLES.get(actor_role, "adminga")
        kind_label = "mebel yig'uvchi" if snapshot.get("from_kind") == "worker" else "omborchi"
        text = f"{human_date(res['resolved_at'])}, {kind_label} {snapshot['from_name']} {who} {fmt_uzs(amt)} topshirdi"
        if actor_role == ROLE_OMBORCHI:
            text += f" ({actor_name})"
        await self._cash_add(snapshot["from_holder"], -amt, {"kind": "transfer_out", "transfer_id": tid, "text": text})
        if actor_role == ROLE_OMBORCHI:
            await self._cash_add(staff_holder(actor_id), amt, {
                "kind": "transfer_in", "transfer_id": tid,
                "text": f"{human_date(res['resolved_at'])}: {snapshot['from_name']} dan {fmt_uzs(amt)} qabul qilindi"})
        await self.store.push("cash_journal", {"transfer_id": tid, "text": text, "amount": amt,
                                               "ts": res["resolved_at"]})
        return dict(res, amount=amt, text=text)

    async def fix_transfer(self, actor_id, actor_name: str, tid: str, new_amount) -> dict:
        """Admin: tasdiqlangan topshirishning noto'g'ri summasini to'g'rilaydi (kamaytirish yoki qayta oshirish).
        Kamaytirilsa topshiruvchi kassasi o'sha farqqa ko'payadi, qabul qilgan omborchiniki kamayadi (oshirilsa — teskarisi); tarix saqlanadi.
        Haqiqatda yechilgan/qo'shilgan summa kassa jurnalidan olinadi (tasdiq paytida kassa yetmay kamroq yechilgan bo'lishi mumkin)."""
        if not is_valid_key(tid):
            raise NotFound("Topshirish topilmadi.")
        rec = await self.store.get(f"cash_transfers/{tid}")
        if not isinstance(rec, dict) or rec.get("status") != "approved":
            raise NotFound("Tasdiqlangan topshirish topilmadi.")
        ming = parse_number(new_amount)
        if ming is None or ming < 0:
            raise ServiceError("To'g'ri summani kiriting (ming so'mda; 0 — topshirish umuman bo'lmagan).")
        if ming > MAX_MING:
            raise ServiceError(AMOUNT_TOO_BIG)
        new = int(round(ming * 1000))
        out_log = [(k, v) for k, v in iter_records(await self.store.get(f"cash_log_uzs/{rec['from_holder']}") or {})
                   if v.get("transfer_id") == tid and v.get("kind") in ("transfer_out", "transfer_fix")]
        if not any(v.get("kind") == "transfer_out" for _, v in out_log):
            raise ServiceError("Bu topshirishning kassa yozuvi topilmadi (eski tizim yozuvi) — qo'lda tuzatish kerak.")
        old = -sum(int(v.get("amount") or 0) for _, v in out_log)      # yechilgan summa, oldingi tuzatishlar hisobga olingan
        if new == old:
            raise ServiceError(f"Summa o'zgarmagan. Hozirgi topshirilgan summa: {fmt_uzs(old)}.")
        if new > old and new - old > await self.balance(rec["from_holder"]):
            raise ServiceError(f"Topshiruvchi kassasida {fmt_uzs(await self.balance(rec['from_holder']))} bor — "
                               f"topshirilgan summani {fmt_uzs(new - old)} ga oshirib bo'lmaydi.")
        recv_holder = staff_holder(rec["resolved_by"]) if rec.get("resolved_role") == ROLE_OMBORCHI else None
        diff = old - new

        def tx(cur):
            if not isinstance(cur, dict) or cur.get("status") != "approved" or int(cur.get("fixed_total", 0)) != int(rec.get("fixed_total", 0)):
                raise Conflict("Bu topshirish hozirgina o'zgartirilgan. Sahifani yangilang.")
            hist = [*(cur.get("fix_history") or []), {"from": old, "to": new, "by": actor_name, "at": now_str()}]
            return dict(cur, amount=new, unit="uzs", fix_history=hist, fixed_total=int(cur.get("fixed_total", 0)) + diff)

        await run_tx(self.store, f"cash_transfers/{tid}", tx)
        day = human_date(now_str())
        text = (f"{day}: admin {actor_name} topshirishni tuzatdi — {rec['from_name']}: "
                f"{fmt_uzs(old)} → {fmt_uzs(new)}")
        await self._cash_add(rec["from_holder"], diff, {"kind": "transfer_fix", "transfer_id": tid, "text": text})
        if recv_holder:
            await self._cash_add(recv_holder, -diff, {"kind": "transfer_fix", "transfer_id": tid, "text": text})
        await self.store.push("cash_journal", {"transfer_id": tid, "text": text, "amount": new, "ts": now_str()})
        await self._audit(actor_id, "transfer_fix", {"transfer_id": tid, "from": old, "to": new})
        return {"transfer_id": tid, "old": old, "new": new, "from_holder": rec["from_holder"],
                "from_name": rec.get("from_name", ""), "receiver": recv_holder, "text": text}

    async def summary(self) -> dict:
        """Admin/omborchi: barcha yig'uvchilar kassasi + shu oy statistikasi."""
        month = month_key()
        workers = await self.all()
        cash = await self.store.get("cash_uzs") or {}
        pays = [v for _, v in iter_records(await self.store.get("wpay") or {})]
        orders = await self.orders.all()
        rows = []
        for wid, w in workers.items():
            mine = [p for p in pays if p.get("worker_id") == wid and p.get("month") == month]
            active = sum(1 for o in orders.values()
                         if o.get("worker_id") == wid and o.get("status") in ACTIVE_STATUSES)
            rows.append({
                "id": wid, "name": w.get("name", ""), "phone": w.get("phone", ""), "linked": bool(w.get("uid")),
                "active": w.get("active", True) is not False,
                "cash": int(round(float((cash or {}).get(worker_holder(wid), 0) if isinstance(cash, dict) else 0))),
                "assigned": active,
                "month_delivered": sum(1 for p in mine if p.get("kind") == "handover"),
                "month_cash": sum(_uzs_of(p) for p in mine if p.get("method") == "naqd"),
                "month_card": sum(_uzs_of(p) for p in mine if p.get("method") == "karta"),
            })
        rows.sort(key=lambda r: (not r["active"], -r["cash"], r["name"].lower()))
        staff = []
        if isinstance(cash, dict):
            for holder, bal in cash.items():
                if holder.startswith("u_") and int(round(float(bal or 0))):
                    u = await self.users.get(holder[2:]) or {}
                    staff.append({"holder": holder, "uid": holder[2:], "name": u.get("name") or holder[2:],
                                  "cash": int(round(float(bal)))})
        return {"month": month, "workers": rows, "staff": staff,
                "total_cash": sum(r["cash"] for r in rows) + sum(s["cash"] for s in staff),
                "month_cash": sum(r["month_cash"] for r in rows),
                "month_card": sum(r["month_card"] for r in rows),
                "month_delivered": sum(r["month_delivered"] for r in rows)}

    async def _audit(self, actor_id, action: str, details: dict) -> None:
        await self.store.push("audit_log", {"action": action, **details, "by": str(actor_id), "at": now_str()})


__all__ = ["MAX_PHOTOS", "METHODS", "WorkerService", "fmt_usd", "fmt_uzs", "human_date", "staff_holder", "worker_holder"]
