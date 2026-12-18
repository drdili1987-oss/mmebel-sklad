"""Panel uchun REST API. Har bir so'rov Telegram imzosi bilan tasdiqlanadi va rol bo'yicha cheklanadi."""
from __future__ import annotations

import functools
import logging
import time
from collections import defaultdict, deque
from datetime import timedelta

from aiohttp import web

from ..constants import (
    ACTIVE_STATUSES,
    DELIVERED_STATUSES,
    APP_ROLES,
    ROLE_DILLER,
    ROLE_ADMIN,
    ROLE_MIJOZ,
    ROLE_LABELS,
    ROLE_OMBORCHI,
    ROLE_XODIM,
    ROLE_YIGUVCHI,
    SELF_PICKUP_DRIVER,
    ST_CANCELLED,
    ST_READY,
    ST_SETTLED,
)
from ..services import Conflict, NotFound, ServiceError
from ..services.finance import order_client, order_gross
from ..services.orders import order_items, public_items
from ..utils import is_overdue, iter_records, last_months, money, now, parse_date, product_key, to_int
from .auth import AuthError, TgUser, validate_init_data

log = logging.getLogger(__name__)
routes = web.RouteTableDef()

PRICE_FIELDS = ("price", "total_price")
MIJOZ_PATHS = frozenset({"/api/me", "/api/logout", "/api/m/catalog"})
DILLER_COMMON_PATHS = frozenset({"/api/me", "/api/logout", "/api/push/register", "/api/push/test",
                                 "/api/unread", "/api/unread/seen",
                                 "/api/push/web/key", "/api/push/web/subscribe", "/api/push/web/unsubscribe"})
RATE_LIMIT = 120  # so'rov / daqiqa / foydalanuvchi


AUTH_START_LIMIT = 10    # yangi kirish so'rovi / daqiqa / IP
AUTH_POLL_LIMIT = 60     # ilova har 2 soniyada so'raydi (30/daqiqa) + zaxira
AUTH_GLOBAL_LIMIT = 600  # barcha IP lar uchun jami — IP soxtalashtirilsa ham bazani himoyalaydi


class RateLimiter:
    MAX_KEYS = 5000

    def __init__(self, limit: int, window: float = 60.0):
        self.limit, self.window = limit, window
        self.hits: dict = defaultdict(deque)

    def allow(self, key) -> bool:
        now = time.monotonic()
        if len(self.hits) > self.MAX_KEYS:  # xotira cheksiz o'smasin
            for k in [k for k, q in self.hits.items() if not q or now - q[-1] > self.window]:
                del self.hits[k]
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


class AuthLimiter:
    """start va poll uchun alohida chegara (poll tez-tez chaqiriladi)."""

    def __init__(self):
        self.start = RateLimiter(AUTH_START_LIMIT)
        self.poll = RateLimiter(AUTH_POLL_LIMIT)

    def allow(self, key) -> bool:
        kind, ip = key
        return (self.poll if kind == "poll" else self.start).allow(ip)


def client_ip(request: web.Request) -> str:
    """Render/Cloudflare proksisi ortida haqiqiy mijoz IP si (request.remote — proksi manzili)."""
    for name in ("CF-Connecting-IP", "True-Client-IP"):
        v = request.headers.get(name, "").strip()
        if v:
            return v[:64]
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()[:64]
    return request.remote or "?"


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def api_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)
    services = request.app["services"]
    settings = request.app["settings"]
    if request.path.startswith("/api/auth/"):
        # Ochiq endpointlar (ilovaga kirish) — mijoz IP si bo'yicha va umumiy cheklov
        kind = "poll" if request.path in ("/api/auth/poll", "/api/auth/phone/verify", "/api/auth/code/verify") else "start"
        if not (request.app["auth_global"].allow("all")
                and request.app["auth_limiter"].allow((kind, client_ip(request)))):
            return _json_error(429, "Juda ko'p urinish. Bir daqiqadan so'ng qayta urinib ko'ring.")
        return await _guarded(request, handler)
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        token = header[7:].strip()
        uid = await services.sessions.resolve(token)
        if not uid:
            log.info("API 401 (sessiya yo'q) %s", request.path)
            return _json_error(401, "Sessiya tugagan. Ilovaga qaytadan kiring.")
        u = await services.users.get(uid) or {}
        user = TgUser(id=int(uid), first_name=u.get("name", ""), last_name="", username=u.get("username", ""))
        request["token"] = token
    else:
        init_data = header[4:] if header.startswith("tma ") else ""
        try:
            user = validate_init_data(init_data, settings.api_token)
        except AuthError as e:
            return _json_error(401, f"Avtorizatsiya xatosi: {e}. Panelni bot orqali qayta oching.")
    if not request.app["limiter"].allow(user.id):
        return _json_error(429, "Juda ko'p so'rov. Bir daqiqadan so'ng urinib ko'ring.")
    role = await services.users.role(user.id)
    if role == ROLE_MIJOZ:
        # Rol berilmagan foydalanuvchi: faqat sotuvdagi mebellar ko'rinadi
        if request.path not in MIJOZ_PATHS:
            return _json_error(403, "Bu bo'lim uchun ruxsat yo'q. Rol olish uchun adminga murojaat qiling.")
        request["user"], request["role"] = user, role
        return await _guarded(request, handler)
    if role not in APP_ROLES:
        log.info("API 403 user=%s role=%s %s", user.id, role, request.path)
        return _json_error(403, "Ilova faqat zavod xodimlari va dillerlar uchun. Adminga murojaat qiling.")
    # Yig'uvchi faqat o'z bo'limiga (/api/w/*, rasmlar) va umumiy endpointlarga kira oladi
    if role == ROLE_YIGUVCHI and not (request.path.startswith(("/api/w/", "/api/wphoto/"))
                                      or request.path in DILLER_COMMON_PATHS):
        return _json_error(403, "Bu bo'lim mebel yig'uvchilar uchun emas.")
    # Diller faqat o'z bo'limiga (/api/d/*) va umumiy endpointlarga kira oladi
    if role == ROLE_DILLER and not (request.path.startswith("/api/d/") or request.path in DILLER_COMMON_PATHS):
        return _json_error(403, "Bu bo'lim dillerlar uchun emas.")
    if role != ROLE_DILLER and request.path.startswith("/api/d/"):
        return _json_error(403, "Bu bo'lim faqat dillerlar uchun.")
    request["user"] = user
    request["role"] = role
    return await _guarded(request, handler)


async def _guarded(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except NotFound as e:
        log.info("API 404 %s: %s", request.path, e)
        return _json_error(404, str(e))
    except Conflict as e:
        return _json_error(409, str(e))
    except ServiceError as e:
        return _json_error(400, str(e))
    except Exception:  # noqa: BLE001
        log.exception("API xatosi: %s %s", request.method, request.path)
        return _json_error(500, "Server xatosi. Keyinroq urinib ko'ring.")


def requires(*roles: str):
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(request: web.Request):
            if request["role"] not in roles:
                return _json_error(403, "Bu amal uchun ruxsatingiz yo'q.")
            return await fn(request)
        return wrapper
    return deco


async def body(request: web.Request) -> dict:
    try:
        data = await request.json()
    except Exception as e:  # noqa: BLE001
        raise ServiceError("So'rov tanasi JSON bo'lishi kerak.") from e
    if not isinstance(data, dict):
        raise ServiceError("So'rov tanasi obyekt bo'lishi kerak.")
    return data


def S(request):  # noqa: N802
    return request.app["services"]


def E(request):  # noqa: N802
    return request.app["events"]


def actor(request) -> int:
    return request["user"].id


def order_out(oid: str, o: dict, role: str) -> dict:
    out = {k: v for k, v in o.items() if not k.startswith("_")}
    out["id"] = oid
    out["client_name"] = order_client(o)
    out["amount"] = to_int(o.get("amount"), 1)
    out["overdue"] = is_overdue(o.get("due_date"), o.get("status", ""), ACTIVE_STATUSES)
    if role == ROLE_ADMIN:
        out["total_price"] = order_gross(o)
        if out.get("items"):
            out["items"] = order_items(o)
    else:
        for f in PRICE_FIELDS + ("pickup_discount", "delivery_price"):
            out.pop(f, None)
        if out.get("items"):   # ko'p mebelli zakaz: narxlar faqat adminga
            out["items"] = public_items(o)
    if role == ROLE_XODIM:
        out.pop("collect", None)
        out.pop("collect_uzs", None)
    for f in ("created_by", "delivered_by", "ready_by", "cancelled_by", "client_tg_id", "assigned_by"):
        out.pop(f, None)
    return out


# ================= ilovaga kirish (ochiq) =================
@routes.post("/api/auth/start")
async def auth_start(request):
    d = await body(request)
    res = await S(request).sessions.start(device=str(d.get("device", ""))[:120])
    username = await request.app["bot_username"]()
    res["bot_link"] = f"https://t.me/{username}?start=login_{res['code']}"
    res["tg_link"] = f"tg://resolve?domain={username}&start=login_{res['code']}"
    log.info("auth/start: code=%s… bot=%s app=%s", res["code"][:6], username,
             "MMebelApp" in request.headers.get("User-Agent", ""))
    return web.json_response(res)


@routes.post("/api/auth/phone/start")
async def auth_phone_start(request):
    d = await body(request)
    res = await S(request).sessions.phone_start(str(d.get("phone", "")), device=str(d.get("device", ""))[:120])
    username = await request.app["bot_username"]()
    if res["user_id"]:
        from ..bot.handlers.common import describe_device
        text = (f"🔐 <b>Munosib Mebel ilovasiga kirish kodi:</b>\n\n<code>{res['code']}</code>\n\n"
                f"📱 Qurilma: {describe_device(str(d.get('device', '')))}\n⏱ Kod 5 daqiqa amal qiladi.\n\n"
                "⚠️ Kodni <b>hech kimga bermang</b> — zavod xodimlari ham so'ramaydi. "
                "Agar siz so'ramagan bo'lsangiz, e'tibor bermang.")
        await request.app["events"].n.send(int(res["user_id"]), text, push=False)
        log.info("phone login code sent: user=%s", res["user_id"])
    else:
        log.info("phone login: raqam ro'yxatda yo'q")
    # Raqam ro'yxatda bor-yo'qligi oshkor qilinmaydi (javob bir xil)
    return web.json_response({"request_id": res["request_id"], "expires_in": res["expires_in"],
                              "bot_link": f"https://t.me/{username}?start=phone",
                              "tg_link": f"tg://resolve?domain={username}&start=phone"})


@routes.post("/api/auth/phone/verify")
async def auth_phone_verify(request):
    d = await body(request)
    res = await S(request).sessions.phone_verify(str(d.get("request_id", "")), str(d.get("code", "")))
    log.info("phone login approved: user=%s", res["user_id"])
    return web.json_response(res)


@routes.post("/api/auth/code/verify")
async def auth_code_verify(request):
    d = await body(request)
    res = await S(request).sessions.code_verify(str(d.get("code", "")), str(d.get("poll_secret", "")),
                                                str(d.get("entered", "")))
    log.info("tg code login approved: user=%s", res["user_id"])
    return web.json_response(res)


@routes.post("/api/auth/poll")
async def auth_poll(request):
    d = await body(request)
    res = await S(request).sessions.poll(str(d.get("code", "")), str(d.get("poll_secret", "")))
    if res["status"] != "pending":
        log.info("auth/poll: code=%s… status=%s user=%s", str(d.get("code", ""))[:6], res["status"], res.get("user_id", "-"))
    return web.json_response(res)


@routes.post("/api/logout")
async def logout(request):
    if request.get("token"):
        await S(request).sessions.revoke_token(request["token"])
    try:
        d = await request.json()
    except Exception:  # noqa: BLE001
        d = {}
    if isinstance(d, dict) and d.get("push_token"):
        await S(request).push.unregister(actor(request), str(d["push_token"]))
    if isinstance(d, dict) and d.get("web_endpoint"):
        await S(request).push.web_unsubscribe(actor(request), str(d["web_endpoint"]))
    return web.json_response({"ok": True})


@routes.post("/api/push/register")
async def push_register(request):
    d = await body(request)
    await S(request).push.register(actor(request), str(d.get("token", "")), str(d.get("device", "")))
    return web.json_response({"ok": True, "enabled": S(request).push.enabled})


@routes.get("/api/push/web/key")
async def push_web_key(request):
    return web.json_response({"key": S(request).push.web_key})


@routes.post("/api/push/web/subscribe")
async def push_web_subscribe(request):
    d = await body(request)
    await S(request).push.web_subscribe(actor(request), d.get("subscription"), str(d.get("device", "")))
    return web.json_response({"ok": True})


@routes.post("/api/push/web/unsubscribe")
async def push_web_unsubscribe(request):
    d = await body(request)
    await S(request).push.web_unsubscribe(actor(request), str(d.get("endpoint", "")))
    return web.json_response({"ok": True})


@routes.post("/api/push/test")
async def push_test(request):
    from ..push import SOUNDS
    d = await body(request) if request.can_read_body else {}
    sound = d.get("sound") if isinstance(d, dict) and d.get("sound") in SOUNDS else None
    titles = {"new": "🔔 Yangi buyurtma (sinov)", "ready": "✅ Buyurtma tayyor (sinov)", "cancel": "❌ Bekor qilindi (sinov)"}
    sent = await S(request).push.notify(actor(request), titles.get(sound, "Munosib Mebel"),
                                        "Bildirishnomalar ishlayapti ✅", sound)
    return web.json_response({"sent": sent, "enabled": S(request).push.enabled})


# ================= o'qilmagan buyurtma xabarlari =================
@routes.get("/api/unread")
async def unread(request):
    return web.json_response({"items": await S(request).users.unread(actor(request))})


@routes.post("/api/unread/seen")
async def unread_seen(request):
    d = await body(request)
    ids = d.get("ids")
    if d.get("all") is True:
        await S(request).users.mark_seen(actor(request))
    elif isinstance(ids, list):
        await S(request).users.mark_seen(actor(request), [str(x) for x in ids])
    else:
        raise ServiceError("ids ro'yxati yoki all=true kerak.")
    return web.json_response({"ok": True})


# ================= mijoz (rol berilmagan) =================
@routes.get("/api/m/catalog")
async def m_catalog(request):
    s = await S(request).catalog.settings()
    items = [{"id": pid, "name": p.get("nomi", pid), "model": p.get("modeli", ""), "qty": to_int(p.get("soni")),
              "image": p.get("rasm", "")}
             for pid, p in (await S(request).inventory.all()).items() if to_int(p.get("soni")) > 0]
    items.sort(key=lambda r: r["name"])
    return web.json_response({"items": items, "price_channel": s["price_channel"]})


# ================= umumiy =================
@routes.get("/api/me")
async def me(request):
    u = request["user"]
    role = request["role"]
    s = await S(request).catalog.settings()
    meta = {"models": s["models"], "statuses": {"active": sorted(ACTIVE_STATUSES)}}
    if role in (ROLE_ADMIN, ROLE_OMBORCHI):
        meta.update(drivers=s["drivers"], delivery_prices=s["delivery_prices"],
                    pickup_discounts=s["pickup_discounts"], self_pickup=SELF_PICKUP_DRIVER)
    if role == ROLE_ADMIN:
        meta.update(clients=s["clients"], months=last_months(12), roles=ROLE_LABELS, variants=s["variants"])
    elif role == ROLE_OMBORCHI:
        meta.update(months=last_months(12))
    elif role == ROLE_YIGUVCHI:
        meta = {}
    elif role == ROLE_DILLER:
        meta = {"models": s["models"], "price_channel": s["price_channel"],
                "client_name": await S(request).users.client_name_for(u.id) or ""}
    return web.json_response({"id": u.id, "name": u.full_name, "username": u.username,
                              "role": role, "role_label": ROLE_LABELS[role], "meta": meta})


@routes.get("/api/dashboard")
async def dashboard(request):
    stats = await S(request).reports.dashboard()
    if request["role"] != ROLE_ADMIN:
        for k in ("revenue_month", "pending_payments"):
            stats.pop(k, None)
    return web.json_response(stats)


# ================= buyurtmalar =================
# Buyurtmalar bo'limlari. Xodimga qo'shimcha: Bugun / Ertaga / Indinga (topshirish sanasi bo'yicha).
BASE_SCOPES = ("active", "changed", "overdue", "ready", "done", "cancelled")
# admin/omborchi: + «Yig'uvchida», «Qaytgan mebellar», «Tugallanmagan»
STAFF_SCOPES = BASE_SCOPES[:4] + ("assigned", "returned", "defect") + BASE_SCOPES[4:]
XODIM_SCOPES = BASE_SCOPES + ("today", "tomorrow", "after")
DAY_SCOPES = {"today": 0, "tomorrow": 1, "after": 2}


def _order_scopes(o: dict, changed: bool, today) -> set[str]:
    """Buyurtma qaysi bo'limlarga tushadi."""
    st = o.get("status", "")
    out: set[str] = set()
    if st in ACTIVE_STATUSES:
        out.add("active")
        if changed:
            out.add("changed")
        if st == ST_READY:
            out.add("ready")
        if o.get("worker_id"):
            out.add("assigned")
        elif o.get("returned"):
            out.add("returned")      # skladga qaytgan, hali qayta yuborilmagan
        if is_overdue(o.get("due_date"), st, ACTIVE_STATUSES):
            out.add("overdue")
        due = parse_date(o.get("due_date"))
        if due is not None:
            for name, shift in DAY_SCOPES.items():
                if due == today + timedelta(days=shift):
                    out.add(name)
    elif st in DELIVERED_STATUSES or st == ST_SETTLED:
        out.add("done")
    elif st == ST_CANCELLED:
        out.add("cancelled")
    if (o.get("defect") or {}).get("open"):
        out.add("defect")            # tugallanmagan (kamchilik) — qayta yig'uvchiga yuboriladi
    return out


@routes.get("/api/orders")
async def orders_list(request):
    role = request["role"]
    allowed = XODIM_SCOPES if role == ROLE_XODIM else STAFF_SCOPES
    scope = request.query.get("scope", "active")
    if scope not in allowed:
        scope = "active"
    month = request.query.get("month", "")
    rows = await S(request).orders.all()
    today = now().date()
    counts = dict.fromkeys(allowed, 0)
    out = []
    for oid, o in rows.items():
        changed = bool(o.get("changed"))  # admin buyurtma berishda «O'zgarishli» deb belgilagan
        scopes = _order_scopes(o, changed, today)
        for sc in scopes & set(allowed):
            counts[sc] += 1
        if scope not in scopes:
            continue
        if month and not str(o.get("created_at", "")).startswith(month):
            continue
        item = order_out(oid, o, role)
        item["changed"] = changed
        out.append(item)
    if scope in ("done", "cancelled"):
        out.sort(key=lambda r: r.get("delivered_at") or r.get("created_at", ""), reverse=True)
    else:
        out.sort(key=lambda r: (parse_date(r.get("due_date")) or parse_date("01.01.2100"), r.get("created_at", "")))
    limit = min(to_int(request.query.get("limit"), 500) or 500, 2000)
    return web.json_response({"items": out[:limit], "total": len(out), "scope": scope, "counts": counts})


@routes.get("/api/orders/{oid}")
async def order_get(request):
    oid = request.match_info["oid"]
    o = await S(request).orders.get(oid)
    return web.json_response(order_out(oid, o, request["role"]))


@routes.post("/api/orders")
@requires(ROLE_ADMIN)
async def order_create(request):
    """Zakazni faqat admin ochadi (omborchi zakaz ochmaydi va narxlarni ko'rmaydi)."""
    d = await body(request)
    if not str(d.get("serial", "")).strip():
        raise ServiceError("Tartib raqamini kiriting (masalan: 001).")
    o = await S(request).orders.create(
        actor(request), client_name=d.get("client_name", ""), product=d.get("product", ""),
        amount=d.get("amount"), due_date=d.get("due_date", ""), comment=d.get("comment", ""),
        source="admin", custom_price=d.get("price"), variant=d.get("variant"), changed=d.get("changed") is True,
        serial=d.get("serial"), collect=d.get("collect"),
        items=d.get("items") if d.get("items") is not None else None,
    )
    if d.get("new_client"):
        await S(request).catalog.add_client_if_missing(o["client_name"])
    await E(request).order_created(o, actor(request))
    return web.json_response(order_out(o["order_id"], o, request["role"]), status=201)


@routes.patch("/api/orders/{oid}")
@requires(ROLE_ADMIN)
async def order_edit(request):
    oid = request.match_info["oid"]
    d = await body(request)
    o = await S(request).orders.edit(actor(request), oid, amount=d.get("amount"), due_date=d.get("due_date"),
                                     comment=d.get("comment"),
                                     changed=d.get("changed") if isinstance(d.get("changed"), bool) else None,
                                     serial=d.get("serial"), collect=d.get("collect"),
                                     product=d.get("product"), price=d.get("price"),
                                     items=d.get("items") if d.get("items") is not None else None)
    if {"price", "product_id", "items"} & set(o.get("_changes") or {}) and o.get("status") not in ACTIVE_STATUSES:
        await S(request).finance.recalc(order_client(o))   # yetkazilgan buyurtma narxi o'zgarsa — qarz qayta hisoblanadi
    await E(request).order_edited(oid, o, actor(request))
    return web.json_response(order_out(oid, o, request["role"]))


@routes.post("/api/orders/{oid}/ready")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_ready(request):
    oid = request.match_info["oid"]
    o = await S(request).orders.set_ready(actor(request), oid)
    await E(request).order_ready(oid, o, actor(request))
    return web.json_response(order_out(oid, o, request["role"]))


@routes.post("/api/orders/{oid}/unready")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_unready(request):
    oid = request.match_info["oid"]
    o = await S(request).orders.set_preparing(actor(request), oid)
    return web.json_response(order_out(oid, o, request["role"]))


@routes.post("/api/orders/{oid}/deliver")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_deliver(request):
    oid = request.match_info["oid"]
    d = await body(request)
    o = await S(request).orders.deliver(actor(request), oid, driver=str(d.get("driver", "")), price=d.get("price", 0))
    await E(request).order_delivered(oid, o, actor(request))
    return web.json_response(order_out(oid, o, request["role"]))


@routes.post("/api/orders/{oid}/cancel")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_cancel(request):
    oid = request.match_info["oid"]
    o = await S(request).orders.cancel(actor(request), oid)
    await E(request).order_cancelled(oid, o, actor(request))
    return web.json_response(order_out(oid, o, request["role"]))


@routes.get("/api/production")
async def production(request):
    return web.json_response({"items": await S(request).reports.production_plan()})


# ================= ombor =================
@routes.get("/api/products")
async def products(request):
    role = request["role"]
    items = []
    for pid, p in (await S(request).inventory.all()).items():
        row = {"id": pid, "name": p.get("nomi", pid), "model": p.get("modeli", ""),
               "qty": to_int(p.get("soni")), "image": p.get("rasm", "")}
        if role == ROLE_ADMIN:
            row["price"] = money(p.get("narxi") or 0)
        items.append(row)
    items.sort(key=lambda r: r["name"])
    return web.json_response({"items": items})


@routes.post("/api/products")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def product_upsert(request):
    d = await body(request)
    if request["role"] == ROLE_OMBORCHI:
        # Omborchi yangi nom o'ylab topa olmaydi — faqat bazada bor mebelni qo'shadi/yangilaydi
        if product_key(str(d.get("name", ""))) not in await S(request).inventory.known_keys(S(request).catalog):
            raise ServiceError("Bu mebel bazada yo'q. Ro'yxatdan tanlang; yangi model qo'shishni admin qiladi.")
    is_admin = request["role"] == ROLE_ADMIN
    price = d.get("price") if is_admin else None
    rec = await S(request).inventory.upsert(actor(request), name=d.get("name", ""), model=d.get("model", ""),
                                            price=price, quantity=d.get("qty"), image=d.get("image", ""),
                                            require_price=is_admin)
    if request["role"] != ROLE_ADMIN:
        rec.pop("narxi", None)
    return web.json_response(rec, status=201)


@routes.put("/api/products/{pid}/qty")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def product_qty(request):
    d = await body(request)
    q = d.get("qty")
    if isinstance(q, bool) or not isinstance(q, int):
        raise ServiceError("Soni butun son bo'lishi kerak.")
    qty = await S(request).inventory.set_quantity(actor(request), request.match_info["pid"], q)
    return web.json_response({"qty": qty})


@routes.put("/api/products/{pid}/price")
@requires(ROLE_ADMIN)
async def product_price(request):
    d = await body(request)
    price = await S(request).inventory.set_price(actor(request), request.match_info["pid"], d.get("price"))
    return web.json_response({"price": price})


@routes.delete("/api/products/{pid}")
@requires(ROLE_ADMIN)
async def product_delete(request):
    await S(request).inventory.delete(actor(request), request.match_info["pid"])
    return web.json_response({"ok": True})


# ================= yetkazishlar =================
@routes.get("/api/deliveries")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def deliveries(request):
    month = request.query.get("month") or last_months(1)[0]
    if month not in last_months(36):
        raise ServiceError("Oy noto'g'ri.")
    rows = await S(request).reports.deliveries(month)
    return web.json_response({"month": month, "items": rows, "totals": S(request).reports.delivery_totals(rows)})


# ================= moliya (admin) =================
@routes.get("/api/debts")
@requires(ROLE_ADMIN)
async def debts(request):
    return web.json_response({"items": await S(request).finance.all_debts()})


@routes.get("/api/accounts/{client}")
@requires(ROLE_ADMIN)
async def account(request):
    client = request.match_info["client"]
    acc = await S(request).finance.account(client)
    return web.json_response({**acc.to_dict(), "last_settlement": await S(request).finance.last_settlement(client),
                              "history": (await S(request).finance.history(client))[:200],
                              "transactions": (await S(request).finance.client_transactions(client))[:200]})


@routes.delete("/api/accounts/{client}/payments/{hid}")
@requires(ROLE_ADMIN)
async def account_payment_delete(request):
    res = await S(request).finance.delete_payment(actor(request), request.match_info["client"], request.match_info["hid"])
    return web.json_response(res)


@routes.post("/api/accounts/{client}/settle")
@requires(ROLE_ADMIN)
async def account_settle(request):
    d = await body(request)
    res = await S(request).finance.settle_order(actor(request), request.match_info["client"], str(d.get("order_id", "")))
    return web.json_response(res)


@routes.post("/api/accounts/{client}/partial")
@requires(ROLE_ADMIN)
async def account_partial(request):
    d = await body(request)
    debt = await S(request).finance.partial_payment(actor(request), request.match_info["client"], d.get("amount"),
                                                    order_id=d.get("order_id") or None, note=d.get("note", ""),
                                                    uzs_ming=d.get("uzs"))
    return web.json_response({"debt": debt})


@routes.get("/api/fx")
@requires(ROLE_ADMIN)
async def fx_get(request):
    return web.json_response(await S(request).finance.fx_info())


@routes.post("/api/fx")
@requires(ROLE_ADMIN)
async def fx_set(request):
    d = await body(request)
    return web.json_response(await S(request).finance.set_rate(actor(request), d.get("rate")))


@routes.get("/api/fx/legacy")
@requires(ROLE_ADMIN)
async def fx_legacy(request):
    return web.json_response({"items": await S(request).workers.legacy_payments(), "rate": 12000})


@routes.post("/api/fx/legacy")
@requires(ROLE_ADMIN)
async def fx_legacy_run(request):
    d = await body(request)
    ids = d.get("pay_ids")
    if not isinstance(ids, list) or not ids:
        raise ServiceError("Kamida bitta to'lovni tanlang.")
    return web.json_response(await S(request).workers.migrate_legacy(actor(request), ids, d.get("rate")))


@routes.delete("/api/orders/{id}/purge")
@requires(ROLE_ADMIN)
async def order_purge(request):
    return web.json_response(await S(request).workers.purge_order(actor(request), request.match_info["id"]))


@routes.get("/api/fx/cash")
@requires(ROLE_ADMIN)
async def fx_cash(request):
    return web.json_response({"items": await S(request).workers.cash_migration_preview()})


@routes.post("/api/fx/cash")
@requires(ROLE_ADMIN)
async def fx_cash_run(request):
    d = await body(request)
    if not isinstance(d.get("holders"), list) or not d["holders"]:
        raise ServiceError("Kamida bitta kassani tanlang.")
    return web.json_response(await S(request).workers.cash_migration_apply(actor(request), d["holders"]))


@routes.get("/api/fx/convert")
@requires(ROLE_ADMIN)
async def fx_convert(request):
    """So'mni (ming) joriy kurs bilan $ ga o'girib ko'rsatadi — kiritish oynasidagi oldindan ko'rish uchun."""
    rate = await S(request).finance.current_rate()
    try:
        ming = float(request.query.get("ming", "0") or 0)
    except ValueError:
        ming = 0.0
    return web.json_response({"rate": rate, "uzs": int(round(ming * 1000)), "usd": round(ming * 1000 / rate, 2)})


@routes.post("/api/accounts/{client}/settle_range")
@requires(ROLE_ADMIN)
async def account_settle_range(request):
    d = await body(request)
    res = await S(request).finance.settle_range(
        actor(request), request.match_info["client"], parse_date(d.get("from")), parse_date(d.get("to")),
        confirm=bool(d.get("confirm")))
    return web.json_response(res)


@routes.post("/api/accounts/{client}/settle_all")
@requires(ROLE_ADMIN)
async def account_settle_all(request):
    return web.json_response(await S(request).finance.settle_all(actor(request), request.match_info["client"]))


@routes.get("/api/payments")
@requires(ROLE_ADMIN)
async def payments(request):
    return web.json_response({"items": await S(request).finance.pending_payments()})


@routes.post("/api/payments/{pay_id}/resolve")
@requires(ROLE_ADMIN)
async def payment_resolve(request):
    d = await body(request)
    approve = bool(d.get("approve"))
    pay, debt = await S(request).finance.resolve_payment(actor(request), request.match_info["pay_id"], approve)
    await E(request).payment_resolved(pay, approve, debt, actor(request))
    return web.json_response({"ok": True, "debt": debt})


@routes.get("/api/drivers")
@requires(ROLE_ADMIN)
async def drivers(request):
    month = last_months(1)[0]
    totals = S(request).reports.delivery_totals(await S(request).reports.deliveries(month))
    stats = {d["driver"]: d for d in totals["drivers"]}
    items = []
    for b in await S(request).finance.driver_balances():
        s = stats.get(b["driver"], {})
        items.append({**b, "month_count": s.get("count", 0), "month_sum": s.get("sum", 0)})
    return web.json_response({"month": month, "items": items})


@routes.get("/api/drivers/{name}")
@requires(ROLE_ADMIN)
async def driver_detail(request):
    name = request.match_info["name"]
    return web.json_response({
        "driver": name,
        "balance": await S(request).finance.driver_balance(name),
        "history": (await S(request).finance.driver_history(name))[:200],
        "deliveries": await S(request).reports.driver_deliveries(name),
    })


@routes.post("/api/drivers/{name}/payment")
@requires(ROLE_ADMIN)
async def driver_payment(request):
    d = await body(request)
    bal = await S(request).finance.driver_payment(actor(request), request.match_info["name"], d.get("amount"),
                                                  str(d.get("direction", "")))
    return web.json_response({"balance": bal})


@routes.get("/api/dashboard/full")
@requires(ROLE_ADMIN)
async def dashboard_full(request):
    from ..services.reports import admin_dashboard
    return web.json_response(await admin_dashboard(S(request)))


@routes.get("/api/sales")
@requires(ROLE_ADMIN)
async def sales(request):
    return web.json_response({"items": await S(request).reports.sales(12)})


# ================= foydalanuvchilar va sozlamalar (admin) =================
@routes.get("/api/users")
@requires(ROLE_ADMIN)
async def users(request):
    return web.json_response({"items": await S(request).users.list()})


@routes.post("/api/users")
@requires(ROLE_ADMIN)
async def user_set(request):
    d = await body(request)
    role = str(d.get("role", ""))
    await S(request).users.set_role(actor(request), str(d.get("id", "")), role, str(d.get("client_name", "")))
    if str(d.get("name", "")).strip():
        await S(request).users.set_name(actor(request), str(d.get("id", "")).strip(), str(d["name"]))
    if role == ROLE_YIGUVCHI:
        await S(request).workers.ensure_for_user(actor(request), str(d.get("id", "")))
    if role not in APP_ROLES:
        await S(request).sessions.revoke_user(str(d.get("id", "")))
        await S(request).push.unregister_user(str(d.get("id", "")))
    return web.json_response({"ok": True})


@routes.patch("/api/users/{uid}")
@requires(ROLE_ADMIN)
async def user_edit(request):
    """Ism va/yoki noto'g'ri kiritilgan Telegram ID ni to'g'rilash."""
    d = await body(request)
    uid = request.match_info["uid"]
    if str(d.get("name", "")).strip():
        await S(request).users.set_name(actor(request), uid, str(d["name"]))
    new_id = str(d.get("new_id", "")).strip()
    if new_id and new_id != uid:
        await S(request).users.change_id(actor(request), uid, new_id)
        await S(request).sessions.revoke_user(uid)      # eski ID bilan ochilgan sessiyalar yopiladi
        await S(request).push.unregister_user(uid)
        uid = new_id
    return web.json_response({"ok": True, "id": uid})


@routes.delete("/api/users/{uid}")
@requires(ROLE_ADMIN)
async def user_revoke(request):
    await S(request).workers.release_user(request.match_info["uid"])
    await S(request).users.remove(actor(request), request.match_info["uid"])
    await S(request).sessions.revoke_user(request.match_info["uid"])
    await S(request).push.unregister_user(request.match_info["uid"])
    return web.json_response({"ok": True})


# ================= Keyingi tartib raqam (faqat admin) =================
@routes.get("/api/serial/next")
@requires(ROLE_ADMIN)
async def serial_next(request):
    client = request.query.get("client", "")
    return web.json_response({"serial": await S(request).orders.next_serial(client)})


# ================= Comfort narxlari (faqat admin) =================
@routes.get("/api/comfort/prices")
@requires(ROLE_ADMIN)
async def comfort_prices(request):
    from ..services.comfort import KIND_LABELS
    return web.json_response({"items": await S(request).comfort.items(), "kinds": KIND_LABELS})


@routes.put("/api/comfort/prices/{key}")
@requires(ROLE_ADMIN)
async def comfort_price_set(request):
    d = await body(request)
    return web.json_response(await S(request).comfort.set_price(actor(request), request.match_info["key"],
                                                                d.get("price")))


@routes.post("/api/comfort/prices")
@requires(ROLE_ADMIN)
async def comfort_price_add(request):
    d = await body(request)
    rec = await S(request).comfort.add(actor(request), name=str(d.get("name", "")), kind=str(d.get("kind", "")),
                                       price=d.get("price"), whole=d.get("whole") is True)
    return web.json_response(rec, status=201)


@routes.delete("/api/comfort/prices/{key}")
@requires(ROLE_ADMIN)
async def comfort_price_delete(request):
    await S(request).comfort.remove(actor(request), request.match_info["key"])
    return web.json_response({"ok": True})


@routes.get("/api/settings")
@requires(ROLE_ADMIN)
async def settings_get(request):
    return web.json_response(await S(request).catalog.settings(fresh=True))


@routes.put("/api/settings/{key}")
@requires(ROLE_ADMIN)
async def settings_put(request):
    d = await body(request)
    items = d.get("items")
    if not isinstance(items, list):
        raise ServiceError("items ro'yxat bo'lishi kerak.")
    key = request.match_info["key"]
    prices = d.get("prices") if isinstance(d.get("prices"), dict) else {}
    if key == "models":
        # Yangi qo'shilgan model narxsiz saqlanmasin: narx omborga (0 dona) yoziladi
        old = {product_key(m) for m in await S(request).catalog.models()}
        inv = await S(request).inventory.all()
        need = [str(x).strip() for x in items if str(x).strip() and product_key(str(x)) not in old
                and not to_int((inv.get(product_key(str(x))) or {}).get("narxi"))]
        missing = [m for m in need if str(prices.get(m, "")).strip() in ("", "0")]
        if missing:
            raise ServiceError("Yangi model(lar) uchun narx kiriting: " + ", ".join(missing))
        for m in need:
            await S(request).inventory.upsert(actor(request), name=m, price=prices[m], require_price=True)
    saved = await S(request).catalog.set_list(key, [str(x) for x in items], actor(request))
    return web.json_response({"items": saved})


@routes.get("/api/audit")
@requires(ROLE_ADMIN)
async def audit(request):
    raw = await S(request).store.get_last("audit_log", 200) or {}
    rows = [dict(v, id=k) for k, v in iter_records(raw)]
    rows.sort(key=lambda r: r.get("at", ""), reverse=True)
    return web.json_response({"items": rows[:200]})


__all__ = ["routes", "api_middleware", "RateLimiter", "AuthLimiter", "RATE_LIMIT", "AUTH_GLOBAL_LIMIT"]
