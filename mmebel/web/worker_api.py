"""Mebel yig'uvchilar API.

/api/w/*          — yig'uvchining o'zi (faqat o'ziga biriktirilgan mebellar va o'z kassasi)
/api/workers*     — admin va omborchi: profillar, kassalar, statistika
/api/cash*        — topshirishlarni tasdiqlash, omborchi kassasi
/api/wphoto/...   — to'lov rasmlari (yig'uvchi faqat o'zinikini, admin/omborchi hammasini ko'radi)
"""
from __future__ import annotations

import io
import logging

from aiohttp import web

from ..constants import ROLE_ADMIN, ROLE_OMBORCHI, ROLE_YIGUVCHI
from ..services import NotFound, ServiceError
from ..services.finance import order_client
from ..services.orders import public_items
from ..services.workers import MAX_PHOTOS, staff_holder, worker_holder
from ..utils import money, to_int
from .api import actor, body, requires

log = logging.getLogger(__name__)
routes = web.RouteTableDef()

MAX_IMAGE = 5 * 1024 * 1024
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
WORKER_PATH_PREFIXES = ("/api/w/", "/api/wphoto/")


def S(request):
    return request.app["services"]


def E(request):
    return request.app["events"]


def w_order(oid: str, o: dict) -> dict:
    """Yig'uvchiga ko'rinadigan buyurtma: diller narxi va ichki maydonlarsiz."""
    hv = o.get("handover") or {}
    ret = o.get("ret") or {}
    defect = o.get("defect") or {}
    return {
        "id": oid, "serial": o.get("serial", ""), "product_id": o.get("product_id", ""),
        "variant": o.get("variant", ""), "amount": to_int(o.get("amount"), 1), "client_name": order_client(o),
        "items": public_items(o) or None,
        "comment": o.get("comment", ""), "due_date": o.get("due_date", ""), "status": o.get("status", ""),
        "collect_uzs": (int(o["collect_uzs"]) if o.get("collect_uzs") not in (None, "")
                        else int(round(float(o["collect"]) * 1000)) if o.get("collect") not in (None, "") else None),
        "assigned_at": o.get("assigned_at", ""), "delivered_at": o.get("delivered_at", ""),
        "handover": {"at": hv.get("at", ""), "correct": hv.get("correct")} if hv else None,
        "ret": ({**{k: ret.get(k) for k in ("status", "note", "at", "worker_name")},
                 "expense_uzs": int(round(float(ret.get("expense") or 0) * 1000))} if ret else None),
        "review": ({k: (o.get("review") or {}).get(k) for k in ("status", "reason", "expected_uzs", "received_uzs")}
                   if o.get("review") else None),
        "defect": {"open": bool(defect.get("open")), "note": defect.get("note", ""), "at": defect.get("at", ""),
                   "worker_name": defect.get("worker_name", ""),
                   "history": defect.get("history") or []} if defect else None,
    }


def pay_out(p: dict, admin: bool = False) -> dict:
    out = {k: p.get(k) for k in ("pay_id", "order_id", "client", "serial", "product_id", "variant", "worker_id",
                                 "worker_name", "kind", "ts", "correct", "amount", "uzs", "method", "note", "expected",
                                 "expected_uzs",
                                 "edit_req", "history")}
    out["photos"] = len(p.get("photos") or [])
    if admin:
        out["rate"] = p.get("rate")
    else:   # kurs va dollar faqat adminga ko'rinadi; eski yozuvda summa ming so'm deb olinadi
        if out.get("uzs") is None:
            out["uzs"] = int(round(float(p.get("amount") or 0) * 1000))
        out["expected_uzs"] = out.get("expected_uzs") or int(round(float(p.get("expected") or 0) * 1000))
        for k in ("amount", "expected"):
            out.pop(k, None)
        er = out.get("edit_req")
        if er:
            er = dict(er)
            er.setdefault("old_uzs", int(round(float(er.get("old_amount") or 0) * 1000)))
            er.setdefault("new_uzs", int(round(float(er.get("new_amount") or 0) * 1000)))
            for k in ("old_amount", "new_amount", "rate"):
                er.pop(k, None)
            out["edit_req"] = er
    return out


# ================= yig'uvchi =================
@routes.get("/api/w/me")
@requires(ROLE_YIGUVCHI)
async def w_me(request):
    wid, w = await S(request).workers.require_self(actor(request))
    active, done = await S(request).workers.orders_for(wid)
    holder = worker_holder(wid)
    paid: dict[str, float] = {}
    paid_uzs: dict[str, int] = {}
    methods: dict[str, set] = {}
    my_pays = await S(request).workers.payments(wid=wid)
    for p in await S(request).workers.payments():  # boshqa yig'uvchi olgan qism ham qoldiqqa ta'sir qiladi
        if p.get("worker_id") != wid:
            paid[p["order_id"]] = money(paid.get(p["order_id"], 0) + (p.get("amount") or 0))
        paid_uzs[p["order_id"]] = paid_uzs.get(p["order_id"], 0) + (
            int(round(float(p["uzs"]))) if p.get("uzs") is not None else int(round(float(p.get("amount") or 0) * 1000)))
    for p in my_pays:
        paid[p["order_id"]] = money(paid.get(p["order_id"], 0) + (p.get("amount") or 0))
        methods.setdefault(p["order_id"], set()).add(p.get("method", ""))
    pending = [t for t in await S(request).workers.transfers(status="pending") if t.get("from_holder") == holder]
    return web.json_response({
        "worker": {"id": wid, "name": w.get("name", ""), "phone": w.get("phone", "")},
        "cash": await S(request).workers.balance(holder),
        "active": [dict(w_order(k, v), paid_uzs=paid_uzs.get(k, 0),
                        left_uzs=await S(request).workers.remaining_uzs(k, v)) for k, v in active],
        "done": [dict(w_order(k, v), paid_uzs=paid_uzs.get(k, 0), method="+".join(sorted(methods.get(k, set()))),
                      payments=[pay_out(p) for p in my_pays if p["order_id"] == k])
                 for k, v in done[:60]],
        "log": (await S(request).workers.log(holder))[:100],
        "pending_transfer": pending[0] if pending else None,
    })


@routes.post("/api/w/photos")
@requires(ROLE_YIGUVCHI)
async def w_photo_upload(request):
    """Rasm (JPEG/PNG, ≤5 MB) Telegram'ga saqlanadi; ilovaga faqat kalit qaytadi."""
    await S(request).workers.require_self(actor(request))
    ctype = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if ctype not in IMAGE_TYPES:
        raise ServiceError("Faqat JPG yoki PNG rasm yuklash mumkin.")
    if request.content_length and request.content_length > MAX_IMAGE:
        raise ServiceError("Rasm hajmi 5 MB dan oshmasin.")
    # StreamReader.read(n) faqat birinchi bo'lakni qaytaradi (rasm kesilib qolardi) — oxirigacha o'qiymiz
    buf = bytearray()
    async for chunk in request.content.iter_chunked(64 * 1024):
        buf += chunk
        if len(buf) > MAX_IMAGE:
            break
    data = bytes(buf)
    if len(data) > MAX_IMAGE:
        raise ServiceError("Rasm hajmi 5 MB dan oshmasin.")
    if len(data) < 100:
        raise ServiceError("Rasm bo'sh.")
    from aiogram.types import BufferedInputFile
    bot = E(request).n.bot
    try:
        msg = await bot.send_photo(actor(request), BufferedInputFile(data, f"tolov.{IMAGE_TYPES[ctype]}"),
                                   caption="📎 To'lov rasmi ilovaga yuklandi", disable_notification=True)
    except Exception as e:
        log.warning("Rasm Telegram'ga yuklanmadi: %s", e)
        raise ServiceError("Rasmni saqlab bo'lmadi. Botga /start yozing va qayta urinib ko'ring.") from e
    key = await S(request).workers.save_upload(actor(request), msg.photo[-1].file_id)
    return web.json_response({"key": key}, status=201)


@routes.post("/api/w/orders/{oid}/handover")
@requires(ROLE_YIGUVCHI)
async def w_handover(request):
    d = await body(request)
    res = await S(request).workers.handover(
        actor(request), request.match_info["oid"], correct=d.get("correct"), amount=d.get("amount"),
        method=str(d.get("method", "")), note=str(d.get("note", "")), photos=d.get("photos"),
        card_amount=d.get("card_amount"), cash_amount=d.get("cash_amount"))
    await E(request).order_handover(res)
    return web.json_response({"ok": True, "pay_id": res["pay_id"], "correct": res["correct"]})


@routes.post("/api/w/orders/{oid}/defect")
@requires(ROLE_YIGUVCHI)
async def w_defect(request):
    """«Mebelda kamchilik aniqlandi»: qisman olingan pul + kamchilik izohi."""
    d = await body(request)
    res = await S(request).workers.report_defect(
        actor(request), request.match_info["oid"], amount=d.get("amount"), method=str(d.get("method", "naqd")),
        note=str(d.get("note", "")), photos=d.get("photos"))
    await E(request).order_defect(res)
    return web.json_response({"ok": True, "left": res["left"], "left_uzs": res["left"]})


@routes.post("/api/w/orders/{oid}/return")
@requires(ROLE_YIGUVCHI)
async def w_return(request):
    """«Skladga qaytdi» — admin/omborchi tasdiqlaydi."""
    d = await body(request)
    res = await S(request).workers.request_return(actor(request), request.match_info["oid"],
                                                  expense_yes=d.get("expense_yes", False), expense=d.get("expense"),
                                                  note=str(d.get("note", "")))
    await E(request).return_requested(res)
    return web.json_response({"ok": True})


@routes.post("/api/w/pay/{pid}/edit")
@requires(ROLE_YIGUVCHI)
async def w_pay_edit(request):
    """Topshirgandan keyin olingan summani tuzatish — tasdiqlangach kuchga kiradi."""
    d = await body(request)
    res = await S(request).workers.request_edit(actor(request), request.match_info["pid"], amount=d.get("amount"),
                                                note=str(d.get("note", "")))
    await E(request).edit_requested(res)
    return web.json_response({"ok": True})


@routes.post("/api/w/transfer")
@requires(ROLE_YIGUVCHI)
async def w_transfer(request):
    d = await body(request)
    wid, w = await S(request).workers.require_self(actor(request))
    t = await S(request).workers.request_transfer(holder=worker_holder(wid), from_name=w["name"], from_kind="worker",
                                                  from_uid=actor(request), to_role=str(d.get("to", "")),
                                                  amount=d.get("amount"))
    await E(request).transfer_requested(t)
    return web.json_response(t, status=201)


@routes.get("/api/wphoto/{pid}/{idx}")
async def w_photo(request):
    role = request["role"]
    rec = await S(request).workers.payment(request.match_info["pid"])
    if role == ROLE_YIGUVCHI:
        found = await S(request).workers.by_uid(actor(request))
        if not found or found[0] != rec.get("worker_id"):
            raise NotFound("Rasm topilmadi.")
    elif role not in (ROLE_ADMIN, ROLE_OMBORCHI):
        raise NotFound("Rasm topilmadi.")
    photos = rec.get("photos") or []
    idx = to_int(request.match_info["idx"], -1)
    if not 0 <= idx < len(photos):
        raise NotFound("Rasm topilmadi.")
    bot = E(request).n.bot
    f = await bot.get_file(photos[idx])
    buf = io.BytesIO()
    await bot.download_file(f.file_path, buf)
    return web.Response(body=buf.getvalue(), content_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


# ================= admin / omborchi =================
@routes.get("/api/workers")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def workers_list(request):
    summary = await S(request).workers.summary()
    role = request["role"]
    pending = await S(request).workers.transfers(status="pending")
    if role == ROLE_OMBORCHI:
        mine = staff_holder(actor(request))
        summary["staff"] = [s for s in summary["staff"] if s["holder"] == mine]
        pending = [t for t in pending if t.get("to_role") == ROLE_OMBORCHI or t.get("from_holder") == mine]
        summary["my_cash"] = await S(request).workers.balance(mine)
        summary["my_pending"] = next((t for t in pending if t.get("from_holder") == mine), None)
    summary["pending"] = pending
    return web.json_response(summary)


@routes.post("/api/workers")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def worker_create(request):
    d = await body(request)
    wid, rec = await S(request).workers.create(actor(request), str(d.get("name", "")), str(d.get("phone", "")))
    return web.json_response({"id": wid, **rec}, status=201)


@routes.get("/api/workers/{wid}")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def worker_detail(request):
    wid = request.match_info["wid"]
    w = await S(request).workers.get(wid)
    active, done = await S(request).workers.orders_for(wid, days=90)
    return web.json_response({
        "id": wid, **{k: w.get(k) for k in ("name", "phone", "active", "created_at")}, "linked": bool(w.get("uid")),
        "cash": await S(request).workers.balance(worker_holder(wid)),
        "active_orders": [w_order(k, v) for k, v in active],
        "done_orders": [w_order(k, v) for k, v in done[:100]],
        "payments": [pay_out(p) for p in (await S(request).workers.payments(wid=wid))[:100]],
        "log": (await S(request).workers.log(worker_holder(wid)))[:100],
    })


@routes.patch("/api/workers/{wid}")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def worker_update(request):
    d = await body(request)
    active = d.get("active") if isinstance(d.get("active"), bool) else None
    if active is not None and request["role"] != ROLE_ADMIN:
        raise ServiceError("Profilni faqat admin o'chira oladi.")
    w = await S(request).workers.update(actor(request), request.match_info["wid"], name=d.get("name"),
                                        phone=d.get("phone"), active=active)
    return web.json_response(w)


@routes.post("/api/orders/{oid}/assign")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_assign(request):
    d = await body(request)
    oid = request.match_info["oid"]
    o = await S(request).workers.assign(actor(request), oid, str(d.get("worker_id", "")), d.get("fee"))
    await E(request).order_assigned(oid, o, actor(request))
    return web.json_response({"ok": True, "worker_name": o["worker_name"]})


@routes.delete("/api/orders/{oid}/assign")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_unassign(request):
    await S(request).workers.unassign(actor(request), request.match_info["oid"])
    return web.json_response({"ok": True})


@routes.get("/api/orders/{oid}/wpay")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def order_payments(request):
    rows = await S(request).workers.payments(order_id=request.match_info["oid"])
    return web.json_response({"items": [pay_out(p, request["role"] == ROLE_ADMIN) for p in rows]})


@routes.get("/api/approvals")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def approvals(request):
    a = await S(request).workers.approvals()
    pending = await S(request).workers.transfers(status="pending")
    me = f"u_{actor(request)}"
    a["transfers"] = [t for t in pending if t.get("from_holder") != me
                      and (request["role"] == ROLE_ADMIN or t.get("to_role") == ROLE_OMBORCHI)]
    return web.json_response(a)


@routes.post("/api/orders/{oid}/return/resolve")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def return_resolve(request):
    d = await body(request)
    u = request["user"]
    res = await S(request).workers.resolve_return(actor(request), u.full_name or str(u.id), request.match_info["oid"],
                                                  d.get("approve") is True)
    await E(request).return_resolved(res)
    return web.json_response({"ok": True, "status": res["status"]})


@routes.post("/api/orders/{oid}/review/resolve")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def review_resolve(request):
    """«Qoldiq summadagi o'zgarishlar»: tekshirildi (tasdiqlash) yoki sabab bilan rad etish."""
    d = await body(request)
    u = request["user"]
    res = await S(request).workers.resolve_review(actor(request), u.full_name or str(u.id), request.match_info["oid"],
                                                  d.get("approve") is True, reason=str(d.get("reason", "")))
    await E(request).review_resolved(res)
    return web.json_response({"ok": True, "status": res["status"]})


@routes.post("/api/wpay/{pid}/edit/resolve")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def pay_edit_resolve(request):
    d = await body(request)
    u = request["user"]
    res = await S(request).workers.resolve_edit(actor(request), u.full_name or str(u.id), request.match_info["pid"],
                                                d.get("approve") is True, reason=str(d.get("reason", "")))
    await E(request).edit_resolved(res)
    return web.json_response({"ok": True, "status": res["edit_req"]["status"]})


@routes.post("/api/cash/transfers/{tid}/resolve")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def transfer_resolve(request):
    d = await body(request)
    u = request["user"]
    res = await S(request).workers.resolve_transfer(actor(request), request["role"], u.full_name or str(u.id),
                                                    request.match_info["tid"], d.get("approve") is True)
    await E(request).transfer_resolved(res)
    return web.json_response(res)


@routes.get("/api/cash/transfers")
@requires(ROLE_ADMIN)
async def transfers_done(request):
    """Tasdiqlangan topshirishlar (admin tuzatishi uchun), yangilari tepada."""
    rows = await S(request).workers.transfers(status="approved")
    return web.json_response({"items": rows[:40]})


@routes.post("/api/cash/transfers/{tid}/fix")
@requires(ROLE_ADMIN)
async def transfer_fix(request):
    d = await body(request)
    u = request["user"]
    res = await S(request).workers.fix_transfer(actor(request), u.full_name or str(u.id),
                                                request.match_info["tid"], d.get("amount"))
    return web.json_response(res)


@routes.post("/api/cash/transfer")
@requires(ROLE_OMBORCHI)
async def staff_transfer(request):
    """Omborchi o'z kassasidagi pulni adminga topshiradi."""
    d = await body(request)
    u = request["user"]
    t = await S(request).workers.request_transfer(holder=staff_holder(actor(request)), from_name=u.full_name or str(u.id),
                                                  from_kind="omborchi", from_uid=actor(request), to_role=ROLE_ADMIN,
                                                  amount=d.get("amount"))
    await E(request).transfer_requested(t)
    return web.json_response(t, status=201)


@routes.get("/api/cash/{holder}")
@requires(ROLE_ADMIN, ROLE_OMBORCHI)
async def cash_log(request):
    holder = request.match_info["holder"]
    if request["role"] == ROLE_OMBORCHI and holder.startswith("u_") and holder != staff_holder(actor(request)):
        raise NotFound("Topilmadi.")
    if not holder.startswith(("u_", "w_")):
        raise NotFound("Topilmadi.")
    return web.json_response({"balance": await S(request).workers.balance(holder),
                              "log": await S(request).workers.log(holder)})


__all__ = ["MAX_PHOTOS", "WORKER_PATH_PREFIXES", "routes"]
