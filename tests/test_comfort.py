"""Comfort: komplekt va aralash narxlar, bir nechta mebelli (blokli) zakaz."""
from tests.test_web import ADMIN, OMBOR, client, hdr  # noqa: F401 — fixture
from tests.test_workers import DUE, WORKER_UID, make_worker


def blocks(*rows):
    return [dict(zip(("name", "variant", "qty", "price"), r)) for r in rows]


async def mk(c, items, client_name="Comfort", serial="176", **extra):
    return await c.post("/api/orders", headers=hdr(ADMIN), json={"serial": serial, "client_name": client_name,
                                                                 "items": items, "due_date": DUE, **extra})


async def test_comfort_prices_admin_only_and_defaults(client):  # noqa: F811
    r = await client.get("/api/comfort/prices", headers=hdr(OMBOR))
    assert r.status == 403
    items = {i["key"]: i for i in (await (await client.get("/api/comfort/prices", headers=hdr(ADMIN))).json())["items"]}
    assert items["BF07_KOMPLEKT"]["price"] == 342 and items["BF07_KOMPLEKT"]["stock"] == "BF07"
    assert items["BF246_TRYUMO"]["price"] == 75 and not items["BF246_TRYUMO"]["stock"]   # qism omborda sanalmaydi
    assert items["BF752_SHKAF"]["price"] == 134 and items["BF762_SHKAF"]["price"] == 134
    assert items["D100_ALOHIDA"]["price"] == 259
    assert items["50OCHIQ_PRIXOJKA"]["price"] == 75 and items["80ESHIKLI_PRIXOJKA"]["price"] == 95
    assert items["80OCHIQ_PRIXOJKA"]["price"] == 85
    assert "BF762_KROVAT" not in items and "BF244_TRYUMO" not in items   # alohida sotilmaydi
    # admin narxni o'zgartiradi
    r = await client.put("/api/comfort/prices/BF246_TRYUMO", headers=hdr(ADMIN), json={"price": 77})
    assert r.status == 200 and (await r.json())["price"] == 77
    r = await client.put("/api/comfort/prices/BF246_TRYUMO", headers=hdr(OMBOR), json={"price": 1})
    assert r.status == 403


async def test_mixed_order_auto_prices_total_and_stock(client):  # noqa: F811
    services = client.app["services"]
    r = await mk(client, blocks(("BF 07 · krovat", "", 1, None), ("BF 246 · tryumo", "", 1, None),
                                ("Shkaf D 100", "", 1, None), ("BF 07 · tumba", "", 2, None)))
    assert r.status == 201, await r.text()
    o = await r.json()
    assert o["total_price"] == 99 + 75 + 259 + 2 * 18
    assert o["amount"] == 1 and "BF 07 · krovat" in o["product_id"] and "×2" in o["product_id"]
    assert all(i["auto"] for i in o["items"])
    assert (await services.inventory.get("BF07"))["soni"] == 5          # qismlar ombordan ayirilmaydi
    # komplekt — butun mebel: ombordan ayiriladi; qo'lda narx — auto emas
    r = await mk(client, blocks(("BF 07 · komplekt", "Matrasli", 1, None), ("Prixojka 140", "", 1, 140)), serial="177")
    o2 = await r.json()
    assert r.status == 201 and o2["total_price"] == 342 + 140
    assert o2["items"][0]["auto"] is True and o2["items"][1]["auto"] is False
    assert o2["items"][0]["variant"] == "Matrasli"
    assert (await services.inventory.get("BF07"))["soni"] == 4
    # bekor qilinsa — omborga qaytadi
    r = await client.post(f"/api/orders/{o2['id']}/cancel", headers=hdr(ADMIN))
    assert r.status == 200
    assert (await services.inventory.get("BF07"))["soni"] == 5


async def test_blocks_only_for_comfort_and_validation(client):  # noqa: F811
    r = await mk(client, blocks(("BF 07 · krovat", "", 1, None)), client_name="Umid")
    assert r.status == 400 and "Comfort" in (await r.json())["error"]
    r = await mk(client, blocks(("Noma'lum mebel", "", 1, None)))
    assert r.status == 400 and "narxini kiriting" in (await r.json())["error"]
    r = await mk(client, blocks(("Noma'lum mebel", "", 1, 55)))
    assert r.status == 201 and (await r.json())["total_price"] == 55
    r = await mk(client, [], serial="178")
    assert r.status == 400
    r = await mk(client, blocks(("BF 07 · krovat", "", 0, None)), serial="179")
    assert r.status == 400
    # Comfort'da oddiy (bitta mebelli) zakaz eski narx bilan ishlayveradi
    r = await client.post("/api/orders", headers=hdr(ADMIN), json={"serial": "180", "client_name": "Comfort",
                                                                   "product": "BF 07", "amount": 1, "due_date": DUE})
    assert r.status == 201 and (await r.json())["total_price"] == 340


async def test_items_prices_hidden_from_staff_and_worker(client):  # noqa: F811
    r = await mk(client, blocks(("BF 07 · krovat", "", 1, None), ("BF 246 · tryumo", "", 1, None)), collect=500)
    oid = (await r.json())["id"]
    o = await (await client.get(f"/api/orders/{oid}", headers=hdr(OMBOR))).json()
    assert "price" not in o and "total_price" not in o
    assert o["items"] and all("price" not in i and "sum" not in i for i in o["items"])
    wid = await make_worker(client)
    r = await client.post(f"/api/orders/{oid}/assign", headers=hdr(OMBOR), json={"worker_id": wid})
    assert r.status == 200, await r.text()
    me = await (await client.get("/api/w/me", headers=hdr(WORKER_UID))).json()
    wo = next(x for x in me["active"] if x["id"] == oid)
    assert wo["items"] and all("price" not in i for i in wo["items"])
    assert "99" not in str(wo["items"])


async def test_edit_items_recalculates_and_moves_stock(client):  # noqa: F811
    services = client.app["services"]
    r = await mk(client, blocks(("BF 07 · komplekt", "", 1, None)))
    oid = (await r.json())["id"]
    assert (await services.inventory.get("BF07"))["soni"] == 4
    r = await client.patch(f"/api/orders/{oid}", headers=hdr(ADMIN), json={"price": 1})
    assert r.status == 400 and "bloklar" in (await r.json())["error"]
    r = await client.patch(f"/api/orders/{oid}", headers=hdr(ADMIN),
                           json={"items": blocks(("BF 07 · krovat", "", 1, None), ("BF 07 · shkaf", "", 1, 190))})
    assert r.status == 200, await r.text()
    o = await r.json()
    assert o["total_price"] == 99 + 190
    assert (await services.inventory.get("BF07"))["soni"] == 5      # komplekt olib tashlandi — omborga qaytdi
    r = await client.patch(f"/api/orders/{oid}", headers=hdr(OMBOR), json={"items": []})
    assert r.status == 403


async def test_delivered_multi_order_goes_to_debt(client):  # noqa: F811
    services = client.app["services"]
    r = await mk(client, blocks(("BF 07 · krovat", "", 1, None), ("Prixojka 40", "", 1, None)))
    oid = (await r.json())["id"]
    r = await client.post(f"/api/orders/{oid}/deliver", headers=hdr(ADMIN), json={"driver": "Ali", "price": 0})
    assert r.status == 200, await r.text()
    acc = await services.finance.account("Comfort")
    assert acc.to_dict()["debt"] == 99 + 65


async def test_next_serial_suggestion(client):  # noqa: F811
    async def nxt(c="Comfort", who=ADMIN):
        r = await client.get(f"/api/serial/next?client={c}", headers=hdr(who))
        return r.status, (await r.json()).get("serial")

    assert await nxt() == (200, "1")
    assert (await nxt(who=OMBOR))[0] == 403
    for sn in ("98", "100", "99"):
        assert (await mk(client, blocks(("BF 07 · krovat", "", 1, None)), serial=sn)).status == 201
    assert await nxt() == (200, "101")
    assert await nxt("Umid") == (200, "1")          # boshqa diller — o'z raqamlashi
    # eski raqamni (50) qayta yozish eng katta raqamni o'zgartirmaydi
    r = await mk(client, blocks(("BF 07 · krovat", "", 1, None)), serial="50")
    assert r.status == 201
    assert await nxt() == (200, "101")
    # 100-zakaz arxivga o'tsa ham (orders dan chiqsa) raqamlash orqaga ketmaydi
    services = client.app["services"]
    for oid, o in (await services.orders.all()).items():
        if o.get("serial") == "100":
            await services.store.delete(f"orders/{oid}")
    assert await nxt() == (200, "101")
    # tahrirda kattaroq raqam qo'yilsa — keyingisi undan davom etadi
    oid50 = next(k for k, o in (await services.orders.all()).items() if o.get("serial") == "50")
    r = await client.patch(f"/api/orders/{oid50}", headers=hdr(ADMIN), json={"serial": "150"})
    assert r.status == 200, await r.text()
    assert await nxt() == (200, "151")
    # nol bilan yozilgan raqam formati saqlanadi; harfli raqamlar hisobga olinmaydi
    assert (await mk(client, blocks(("BF 07 · krovat", "", 1, None)), serial="A-7")).status == 201
    assert await nxt() == (200, "151")
