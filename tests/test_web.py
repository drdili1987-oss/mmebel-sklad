import json
import time
from datetime import timedelta

import pytest

from mmebel.config import Settings
from mmebel.server import assemble, build_app
from mmebel.store import MemoryStore
from mmebel.utils import now
from mmebel.web.auth import AuthError, sign_init_data, validate_init_data

TOKEN = "123456:TEST-token"
ADMIN, OMBOR, XODIM, DILLER, STRANGER = 1, 2, 3, 4, 5


def settings(**kw) -> Settings:
    base = dict(api_token=TOKEN, firebase_db_url="", firebase_credentials_json="", firebase_credentials_file="",
                public_url="https://example.test", webhook_secret="whsecret", cron_secret="cronsecret", port=0,
                owner_ids=[ADMIN], keep_awake=False, use_polling=False)
    base.update(kw)
    return Settings(**base)


def init_data(uid: int, auth_date: int | None = None, token: str = TOKEN) -> str:
    return sign_init_data({"auth_date": str(auth_date or int(time.time())), "query_id": "AAE",
                           "user": json.dumps({"id": uid, "first_name": f"U{uid}"})}, token)


def hdr(uid: int, **kw) -> dict:
    return {"Authorization": "tma " + init_data(uid, **kw)}


@pytest.fixture
async def client(aiohttp_client):
    store = MemoryStore({
        "users": {str(OMBOR): {"role": "omborchi"}, str(XODIM): {"role": "xodim"},
                  str(DILLER): {"role": "diller", "client_name": "Umid"}},
        "mebellar": {"BF07": {"id": "BF07", "nomi": "BF 07", "narxi": 340, "soni": 5}},
        "fx": {"current": {"rate": 1000, "at": "2026-01-01 00:00", "by": "1"}},   # 1 ming so'm = 1$ — sodda hisob
    })
    s = settings()
    services, bot, dp, scheduler, events = assemble(s, store)

    sent = []

    async def fake_send(chat_id, text, **kw):
        sent.append((chat_id, text))

    bot.send_message = fake_send  # tarmoqqa chiqmaslik uchun
    app = build_app(s, services, bot, dp, scheduler, events)

    async def fake_username():
        return "mmebel_test_bot"

    app["bot_username"] = fake_username
    c = await aiohttp_client(app)
    c.sent = sent
    c.store = store
    return c


# ---------- auth ----------
def test_init_data_validation():
    user = validate_init_data(init_data(42), TOKEN)
    assert user.id == 42
    with pytest.raises(AuthError):
        validate_init_data(init_data(42, token="999:other"), TOKEN)          # boshqa bot imzosi
    with pytest.raises(AuthError):
        validate_init_data(init_data(42, auth_date=int(time.time()) - 90000), TOKEN)  # eskirgan
    tampered = init_data(42).replace("%22id%22%3A+42", "%22id%22%3A+1")
    with pytest.raises(AuthError):
        validate_init_data(tampered, TOKEN)                                  # ID soxtalashtirilgan
    with pytest.raises(AuthError):
        validate_init_data("", TOKEN)


async def test_api_requires_auth(client):
    r = await client.get("/api/me")
    assert r.status == 401
    r = await client.get("/api/me", headers={"Authorization": "tma user=%7B%22id%22%3A1%7D&hash=abc"})
    assert r.status == 401


async def test_mijoz_limited_access(client):
    r = await client.get("/api/me", headers=hdr(STRANGER))   # roli yo'q foydalanuvchi — mijoz
    assert r.status == 200 and (await r.json())["role"] == "mijoz"
    cat = await (await client.get("/api/m/catalog", headers=hdr(STRANGER))).json()
    assert cat["items"] and all("price" not in i for i in cat["items"]) and all(i["qty"] > 0 for i in cat["items"])
    for path in ("/api/orders", "/api/products", "/api/d/orders", "/api/dashboard", "/api/users", "/api/push/test"):
        method = client.post if path == "/api/push/test" else client.get
        assert (await method(path, headers=hdr(STRANGER))).status == 403, path
    assert (await client.get("/api/m/catalog", headers=hdr(OMBOR))).status == 200  # xodim ham ko'ra oladi


async def test_role_permissions(client):
    r = await client.get("/api/me", headers=hdr(ADMIN))
    assert (await r.json())["role"] == "admin"
    assert (await client.get("/api/debts", headers=hdr(OMBOR))).status == 403
    assert (await client.get("/api/users", headers=hdr(XODIM))).status == 403
    assert (await client.post("/api/orders/X/ready", headers=hdr(XODIM))).status == 403
    assert (await client.get("/api/debts", headers=hdr(ADMIN))).status == 200


async def test_prices_hidden_from_non_admin(client):
    r = await client.get("/api/products", headers=hdr(OMBOR))
    assert "price" not in (await r.json())["items"][0]
    r = await client.get("/api/products", headers=hdr(ADMIN))
    assert (await r.json())["items"][0]["price"] == 340


async def test_order_lifecycle_via_api(client):
    due = (now() + timedelta(days=3)).strftime("%Y-%m-%d")
    r = await client.post("/api/orders", headers=hdr(ADMIN),
                          json={"serial": "S1", "client_name": "Umid", "product": "BF 07", "amount": 2, "due_date": due})
    assert r.status == 201, await r.text()
    oid = (await r.json())["id"]
    assert any(cid == DILLER for cid, _ in client.sent)  # dillerga xabar ketdi

    items = (await (await client.get("/api/orders", headers=hdr(XODIM))).json())["items"]
    assert items[0]["id"] == oid and "total_price" not in items[0]

    assert (await client.post(f"/api/orders/{oid}/ready", headers=hdr(OMBOR))).status == 200
    r = await client.post(f"/api/orders/{oid}/deliver", headers=hdr(OMBOR), json={"driver": "Javxar", "price": 6})
    assert r.status == 200
    r = await client.post(f"/api/orders/{oid}/cancel", headers=hdr(OMBOR))
    assert r.status == 409  # yetkazilganni bekor qilib bo'lmaydi

    acc = await (await client.get("/api/accounts/Umid", headers=hdr(ADMIN))).json()
    assert acc["debt"] == 680
    r = await client.post("/api/accounts/Umid/settle", headers=hdr(ADMIN), json={"order_id": oid})
    assert (await r.json())["debt"] == 0


async def test_validation_errors_are_400(client):
    r = await client.post("/api/orders", headers=hdr(ADMIN), json={"serial": "S2", "client_name": "Umid", "product": "BF07",
                                                                   "amount": -1, "due_date": "2020-01-01"})
    assert r.status == 400
    r = await client.post("/api/orders", headers=hdr(ADMIN), data="not json")
    assert r.status == 400
    r = await client.put("/api/products/BF07/qty", headers=hdr(OMBOR), json={"qty": "5"})
    assert r.status == 400


async def test_user_management(client):
    r = await client.post("/api/users", headers=hdr(ADMIN), json={"id": "777", "role": "xodim"})
    assert r.status == 200
    assert (await client.get("/api/me", headers=hdr(777))).status == 200
    r = await client.post("/api/users", headers=hdr(ADMIN), json={"id": str(ADMIN), "role": "xodim"})
    assert r.status == 400  # o'zini tushira olmaydi


async def test_webhook_requires_secret(client):
    r = await client.post("/webhook", json={"update_id": 1})
    assert r.status == 401
    r = await client.post("/webhook", json={"update_id": 1}, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    assert r.status == 401


async def test_cron_requires_secret(client):
    assert (await client.get("/cron/morning")).status == 404
    assert (await client.get("/cron/morning?key=bad")).status == 404
    r = await client.get("/cron/morning", headers={"X-Cron-Secret": "cronsecret"})
    assert r.status == 200
    first = (await r.json())["sent"]
    r = await client.get("/cron/morning", headers={"X-Cron-Secret": "cronsecret"})
    assert first is True and (await r.json())["sent"] is False  # kuniga bir marta


async def test_panel_static_and_headers(client):
    r = await client.get("/panel/")
    assert r.status == 200
    assert "Content-Security-Policy" in r.headers
    assert (await client.get("/panel/static/app.js")).status == 200
    assert (await client.get("/panel/static/../../config.py")).status in (403, 404)


# ---------- mobil ilova kirishi ----------
async def test_app_login_flow(client):
    r = await client.post("/api/auth/start", json={"device": "Android"})
    d = await r.json()
    assert d["bot_link"] == f"https://t.me/mmebel_test_bot?start=login_{d['code']}"
    services = client.server.app["services"]

    # tasdiqlanmaguncha kutadi; noto'g'ri secret bilan hech narsa olinmaydi
    assert (await (await client.post("/api/auth/poll", json={"code": d["code"], "poll_secret": d["poll_secret"]})).json())["status"] == "pending"
    assert (await client.post("/api/auth/poll", json={"code": d["code"], "poll_secret": "wrong"})).status == 404

    await services.sessions.approve(d["code"], OMBOR)
    res = await (await client.post("/api/auth/poll", json={"code": d["code"], "poll_secret": d["poll_secret"]})).json()
    assert res["status"] == "approved"
    token = res["token"]
    # bir martalik
    assert (await client.post("/api/auth/poll", json={"code": d["code"], "poll_secret": d["poll_secret"]})).status == 404

    bearer = {"Authorization": f"Bearer {token}"}
    me = await (await client.get("/api/me", headers=bearer)).json()
    assert me["role"] == "omborchi" and me["id"] == OMBOR
    assert (await client.get("/api/debts", headers=bearer)).status == 403

    # rol olib tashlansa sessiya ham bekor
    await client.post("/api/users", headers=hdr(ADMIN), json={"id": str(OMBOR), "role": "mijoz"})
    assert (await client.get("/api/me", headers=bearer)).status == 401

    assert (await client.get("/api/me", headers={"Authorization": "Bearer fake"})).status == 401


async def test_app_login_rejected_for_non_staff(client):
    d = await (await client.post("/api/auth/start", json={})).json()
    await client.server.app["services"].sessions.approve(d["code"], STRANGER, approve=False)
    res = await (await client.post("/api/auth/poll", json={"code": d["code"], "poll_secret": d["poll_secret"]})).json()
    assert res["status"] == "rejected"


async def test_logout(client):
    services = client.server.app["services"]
    s = await services.sessions.start()
    await services.sessions.approve(s["code"], XODIM)
    token = (await services.sessions.poll(s["code"], s["poll_secret"]))["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert (await client.post("/api/logout", headers=bearer)).status == 200
    assert (await client.get("/api/me", headers=bearer)).status == 401


async def test_session_expiry_is_sliding(client, monkeypatch):
    import mmebel.services.sessions as sess
    services = client.server.app["services"]
    s = await services.sessions.start()
    await services.sessions.approve(s["code"], XODIM)
    token = (await services.sessions.poll(s["code"], s["poll_secret"]))["token"]
    t0 = time.time()
    # 50 kundan keyin foydalanildi -> muddat yangilanadi
    monkeypatch.setattr(sess.time, "time", lambda: t0 + 50 * 86400)
    services.sessions._cache.clear()
    assert await services.sessions.resolve(token) == str(XODIM)
    # yana 50 kun (jami 100 kun, lekin oxirgi foydalanishdan 50) -> hali amal qiladi
    monkeypatch.setattr(sess.time, "time", lambda: t0 + 100 * 86400)
    services.sessions._cache.clear()
    assert await services.sessions.resolve(token) == str(XODIM)
    # 61 kun foydalanilmadi -> tugaydi
    monkeypatch.setattr(sess.time, "time", lambda: t0 + 161 * 86400)
    services.sessions._cache.clear()
    assert await services.sessions.resolve(token) is None


async def test_admin_dashboard_endpoint(client):
    due = (now() + timedelta(days=1)).strftime("%Y-%m-%d")
    await client.post("/api/orders", headers=hdr(ADMIN),
                      json={"serial": "S3", "client_name": "Umid", "product": "BF07", "amount": 2, "due_date": due})
    assert (await client.get("/api/dashboard/full", headers=hdr(OMBOR))).status == 403
    d = await (await client.get("/api/dashboard/full", headers=hdr(ADMIN))).json()
    assert len(d["revenue"]) == 12 and d["revenue"][-1]["revenue"] == 680
    assert len(d["deliveries"]) == 30
    assert {s["key"]: s["count"] for s in d["status"]} == {"prep": 1, "ready": 0, "late": 0}
    assert d["tomorrow"][0]["product_id"] == "BF07"
    assert (await client.get("/panel/dashboard")).status == 200


# ---------- push ----------
class FakeSender:
    def __init__(self):
        self.sent = []
        self.dead = set()

    def send(self, tokens, title, body, sound=None):
        self.sent.append((tuple(tokens), title, body, sound))
        return [t for t in tokens if t in self.dead]


async def test_push_register_and_delivery(client):
    services = client.server.app["services"]
    fake = FakeSender()
    services.push.sender = fake
    tok = "fcm-token-" + "x" * 40
    r = await client.post("/api/push/register", headers=hdr(OMBOR), json={"token": tok, "device": "Pixel"})
    assert r.status == 200 and (await r.json())["enabled"] is True
    # boshqa akkaunt shu telefonda kirsa, token unga o'tadi
    await client.post("/api/push/register", headers=hdr(XODIM), json={"token": tok})
    assert await services.push.tokens_for(OMBOR) == [] and await services.push.tokens_for(XODIM) == [tok]

    due = (now() + timedelta(days=2)).strftime("%Y-%m-%d")
    await client.post("/api/orders", headers=hdr(ADMIN),
                      json={"serial": "S4", "client_name": "Umid", "product": "BF07", "amount": 1, "due_date": due})
    await services.push.drain()
    assert any(tok in t and "Yangi buyurtma" in title and snd == "new" for t, title, _, snd in fake.sent)
    oid = next(iter(await services.orders.all()))

    # tayyor / bekor — o'z ovozi bilan
    fake.sent.clear()
    await client.post(f"/api/orders/{oid}/ready", headers=hdr(ADMIN))
    await services.push.drain()
    assert {snd for _, _, _, snd in fake.sent} == {"ready"}
    fake.sent.clear()
    await client.post(f"/api/orders/{oid}/cancel", headers=hdr(ADMIN))
    await services.push.drain()
    assert {snd for _, _, _, snd in fake.sent} == {"cancel"}

    # sinov tugmasi: tanlangan ovoz, noma'lumi — oddiy ovoz
    fake.sent.clear()
    await client.post("/api/push/test", headers=hdr(XODIM), json={"sound": "ready"})
    await client.post("/api/push/test", headers=hdr(XODIM), json={"sound": "../x"})
    await client.post("/api/push/test", headers=hdr(XODIM))
    assert [snd for _, _, _, snd in fake.sent] == ["ready", None, None]

    # yaroqsiz token o'chiriladi
    fake.dead.add(tok)
    await services.push.notify(XODIM, "t", "b")
    assert await services.push.tokens_for(XODIM) == []
    assert (await client.post("/api/push/register", headers=hdr(XODIM), json={"token": "short"})).status == 400


def test_split_message():
    from mmebel.push import split_message
    t, b = split_message("🔔 Yangi buyurtma!\n\n🆔 X-1\n🧑 Diller: Umid")
    assert t == "🔔 Yangi buyurtma!" and b == "🆔 X-1 · 🧑 Diller: Umid"


# ---------- diller paneli ----------
async def test_diller_api_isolation_and_flow(client):
    services = client.server.app["services"]
    due = (now() + timedelta(days=3)).strftime("%Y-%m-%d")
    # boshqa dillerning buyurtmasi
    await services.orders.create(ADMIN, client_name="Ideal Max", product="BF07", amount=1, due_date=due)
    # diller xodimlar bo'limiga kira olmaydi, xodim diller bo'limiga kira olmaydi
    assert (await client.get("/api/orders", headers=hdr(DILLER))).status == 403
    assert (await client.get("/api/products", headers=hdr(DILLER))).status == 403
    assert (await client.get("/api/d/orders", headers=hdr(OMBOR))).status == 403
    me = await (await client.get("/api/me", headers=hdr(DILLER))).json()
    assert me["role"] == "diller" and me["meta"]["client_name"] == "Umid"

    cat = await (await client.get("/api/d/catalog", headers=hdr(DILLER))).json()
    assert any(i["id"] == "BF07" and i["qty"] == 4 for i in cat["items"])

    r = await client.post("/api/d/orders", headers=hdr(DILLER), json={"product": "BF 07", "amount": 2, "due_date": due})
    assert r.status == 201
    oid = (await r.json())["id"]
    assert any(cid == OMBOR for cid, _ in client.sent)  # omborchiga xabar

    items = (await (await client.get("/api/d/orders", headers=hdr(DILLER))).json())["items"]
    assert [i["id"] for i in items] == [oid]           # Ideal Max buyurtmasi ko'rinmaydi
    assert items[0]["can_cancel"] is True

    # boshqa dillerning buyurtmasini bekor qila olmaydi
    other = next(k for k, v in (await services.orders.all()).items() if v["client_name"] == "Ideal Max")
    assert (await client.post(f"/api/d/orders/{other}/cancel", headers=hdr(DILLER))).status == 400
    assert (await client.post(f"/api/d/orders/{oid}/cancel", headers=hdr(DILLER))).status == 200

    r = await client.post("/api/d/payments", headers=hdr(DILLER), json={"amount": 150})
    assert r.status == 201
    acc = await (await client.get("/api/d/account", headers=hdr(DILLER))).json()
    assert acc["client"] == "Umid" and acc["pending_payments"][0]["amount"] == 150
    s = await (await client.get("/api/d/summary", headers=hdr(DILLER))).json()
    assert s["active"] == 0


async def test_diller_without_company(client):
    await client.post("/api/users", headers=hdr(ADMIN), json={"id": "888", "role": "diller", "client_name": "Comfort"})
    services = client.server.app["services"]
    await services.store.update("users/888", {"client_name": None})
    services.users.invalidate()
    r = await client.get("/api/d/orders", headers=hdr(888))
    assert r.status == 400 and "biriktirilmagan" in (await r.json())["error"]


def test_fcm_payload_sound_channels(monkeypatch):
    from firebase_admin import messaging

    from mmebel.push import FCMSender
    captured = []

    class Resp:
        responses = ()

    monkeypatch.setattr(messaging, "send_each", lambda msgs: captured.extend(msgs) or Resp())
    FCMSender().send(["t1"], "T", "B", "cancel")
    FCMSender().send(["t2"], "T", "B")
    a, b = (m.android.notification for m in captured)
    assert (a.channel_id, a.sound) == ("order_cancel", "buyurtma_bekor") and captured[0].data == {"sound": "cancel"}
    assert (b.channel_id, b.sound, b.default_sound) == ("orders", None, True)


async def test_diller_api_limits(client):
    due = (now() + timedelta(days=3)).strftime("%d.%m.%Y")
    bad_product = await client.post("/api/d/orders", headers=hdr(DILLER),
                                    json={"product": "ANYTHING123", "amount": 1, "due_date": due})
    assert bad_product.status == 400                      # katalogda yo'q mebel — narxsiz zakaz bo'lmaydi
    for amt in (0, 1001, "2.5", True):
        r = await client.post("/api/d/orders", headers=hdr(DILLER), json={"product": "BF 07", "amount": amt, "due_date": due})
        assert r.status == 400, amt
    ok = await client.post("/api/d/orders", headers=hdr(DILLER), json={"product": "BF 07", "amount": 2, "due_date": due})
    assert ok.status == 201
    # tasdiqlanmagan to'lovlar soni cheklangan
    codes = [(await client.post("/api/d/payments", headers=hdr(DILLER), json={"amount": 10})).status for _ in range(4)]
    assert codes == [201, 201, 201, 400]


async def test_product_path_injection_rejected(client):
    r = await client.put("/api/products/BF07%2FSONI/qty", headers=hdr(ADMIN), json={"qty": 1})
    assert r.status == 404
    services = client.server.app["services"]
    assert (await services.inventory.get("BF07"))["soni"] == 5


async def test_auth_limits_by_client_ip(client):
    def hdrs(ip):
        return {"X-Forwarded-For": f"{ip}, 10.0.0.1"}
    codes = [(await client.post("/api/auth/start", headers=hdrs("1.1.1.1"), json={})).status for _ in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429
    # boshqa mijoz (IP) bloklanmaydi — avval hammasi bitta proksi IP si ostida edi
    assert (await client.post("/api/auth/start", headers=hdrs("2.2.2.2"), json={})).status == 200


async def test_order_variant_api(client):
    due = (now() + timedelta(days=2)).strftime("%Y-%m-%d")
    me = await (await client.get("/api/me", headers=hdr(ADMIN))).json()
    assert me["meta"]["variants"] == ["Matrasli", "Kapotli"]
    r = await client.post("/api/orders", headers=hdr(ADMIN), json={"serial": "S5", "client_name": "Umid", "product": "BF07", "amount": 1,
                                                                  "due_date": due, "variant": ["kapotli", "Matrasli"]})
    o = await r.json()
    assert r.status == 201 and o["variant"] == "Matrasli, Kapotli"
    bad = await client.post("/api/orders", headers=hdr(ADMIN), json={"serial": "S6", "client_name": "Umid", "product": "BF07", "amount": 1,
                                                                    "due_date": due, "variant": ["Oltin"]})
    assert bad.status == 400
    d = await client.post("/api/d/orders", headers=hdr(DILLER), json={"product": "BF07", "amount": 1,
                                                                     "due_date": due, "variant": ["Matrasli"]})
    assert d.status == 201 and (await d.json())["variant"] == ""   # diller API variantni qabul qilmaydi


async def test_phone_login_flow(client):
    services = client.server.app["services"]
    sent = client.sent
    await services.users.set_phone(OMBOR, "+998901234567")
    hd = {"X-Forwarded-For": "5.5.5.5"}
    r = await client.post("/api/auth/phone/start", headers=hd, json={"phone": "90 123 45 67", "device": "iPhone Safari"})
    d = await r.json()
    assert r.status == 200 and d["request_id"] and "t.me/" in d["bot_link"]
    msg = next(t for cid, t in sent if cid == OMBOR and "kirish kodi" in t)
    code = msg.split("<code>")[1].split("</code>")[0]
    # qayta yuborish 60 soniyadan oldin — rad
    assert (await client.post("/api/auth/phone/start", headers=hd, json={"phone": "+998901234567"})).status == 409
    bad = await client.post("/api/auth/phone/verify", headers=hd, json={"request_id": d["request_id"], "code": "000000"
                                                                         if code != "000000" else "111111"})
    assert bad.status == 409 and "Qolgan urinishlar: 4" in (await bad.json())["error"]
    ok = await client.post("/api/auth/phone/verify", headers=hd, json={"request_id": d["request_id"], "code": code})
    tok = (await ok.json())["token"]
    me = await client.get("/api/me", headers={"Authorization": f"Bearer {tok}"})
    assert (await me.json())["role"] == "omborchi"
    # kod bir martalik
    assert (await client.post("/api/auth/phone/verify", headers=hd,
                              json={"request_id": d["request_id"], "code": code})).status == 404


async def test_phone_login_unknown_number_and_bruteforce(client):
    hd = {"X-Forwarded-For": "6.6.6.6"}
    r = await client.post("/api/auth/phone/start", headers=hd, json={"phone": "+998935550000"})
    assert r.status == 200                                     # ro'yxatda yo'q raqam ham bir xil javob oladi
    rid = (await r.json())["request_id"]
    codes = []
    for i in range(6):
        x = await client.post("/api/auth/phone/verify", headers=hd, json={"request_id": rid, "code": f"{i:06d}"})
        codes.append(x.status)
    assert 200 not in codes and codes[-1] in (404, 409)
    assert (await client.post("/api/auth/phone/start", headers=hd, json={"phone": "123"})).status == 400


async def test_unread_marks_until_seen(client):
    services = client.server.app["services"]
    due = (now() + timedelta(days=2)).strftime("%Y-%m-%d")
    r = await client.post("/api/orders", headers=hdr(ADMIN), json={"serial": "S7", "client_name": "Umid", "product": "BF07", "amount": 1,
                                                                  "due_date": due})
    oid = (await r.json())["id"]
    for uid in (OMBOR, XODIM, DILLER):                          # xabar olganlarda ajralib turadi
        items = (await (await client.get("/api/unread", headers=hdr(uid))).json())["items"]
        assert items[oid]["kind"] == "new", uid
    assert oid not in (await (await client.get("/api/unread", headers=hdr(ADMIN))).json())["items"]  # o'zi yaratgan
    # o'qildi — oddiy ko'rinishga qaytadi
    await client.post("/api/unread/seen", headers=hdr(OMBOR), json={"ids": [oid]})
    assert (await (await client.get("/api/unread", headers=hdr(OMBOR))).json())["items"] == {}
    # tayyor -> yana belgilanadi (yangi hodisa); bekor -> xodimga ham (endi «Bekor qilingan» bo'limini ko'radi)
    await client.post(f"/api/orders/{oid}/ready", headers=hdr(ADMIN))
    assert (await services.users.unread(OMBOR))[oid]["kind"] == "ready"
    await client.post("/api/unread/seen", headers=hdr(XODIM), json={"all": True})
    await client.post(f"/api/orders/{oid}/cancel", headers=hdr(OMBOR))
    assert (await services.users.unread(XODIM))[oid]["kind"] == "cancel"
    assert (await services.users.unread(ADMIN))[oid]["kind"] == "cancel"
    assert (await services.users.unread(DILLER))[oid]["kind"] == "cancel"
    assert (await client.post("/api/unread/seen", headers=hdr(DILLER), json={"all": True})).status == 200
    assert await services.users.unread(DILLER) == {}
    # eski belgilar tozalanadi
    await services.store.set(f"unread/{OMBOR}/OLD-1", {"kind": "new", "at": "2020-01-01 00:00:00"})
    assert await services.users.cleanup_unread() == 1


async def test_omborchi_adds_only_known_furniture(client):
    r = await client.post("/api/products", headers=hdr(OMBOR), json={"name": "Yangi Divan X", "qty": 3})
    assert r.status == 400 and "bazada yo'q" in (await r.json())["error"]
    r = await client.post("/api/products", headers=hdr(OMBOR), json={"name": "BF 09", "qty": 2})   # modellar ro'yxatida
    assert r.status == 201
    r = await client.post("/api/products", headers=hdr(OMBOR), json={"name": "BF 07", "qty": 4})   # omborda bor
    assert r.status == 201
    r = await client.post("/api/products", headers=hdr(ADMIN), json={"name": "Yangi Divan X", "qty": 1})
    assert r.status == 400 and "narx" in (await r.json())["error"]  # admin: narxsiz saqlanmaydi
    r = await client.post("/api/products", headers=hdr(ADMIN), json={"name": "Yangi Divan X", "qty": 1, "price": 250})
    assert r.status == 201 and (await r.json())["narxi"] == 250  # admin yangi mebel qo'sha oladi


async def test_order_sections_by_role(client):
    from mmebel.utils import now as _now
    services = client.server.app["services"]
    d = lambda n: (_now() + timedelta(days=n)).strftime("%d.%m.%Y")  # noqa: E731
    mk = lambda **kw: services.orders.create(ADMIN, client_name="Umid", amount=1, **kw)  # noqa: E731
    o_today = await mk(product="BF07", due_date=d(0))
    o_tom = await mk(product="BF07", due_date=d(1), variant=["Matrasli"], changed=True)
    o_after = await mk(product="Maxsus divan (oq)", due_date=d(2), custom_price=100, changed=True)
    await mk(product="BF07", due_date=d(3), variant=["Kapotli"])        # variant o'zi «o'zgarishli» emas
    o_ready = await mk(product="BF07", due_date=d(5))
    o_cancel = await mk(product="BF07", due_date=d(5))
    await services.orders.set_ready(ADMIN, o_ready["order_id"])
    await services.orders.cancel(ADMIN, o_cancel["order_id"])

    async def ids(uid, scope):
        r = await (await client.get(f"/api/orders?scope={scope}", headers=hdr(uid))).json()
        return {o["id"] for o in r["items"]}, r

    changed, r = await ids(XODIM, "changed")                   # faqat admin belgilaganlar
    assert changed == {o_tom["order_id"], o_after["order_id"]}
    assert r["counts"]["changed"] == 2 and set(r["counts"]) >= {"today", "tomorrow", "after"}
    assert (await ids(XODIM, "today"))[0] == {o_today["order_id"]}
    assert (await ids(XODIM, "tomorrow"))[0] == {o_tom["order_id"]}
    assert (await ids(XODIM, "after"))[0] == {o_after["order_id"]}
    assert (await ids(XODIM, "ready"))[0] == {o_ready["order_id"]}
    cancelled, r = await ids(XODIM, "cancelled")               # xodim endi bekorlarni ham ko'radi
    assert cancelled == {o_cancel["order_id"]} and all("total_price" not in o for o in r["items"])
    assert (await client.get(f"/api/orders/{o_cancel['order_id']}", headers=hdr(XODIM))).status == 200
    # admin/omborchida kunlik bo'limlar yo'q — so'ralsa «Faol» qaytadi
    _, r = await ids(OMBOR, "today")
    assert r["scope"] == "active" and "today" not in r["counts"]
    assert (await ids(OMBOR, "changed"))[0] == changed


async def test_changed_flag_create_and_edit(client):
    services = client.server.app["services"]
    due = (now() + timedelta(days=2)).strftime("%Y-%m-%d")
    r = await client.post("/api/orders", headers=hdr(ADMIN), json={"serial": "S8", "client_name": "Umid", "product": "BF07", "amount": 1,
                                                                  "due_date": due, "changed": True,
                                                                  "comment": "eni 160 sm"})
    o = await r.json()
    assert o["changed"] is True
    msgs = [t for cid, t in client.sent if cid in (OMBOR, XODIM)]
    assert any("O'ZGARISHLI" in t for t in msgs)              # omborchi/xodim xabarida ajralib turadi
    ids = lambda r: {x["id"] for x in r["items"]}  # noqa: E731
    got = await (await client.get("/api/orders?scope=changed", headers=hdr(OMBOR))).json()
    assert o["id"] in ids(got)
    client.sent.clear()
    await client.patch(f"/api/orders/{o['id']}", headers=hdr(ADMIN), json={"changed": False})
    got = await (await client.get("/api/orders?scope=changed", headers=hdr(XODIM))).json()
    assert o["id"] not in ids(got)
    assert not any(cid == DILLER for cid, _ in client.sent)   # ichki belgi dillerga yuborilmaydi
    # diller o'zgarishli deb belgilay olmaydi
    d = await (await client.post("/api/d/orders", headers=hdr(DILLER), json={"product": "BF07", "amount": 1,
                                                                            "due_date": due, "changed": True})).json()
    assert not (await services.orders.get(d["id"])).get("changed")


async def test_new_model_in_settings_needs_price(client):
    services = client.server.app["services"]
    models = await services.catalog.models()
    r = await client.put("/api/settings/models", headers=hdr(ADMIN), json={"items": models + ["Yangi Model 1"]})
    assert r.status == 400 and "Yangi Model 1" in (await r.json())["error"]
    r = await client.put("/api/settings/models", headers=hdr(ADMIN),
                         json={"items": models + ["Yangi Model 1"], "prices": {"Yangi Model 1": 420}})
    assert r.status == 200
    p = await services.inventory.get("YANGIMODEL1")
    assert p["narxi"] == 420 and p["soni"] == 0
    # eski (narxsiz) modellarni qayta saqlash bloklanmaydi
    assert (await client.put("/api/settings/models", headers=hdr(ADMIN), json={"items": models})).status == 200


async def test_telegram_code_login(client):
    """Ilova -> botga START login_<code> -> bot 6 xonali kod beradi -> ilovada kod kiritiladi."""
    services = client.server.app["services"]
    hd = {"X-Forwarded-For": "6.6.6.6"}
    d = await (await client.post("/api/auth/start", headers=hd, json={"device": "Android"})).json()
    body_ = {"code": d["code"], "poll_secret": d["poll_secret"], "entered": "123456"}
    # bot kod bermaguncha — rad
    assert (await client.post("/api/auth/code/verify", headers=hd, json=body_)).status == 409
    digits, _ = await services.sessions.send_code(d["code"], OMBOR)
    assert len(digits) == 6 and digits.isdigit()
    # begona qurilma (poll_secret noto'g'ri) kod bilan ham kira olmaydi
    assert (await client.post("/api/auth/code/verify", headers=hd,
                              json={**body_, "poll_secret": "wrong", "entered": digits})).status == 404
    wrong = "000000" if digits != "000000" else "111111"
    bad = await client.post("/api/auth/code/verify", headers=hd, json={**body_, "entered": wrong})
    assert bad.status == 409 and "Qolgan urinishlar: 4" in (await bad.json())["error"]
    ok = await client.post("/api/auth/code/verify", headers=hd, json={**body_, "entered": digits})
    tok = (await ok.json())["token"]
    me = await (await client.get("/api/me", headers={"Authorization": f"Bearer {tok}"})).json()
    assert me["id"] == OMBOR
    # bir martalik
    assert (await client.post("/api/auth/code/verify", headers=hd, json={**body_, "entered": digits})).status == 404


async def test_telegram_code_bruteforce_and_resend(client):
    services = client.server.app["services"]
    hd = {"X-Forwarded-For": "7.7.7.7"}
    d = await (await client.post("/api/auth/start", headers=hd, json={})).json()
    first, _ = await services.sessions.send_code(d["code"], OMBOR)
    second, _ = await services.sessions.send_code(d["code"], OMBOR)   # qayta START — yangi kod
    b = {"code": d["code"], "poll_secret": d["poll_secret"]}
    if first != second:   # eski kod endi yaroqsiz
        r = await client.post("/api/auth/code/verify", headers=hd, json={**b, "entered": first})
        assert r.status == 409
    for _ in range(4):
        await client.post("/api/auth/code/verify", headers=hd, json={**b, "entered": "999999"})
    last = await client.post("/api/auth/code/verify", headers=hd, json={**b, "entered": "999999"})
    assert last.status in (404, 409)
    # urinishlar tugagach to'g'ri kod ham ishlamaydi
    assert (await client.post("/api/auth/code/verify", headers=hd, json={**b, "entered": second})).status in (404, 409)


async def test_delete_payment_admin_only(client):
    svc = client.server.app["services"]
    await svc.finance.partial_payment(ADMIN, "Umid", 50)
    hid = (await svc.finance.history("Umid"))[0]["id"]
    for who in (OMBOR,):
        assert (await client.delete(f"/api/accounts/Umid/payments/{hid}", headers=hdr(who))).status == 403
    assert (await client.delete(f"/api/accounts/Umid/payments/{hid}", headers=hdr(ADMIN))).status == 200
    assert await svc.finance.history("Umid") == []
