# -*- coding: utf-8 -*-
"""
Тесты обвязки Фазы 3 (инкремент №1): REST-клиент магазина (Utils/shop_client.py на моках) и новые
таблицы БД shop_restock / shop_keys (Utils/db.py). Сеть не трогается, деньги не тратятся.

Запуск: venv\\Scripts\\python.exe tests\\test_shop.py
"""
import os
import sys
import tempfile
import time
from datetime import datetime

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from Utils.db import Database
from Utils.shop_client import ShopClient, ShopAPIError

FAILS = []


def check(name, cond):
    print(f"[{'OK ' if cond else '!! FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def fresh_db(name):
    path = os.path.join(tempfile.gettempdir(), name)
    for s in ("", "-wal", "-shm"):
        if os.path.exists(path + s):
            os.remove(path + s)
    return Database(path)


# ---------------------------------------------------------------- mock HTTP
class FakeResp:
    def __init__(self, status, payload, bad_json=False):
        self.status_code = status
        self._payload = payload
        self._bad = bad_json

    def json(self):
        if self._bad:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    """Отдаёт заранее заданный ответ по (method, path). handler(method, url, params, json)->FakeResp|raise."""
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, headers=None, params=None, json=None, timeout=None, proxies=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "params": params, "json": json})
        return self.handler(method, url, params, json)


def test_client():
    print("=== shop_client (моки) ===")

    def ok_handler(method, url, params, json):
        if url.endswith("/api/profile/me"):
            return FakeResp(200, {"success": True, "user": {"id": 1, "balance": "123.45"}})
        if "/api/store/positions/42" in url:
            return FakeResp(200, {"success": True, "position": {"id": 42, "name": "660 UC",
                                                                "price": 5.5, "products_available": 10}})
        if url.endswith("/api/store/positions/purchase"):
            if json["position_id"] == 99:   # позиция «под заказ»: products пуст, order_id сверху
                return FakeResp(200, {"success": True, "order_id": "ORD/1",
                                      "purchase": {"id": 8, "quantity": json["quantity"], "products": []}})
            return FakeResp(200, {"success": True, "purchase": {"id": 7, "quantity": json["quantity"],
                                                                "products": ["KEY-1", "KEY-2"]}})
        if url.endswith("/api/orders/ORD%2F1"):
            return FakeResp(200, {"success": True, "order_id": "ORD/1", "status": "completed",
                                  "items": [{"position_id": 99, "quantity": 1, "status": "completed",
                                             "unit_price": 1.5, "products": ["OD-KEY"]}]})
        if url.endswith("/api/store/catalog"):
            return FakeResp(200, {"success": True, "positions": [{"id": 42, "name": "660 UC"}], "total": 1})
        return FakeResp(404, {"success": False, "code": "not_found", "detail": "no"})

    sess = FakeSession(ok_handler)
    c = ShopClient("https://wholesale.dpgame.shop/", "TOKEN123", session=sess)

    user = c.get_me()
    check("get_me -> user.balance", user.get("balance") == "123.45")
    check("X-API-Key заголовок передан", sess.calls[-1]["headers"].get("X-API-Key") == "TOKEN123")
    check("base_url без хвостового /", sess.calls[-1]["url"] == "https://wholesale.dpgame.shop/api/profile/me")

    pos = c.get_position(42)
    check("get_position -> price", pos.get("price") == 5.5)
    check("get_position -> сток магазина", pos.get("products_available") == 10)

    pur = c.purchase(42, quantity=3)
    check("purchase -> коды выданы", pur.get("products") == ["KEY-1", "KEY-2"])
    check("purchase -> POST с quantity в теле", sess.calls[-1]["json"] == {"position_id": 42, "quantity": 3})

    cat = c.search_catalog("UC")
    check("search_catalog -> список позиций", isinstance(cat, list) and cat[0]["id"] == 42)

    od = c.purchase(99, quantity=1)
    check("purchase под заказ -> products пуст, order_id проброшен",
          od.get("products") == [] and od.get("order_id") == "ORD/1" and od.get("id") == 8)
    check("purchase обычный -> order_id отсутствует", "order_id" not in pur)
    order = c.get_order("ORD/1")
    check("get_order -> статус и коды в items (order_id экранирован в URL)",
          order.get("status") == "completed" and order["items"][0]["products"] == ["OD-KEY"])

    # прикладная ошибка (success=false / HTTP>=400) -> ShopAPIError с кодом, БЕЗ ретраев
    def err_handler(method, url, params, json):
        return FakeResp(403, {"success": False, "code": "insufficient_balance", "detail": "no money"})
    ec = ShopClient("https://x", "T", session=FakeSession(err_handler))
    try:
        ec.purchase(1)
        check("прикладная ошибка -> ShopAPIError", False)
    except ShopAPIError as e:
        check("прикладная ошибка -> ShopAPIError", True)
        check("ShopAPIError.code разобран", e.code == "insufficient_balance")

    # сетевая ошибка -> ретраи исчерпаны -> ShopAPIError network_error
    def net_handler(method, url, params, json):
        raise requests.ConnectionError("boom")
    nc = ShopClient("https://x", "T", session=FakeSession(net_handler), attempts=1)
    try:
        nc.get_me()
        check("сетевая ошибка -> ShopAPIError", False)
    except ShopAPIError as e:
        check("сетевая ошибка -> ShopAPIError", True)
        check("сетевая ошибка -> code network_error", e.code == "network_error")

    # MONEY-SAFETY: POST /purchase при сетевом сбое НЕ ретраится (иначе двойное списание,
    # если сервер уже провёл покупку, а ответ потерялся)
    psess = FakeSession(net_handler)
    pc = ShopClient("https://x", "T", session=psess, attempts=3)
    try:
        pc.purchase(1, 5)
        check("purchase net-fail -> ShopAPIError", False)
    except ShopAPIError as e:
        check("purchase net-fail -> ShopAPIError network_error", e.code == "network_error")
    check("purchase: ровно ОДНА попытка (без ретраев)", len(psess.calls) == 1)

    # GET-ретраи при этом сохранились
    gsess = FakeSession(net_handler)
    gc2 = ShopClient("https://x", "T", session=gsess, attempts=2)
    try:
        gc2.get_me()
    except ShopAPIError:
        pass
    check("GET: сетевые ретраи работают (2 попытки)", len(gsess.calls) == 2)

    # list_purchases (история покупок — для сверки потерянных ответов)
    def hist_handler(method, url, params, json):
        if url.endswith("/api/store/purchases"):
            return FakeResp(200, {"success": True, "total": 1, "purchases": [
                {"id": 7, "position": {"id": 42}, "quantity": 2, "total_price": 1.0,
                 "created_at": "2026-07-05T10:00:00Z"}]})
        return FakeResp(404, {"success": False, "code": "not_found", "detail": "no"})
    hc = ShopClient("https://x", "T", session=FakeSession(hist_handler))
    hist = hc.list_purchases()
    check("list_purchases -> история", len(hist) == 1 and hist[0]["id"] == 7)


def test_db():
    print("\n=== БД: shop_restock / shop_keys ===")
    db = fresh_db("vtx_test_shop.db")

    # --- shop_restock ---
    check("нет строки рестока -> None", db.get_shop_restock(111) is None)
    db.set_shop_restock(111, position_id=42, min_stock=5, buy_restock=100, units_per_sale=1)
    row = db.get_shop_restock(111)
    check("set_shop_restock создал строку", row is not None and row["position_id"] == 42)
    check("min_stock сохранён", row["min_stock"] == 5)
    check("buy_restock сохранён", row["buy_restock"] == 100)
    check("restock_enabled по умолчанию 0", row["restock_enabled"] == 0)

    # апдейт частичный + не в списке enabled (restock_enabled ещё 0)
    check("не enabled -> не в списке рестока", db.list_shop_restock_enabled() == [])
    db.set_shop_restock(111, restock_enabled=1)
    row = db.get_shop_restock(111)
    check("частичный апдейт: enabled=1", row["restock_enabled"] == 1)
    check("частичный апдейт НЕ затёр position_id", row["position_id"] == 42)
    enabled = db.list_shop_restock_enabled()
    check("enabled + позиция -> в списке", len(enabled) == 1 and enabled[0]["lot_id"] == 111)

    # лот с включённым рестоком, но без позиции -> НЕ в списке (нечего докупать)
    db.set_shop_restock(222, restock_enabled=1)
    check("enabled без position_id -> не в списке", len(db.list_shop_restock_enabled()) == 1)

    db.set_shop_restock(111, position_id="")   # очистка позиции -> NULL
    check("очистка position_id -> NULL", db.get_shop_restock(111)["position_id"] is None)

    check("delete_shop_restock True", db.delete_shop_restock(111) is True)
    check("delete_shop_restock: строки нет", db.get_shop_restock(111) is None)

    # --- shop_keys (буфер) ---
    check("нет ключей -> 0", db.count_undelivered_keys(111) == 0)
    n = db.add_shop_keys(111, 42, 7, ["KEY-1", "KEY-2", "", "  ", "KEY-3"])
    check("add_shop_keys игнорит пустые", n == 3)
    check("count_undelivered = 3", db.count_undelivered_keys(111) == 3)
    keys = db.get_undelivered_keys(111)
    check("get_undelivered в порядке вставки", [k["code"] for k in keys] == ["KEY-1", "KEY-2", "KEY-3"])
    check("purchase_id сохранён", keys[0]["purchase_id"] == 7)

    # частичная выдача: помечаем 2 из 3
    db.mark_shop_keys_delivered([keys[0]["id"], keys[1]["id"]])
    check("после выдачи 2 -> осталось 1", db.count_undelivered_keys(111) == 1)
    check("остался последний код", db.get_undelivered_keys(111)[0]["code"] == "KEY-3")

    # ключи другого лота не мешаются
    db.add_shop_keys(999, 50, 8, ["OTHER-1"])
    check("буфер по лотам изолирован", db.count_undelivered_keys(111) == 1 and db.count_undelivered_keys(999) == 1)
    check("get_undelivered без лота -> все", len(db.get_undelivered_keys()) == 2)

    # --- закупочная цена ключей (для авто-цены) ---
    db.add_shop_keys(555, 42, 70, ["C1", "C2"], unit_cost=2.9)
    db.add_shop_keys(555, 42, 71, ["C3"], unit_cost=2.4)
    mc, allk = db.get_stock_costs(555, ["C1", "C3"])
    check("stock_costs: max по строкам в продаже", mc == 2.9 and allk is True)
    mc2, allk2 = db.get_stock_costs(555, ["C3"])
    check("stock_costs: дорогой продан -> max 2.4", mc2 == 2.4 and allk2 is True)
    mc3, allk3 = db.get_stock_costs(555, ["C3", "UNKNOWN"])
    check("stock_costs: неизвестная строка -> all_known False", mc3 == 2.4 and allk3 is False)
    check("stock_costs: пустой сток -> (None, True)", db.get_stock_costs(555, []) == (None, True))

    # --- интенты покупок (журнал «деньги в полёте») ---
    check("count_purchase_keys по покупке", db.count_purchase_keys(7) == 3)
    iid = db.add_purchase_intent(111, 42, 5)
    check("интент открыт", db.count_open_purchase_intents(111) == 1)
    check("get_open: интент виден", len(db.get_open_purchase_intents()) == 1)
    db.set_purchase_intent(iid, "done", purchase_id=777)
    check("интент done -> закрыт", db.count_open_purchase_intents(111) == 0)
    check("known_purchase_ids: буфер + интенты", {7, 8, 777} <= db.known_purchase_ids())
    iid2 = db.add_purchase_intent(111, 42, 5)
    db.set_purchase_intent(iid2, "failed")
    check("интент failed -> закрыт", db.count_open_purchase_intents(111) == 0)
    iid3 = db.add_purchase_intent(111, 42, 5)
    db.set_purchase_intent(iid3, "orphan", purchase_id=888)
    check("интент orphan -> считается открытым", db.count_open_purchase_intents(111) == 1)
    db.set_purchase_intent(iid3, "done")
    check("orphan закрыт, purchase_id сохранён",
          db.count_open_purchase_intents(111) == 0 and 888 in db.known_purchase_ids())
    iid4 = db.add_purchase_intent(111, 42, 5)
    db.set_purchase_intent(iid4, "awaiting", purchase_id=778, order_id="ORD-77")
    aw = db.get_open_purchase_intents(111)
    check("интент awaiting -> открыт, order_id/purchase_id сохранены",
          len(aw) == 1 and aw[0]["order_id"] == "ORD-77" and aw[0]["purchase_id"] == 778)
    db.set_purchase_intent(iid4, "done")
    check("awaiting -> done: закрыт, purchase_id известен",
          db.count_open_purchase_intents(111) == 0 and 778 in db.known_purchase_ids())

    # --- межпроцессный замок лота (демпер vs ресток) ---
    check("замок взят", db.acquire_lot_lock(111, "dumper") is True)
    check("чужой замок не взять", db.acquire_lot_lock(111, "restock") is False)
    check("свой замок перехватывается (после падения без release)",
          db.acquire_lot_lock(111, "dumper") is True)
    db.release_lot_lock(111, "dumper")
    check("после release берётся другим владельцем", db.acquire_lot_lock(111, "restock") is True)
    # Протухание судит ttl ДЕРЖАТЕЛЯ: короткий ttl захватчика НЕ крадёт живой чужой замок
    check("живой чужой замок не крадётся коротким ttl захватчика",
          db.acquire_lot_lock(111, "dumper", ttl=-999) is False)
    # ...а замок, истёкший по СОБСТВЕННОМУ ttl, перехватывается
    import sqlite3 as _sq
    _c = _sq.connect(db.path)
    _c.execute("UPDATE lot_locks SET expires_ts = 1 WHERE lot_id = 111;")
    _c.commit(); _c.close()
    check("истёкший по своему ttl замок перехватывается", db.acquire_lot_lock(111, "dumper") is True)
    db.release_lot_lock(111, "dumper")


class _FakeShop:
    """Мок магазина: position_id -> price; errors -> позиции с ShopAPIError; charges — сколько раз
    РЕАЛЬНО списаны деньги; history — история покупок (для list_purchases/get_purchase — сверка).
    purchase_network_fail: 'lost' — сеть упала ДО покупки (денег нет), 'committed' — сервер провёл
    покупку, но ответ потерялся (классика двойного списания), 'http5xx' — бэкенд провёл покупку,
    а шлюз вернул 504 (тот же риск, но ошибка приходит как HTTP-ответ, а не как сетевая)."""
    def __init__(self, prices, errors=(), balance="100", purchase_error=None,
                 purchase_network_fail=None, on_demand=(), order_polls=1, order_outcome="completed"):
        self.prices = dict(prices)
        self.errors = set(errors)
        self.balance = balance
        self.purchase_error = purchase_error   # код ShopAPIError на purchase, или None
        self.purchase_network_fail = purchase_network_fail
        # Позиции «под заказ»: purchase отдаёт order_id и пустые products; коды появляются в заказе
        # на order_polls-м опросе get_order (order_outcome: completed | failed | stuck).
        self.on_demand = set(on_demand)
        self.order_polls = order_polls
        self.order_outcome = order_outcome
        self.orders = {}          # order_id -> {"rec": покупка с кодами, "polls": число опросов}
        self.order_calls = 0
        self.stock = {}           # position_id -> products_available (по умолчанию 100)
        self.position_calls = 0
        self.purchase_calls = 0
        self.refunds = 0
        self.history = []
        self.charges = 0
        self._pid = 1000

    def get_position(self, position_id):
        self.position_calls += 1
        if position_id in self.errors:
            raise ShopAPIError(500, "boom", "err")
        return {"id": position_id, "name": f"POS{position_id}",
                "price": self.prices.get(position_id),
                "products_available": self.stock.get(position_id, 100)}

    def search_catalog(self, q, limit=10, offset=0):
        return [{"id": pid, "name": f"POS{pid}", "price": pr, "products_available": 100}
                for pid, pr in self.prices.items()]

    def get_me(self):
        return {"balance": self.balance}

    def purchase(self, position_id, quantity=1):
        self.purchase_calls += 1
        if self.purchase_error:
            raise ShopAPIError(400, self.purchase_error, "err")
        if self.purchase_network_fail == "lost":
            raise ShopAPIError(None, "network_error", "timeout before commit")
        self._pid += 1
        self.charges += 1
        rec = {"id": self._pid, "position": {"id": position_id}, "quantity": quantity,
               "total_price": (self.prices.get(position_id) or 0) * quantity,
               "created_at": datetime.now().isoformat(),
               "products": [f"K{position_id}-{self._pid}-{i}" for i in range(quantity)]}
        self.history.append(rec)
        if self.purchase_network_fail == "committed":
            raise ShopAPIError(None, "network_error", "timeout after commit")
        if self.purchase_network_fail == "http5xx":
            raise ShopAPIError(504, None, "gateway timeout after commit")
        if position_id in self.on_demand:
            order_id = f"ORD-{self._pid}"
            self.orders[order_id] = {"rec": dict(rec), "polls": 0}
            rec["products"] = []                       # в истории кодов пока нет
            return dict(rec, order_id=order_id)
        return dict(rec)

    def get_order(self, order_id):
        self.order_calls += 1
        o = self.orders.get(order_id)
        if o is None:
            raise ShopAPIError(404, "not_found", "no order")
        o["polls"] += 1
        rec = o["rec"]
        item = {"position_id": rec["position"]["id"], "quantity": rec["quantity"],
                "unit_price": self.prices.get(rec["position"]["id"]), "status": "completed", "products": []}
        if o["polls"] < self.order_polls or self.order_outcome == "stuck":
            return {"order_id": order_id, "status": "processing", "items": [item]}
        if self.order_outcome == "failed":
            if not o.get("refunded"):
                o["refunded"] = True
                self.refunds += 1
            item["status"] = "failed"
            return {"order_id": order_id, "status": "failed", "items": [item]}
        item["products"] = list(rec["products"])
        for h in self.history:                          # коды теперь видны и в карточке покупки
            if h["id"] == rec["id"]:
                h["products"] = list(rec["products"])
        return {"order_id": order_id, "status": "completed", "items": [item],
                "total_price": rec["total_price"]}

    def list_purchases(self, limit=50, offset=0):
        out = [{k: v for k, v in p.items() if k != "products"} for p in reversed(self.history)]
        return out[offset:offset + limit]

    def get_purchase(self, purchase_id):
        for p in self.history:
            if p["id"] == purchase_id:
                return dict(p)
        raise ShopAPIError(404, "not_found", "no")


class _FakeLot:
    """Мок LotFields: живой словарь fields + свойства active/price + edit_fields.
    offer_id/csrf_token — как в реальной полной форме offerEdit (страховка _fields_complete)."""
    def __init__(self, lot_id, secrets="", auto_delivery="on", active=True, price=None,
                 complete_form=True, title=None):
        self.lot_id = lot_id
        self.fields = {"secrets": secrets, "auto_delivery": auto_delivery}
        if complete_form:
            self.fields.update({"offer_id": str(lot_id), "csrf_token": "tok"})
        if title:
            self.fields["fields[summary][ru]"] = title
        self.active = active
        self.price = price

    def edit_fields(self, d):
        self.fields.update(d)


class _FakeAccount:
    """Мок FunPay: secrets/цена коммитятся ТОЛЬКО при успешном save_lot; get_lot_fields отдаёт
    свежий лот (как реальный re-read страницы). Точно моделирует потерю записи при сбое save."""
    def __init__(self, secrets_by_lot, auto_delivery=True, save_error=False, missing=(),
                 prices_by_lot=None, silent_drop=False, broken_form=False, titles_by_lot=None):
        self.secrets = {int(k): v for k, v in secrets_by_lot.items()}
        self.lot_prices = {int(k): v for k, v in (prices_by_lot or {}).items()}
        self.titles = {int(k): v for k, v in (titles_by_lot or {}).items()}
        self.auto_delivery = auto_delivery
        self.save_error = save_error
        self.silent_drop = silent_drop   # FunPay «принял» save (без ошибки), но НЕ применил форму
        self.broken_form = broken_form   # страница формы отдалась урезанной (без offer_id/csrf)
        self.missing = set(int(x) for x in missing)
        self.save_calls = 0
        self.fetch_calls = 0

    def get_lot_fields(self, lot_id):
        self.fetch_calls += 1
        lid = int(lot_id)
        if lid in self.missing:
            return None
        return _FakeLot(lid, secrets=self.secrets.get(lid, ""),
                        auto_delivery="on" if self.auto_delivery else "", active=True,
                        price=self.lot_prices.get(lid), complete_form=not self.broken_form,
                        title=self.titles.get(lid))

    def save_lot(self, lot_fields):
        self.save_calls += 1
        if self.save_error:
            raise RuntimeError("save failed")
        if self.silent_drop:
            return   # «успех» без применения — как реальный тихий отказ FunPay
        self.secrets[int(lot_fields.lot_id)] = lot_fields.fields.get("secrets", "")
        self.lot_prices[int(lot_fields.lot_id)] = lot_fields.price


def _lines(s):
    return [x for x in (s or "").split("\n") if x.strip()]


class TG:
    """Мок Telegram: записывает отправленные уведомления как (notification_type, text)."""
    def __init__(self):
        self.sent = []

    def send_notification(self, text, notification_type=None, **kw):
        self.sent.append((notification_type, text))


class _FakeV:
    def __init__(self, db, shop, account=None, telegram=None, shop_cfg=None):
        self.db = db
        self.shop = shop
        self.account = account
        self.telegram = telegram
        if shop_cfg is not None:
            self.MAIN_CFG = {"Shop": dict(shop_cfg)}


def test_sync():
    print("\n=== shop_sync.sync_prices (Часть B, мок магазина) ===")
    from Utils import shop_sync
    db = fresh_db("vtx_test_shopsync.db")

    # лот 100 -> позиция 67 (0.001), СТРОКА ДЕМПИНГА есть -> цена запишется
    db.set_shop_restock(100, position_id=67)
    db.add_dumping_lot(100)
    # лот 200 -> позиция 68 (5.5), строки демпинга НЕТ -> пропуск (писать некуда)
    db.set_shop_restock(200, position_id=68)
    # лот 300 -> ресток без позиции -> не в list_shop_mapped
    db.set_shop_restock(300, restock_enabled=1)

    shop = _FakeShop({67: 0.001, 68: 5.5})
    v = _FakeV(db, shop)

    updated = shop_sync.sync_prices(v)
    check("sync: обновлён 1 лот (со строкой демпинга)", updated == 1)
    check("sync: product_price записан из магазина", db.get_dumping_lot(100)["product_price"] == "0.001")
    check("sync: лот без строки демпинга пропущен", db.get_dumping_lot(200) is None)
    check("sync: незамапленный лот не трогается", db.get_dumping_lot(300) is None)

    # идемпотентность (epsilon): та же цена -> 0 обновлений
    check("sync: цена не изменилась -> 0 обновлений", shop_sync.sync_prices(v) == 0)

    # изменилась цена магазина -> перезапись
    shop.prices[67] = 0.002
    check("sync: новая цена -> обновление", shop_sync.sync_prices(v) == 1)
    check("sync: product_price обновлён", db.get_dumping_lot(100)["product_price"] == "0.002")

    # ошибка позиции не роняет проход
    db.set_shop_restock(400, position_id=99)
    db.add_dumping_lot(400)
    check("sync: ошибка позиции не роняет проход", shop_sync.sync_prices(_FakeV(db, _FakeShop({67: 0.002}, errors=[99]))) == 0)

    # нулевая/битая цена пропускается (защита от обвала порога)
    check("sync: нулевая цена пропущена", shop_sync.sync_prices(_FakeV(db, _FakeShop({67: 0}))) == 0)
    check("sync: цена после нулевой не затёрта", db.get_dumping_lot(100)["product_price"] == "0.002")


def test_price_floor():
    print("\n=== shop_sync: пол цены (защита от продажи в минус, лоты вне демпера) ===")
    from Utils import shop_sync

    # формула безубытка (как в демпере): закупка * наценка / 0.94, вверх до копеек
    check("floor: 2.65 +10% -> 3.11", shop_sync._min_lot_price(2.65, "10") == 3.11)
    check("floor: без наценки -> чистый безубыток 2.82", shop_sync._min_lot_price(2.65, "") == 2.82)
    check("floor: наценка None -> безубыток", shop_sync._min_lot_price(2.65, None) == 2.82)

    # 1) sync_prices поднимает цену лота ВНЕ демпера (enabled=0), когда она ниже безубытка
    db = fresh_db("vtx_test_floor1.db")
    L = 800
    db.set_shop_restock(L, position_id=67)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "0")
    db.set_dumping_field(L, "markup", "10")
    acc = _FakeAccount({L: "K1\nK2"}, prices_by_lot={L: 2.0})
    tg = TG()
    v = _FakeV(db, _FakeShop({67: 2.65}), account=acc, telegram=tg)
    shop_sync.sync_prices(v)
    check("floor: цена поднята до безубытка 3.11", acc.lot_prices[L] == 3.11)
    check("floor: product_price тоже записан", db.get_dumping_lot(L)["product_price"] == "2.65")
    check("floor: уведомление о поднятии", any("поднята" in t for _, t in tg.sent))
    check("floor: secrets не тронуты", _lines(acc.secrets[L]) == ["K1", "K2"])
    saves = acc.save_calls
    shop_sync.sync_prices(v)
    check("floor: идемпотентно (повтор без save)", acc.save_calls == saves)

    # 2) лот В демпере (enabled=1) не трогаем — пол держит сам демпер
    db = fresh_db("vtx_test_floor2.db")
    L = 801
    db.set_shop_restock(L, position_id=67)
    db.add_dumping_lot(L)                       # enabled=1 по умолчанию
    db.set_dumping_field(L, "markup", "10")
    acc = _FakeAccount({L: ""}, prices_by_lot={L: 2.0})
    v = _FakeV(db, _FakeShop({67: 2.65}), account=acc, telegram=TG())
    shop_sync.sync_prices(v)
    check("floor: демперский лот не тронут", acc.lot_prices[L] == 2.0 and acc.save_calls == 0)

    # 3) АВТО-СНИЖЕНИЕ: сток пуст (всё продано), закупка ниже -> цена опускается до cost-plus
    db = fresh_db("vtx_test_floor3.db")
    L = 802
    db.set_shop_restock(L, position_id=67)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "0")
    acc = _FakeAccount({L: ""}, prices_by_lot={L: 5.0})
    tg = TG()
    v = _FakeV(db, _FakeShop({67: 2.65}), account=acc, telegram=tg)
    shop_sync.sync_prices(v)
    check("автоцена: пустой сток -> цена снижена до cost-plus (2.82)", acc.lot_prices[L] == 2.82)
    check("автоцена: уведомление о снижении", any("снижена" in t for _, t in tg.sent))
    saves = acc.save_calls
    shop_sync.sync_prices(v)
    check("автоцена: снижение идемпотентно", acc.save_calls == saves)

    # 3а) СТОКИ: дорогие непроданные ключи блокируют снижение, после их продажи цена опускается
    db = fresh_db("vtx_test_floor3a.db")
    L = 805
    db.set_shop_restock(L, position_id=67)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "0")
    db.set_dumping_field(L, "markup", "10")
    db.add_shop_keys(L, 67, 11, ["OLD-1", "OLD-2"], unit_cost=2.9)   # куплены по 2.9
    db.add_shop_keys(L, 67, 12, ["NEW-1", "NEW-2"], unit_cost=2.4)   # докуплены по 2.4
    # цена 3.40 = безубыток от 2.9 (+10%); закупка уже 2.4, но дорогие OLD ещё в продаже
    acc = _FakeAccount({L: "OLD-1\nOLD-2\nNEW-1\nNEW-2"}, prices_by_lot={L: 3.40})
    v = _FakeV(db, _FakeShop({67: 2.4}), account=acc, telegram=TG())
    shop_sync.sync_prices(v)
    check("стоки: дорогие ключи в продаже -> цена НЕ снижена", acc.lot_prices[L] == 3.40)
    # OLD-ключи проданы (FunPay выдаёт сверху) -> в secrets только дешёвые -> снижаем
    acc.secrets[L] = "NEW-1\nNEW-2"
    shop_sync.sync_prices(v)
    check("стоки: дорогие проданы -> цена снижена до cost-plus(2.4)=2.81",
          acc.lot_prices[L] == 2.81)

    # 3б) неизвестная закупка (ручной ключ) блокирует снижение, но не мешает повышению
    db = fresh_db("vtx_test_floor3b.db")
    L = 806
    db.set_shop_restock(L, position_id=67)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "0")
    acc = _FakeAccount({L: "MANUAL-KEY"}, prices_by_lot={L: 5.0})
    v = _FakeV(db, _FakeShop({67: 2.65}), account=acc, telegram=TG())
    shop_sync.sync_prices(v)
    check("неизвестный ключ: снижение заблокировано", acc.lot_prices[L] == 5.0)
    acc.lot_prices[L] = 1.0    # цена ниже безубытка
    shop_sync.sync_prices(v)
    check("неизвестный ключ: повышение работает", acc.lot_prices[L] == 2.82)

    # 4) при дозакупе цена поднимается ТЕМ ЖЕ save_lot, что дописывает ключи
    db = fresh_db("vtx_test_floor4.db")
    L = 803
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=2)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "0")
    db.set_dumping_field(L, "markup", "10")
    acc = _FakeAccount({L: ""}, prices_by_lot={L: 2.0})
    tg = TG()
    v = _FakeV(db, _FakeShop({67: 2.65}), account=acc, telegram=tg)
    shop_sync.restock_lots(v)
    check("floor@restock: ключи дописаны", len(_lines(acc.secrets[L])) == 2)
    check("floor@restock: цена поднята в том же save", acc.lot_prices[L] == 3.11)
    check("floor@restock: уведомление о поднятии при дозакупе",
          any("дозакупе" in t for _, t in tg.sent))


def test_panel():
    print("\n=== shop_cp (панель маппинга, чистая логика) ===")
    from tg_bot import shop_cp, CBT
    db = fresh_db("vtx_test_shoppanel.db")

    check("parse_int валид", shop_cp.parse_int("5", minv=0) == 5)
    check("parse_int < minv -> None", shop_cp.parse_int("0", minv=1) is None)
    check("parse_int мусор -> None", shop_cp.parse_int("abc") is None)

    # bind при выключенном магазине -> отказ, ничего не сохраняем
    ok, txt = shop_cp.bind_position(_FakeV(db, None), 500, "67")
    check("bind: магазин выключен -> отказ", ok is False and "выключ" in txt.lower())
    check("bind: при выключенном ничего не сохранил", db.get_shop_restock(500) is None)

    # bind с магазином: валидная позиция
    v = _FakeV(db, _FakeShop({67: 0.001}))
    ok, txt = shop_cp.bind_position(v, 500, "67")
    check("bind: валидная позиция -> ok", ok is True)
    check("bind: position_id сохранён", db.get_shop_restock(500)["position_id"] == 67)

    # bind: несуществующая позиция / мусор
    check("bind: ошибка позиции -> отказ", shop_cp.bind_position(_FakeV(db, _FakeShop({}, errors=[99])), 500, "99")[0] is False)
    check("bind: мусорный id -> отказ", shop_cp.bind_position(v, 500, "xyz")[0] is False)

    # set_restock_int
    check("set min_stock", shop_cp.set_restock_int(v, 500, "min_stock", "5")[0] and db.get_shop_restock(500)["min_stock"] == 5)
    check("set buy_restock", shop_cp.set_restock_int(v, 500, "buy_restock", "100")[0] and db.get_shop_restock(500)["buy_restock"] == 100)
    check("set: мусор -> отказ", shop_cp.set_restock_int(v, 500, "min_stock", "-1")[0] is False)

    # can_enable_restock: тумблер включается только у настроенного лота (порог 0 = молчаливое
    # «никогда не покупает» — теперь панель такое не даёт включить)
    check("enable: без строки -> отказ", shop_cp.can_enable_restock(None)[0] is False)
    db.set_shop_restock(600, position_id=67)
    check("enable: без порога -> отказ", shop_cp.can_enable_restock(db.get_shop_restock(600))[0] is False)
    db.set_shop_restock(600, min_stock=3)
    check("enable: без докупки -> отказ", shop_cp.can_enable_restock(db.get_shop_restock(600))[0] is False)
    db.set_shop_restock(600, buy_restock=10)
    check("enable: настроенный лот -> ок", shop_cp.can_enable_restock(db.get_shop_restock(600))[0] is True)
    # Состав комбо-лота: «69x1 + 68x2» — разбор, проверка позиций магазином, панель
    from Utils.db import parse_recipe, format_recipe
    check("recipe: разбор «69x1 + 68x2»", parse_recipe("69x1 + 68x2") == [(69, 1), (68, 2)])
    check("recipe: кириллическая х, *, запятая, без количества",
          parse_recipe("69х1, 68*2 + 70") == [(69, 1), (68, 2), (70, 1)])
    check("recipe: повтор позиции складывается", parse_recipe("69 + 69x2") == [(69, 3)])
    check("recipe: формат для БД и для человека",
          format_recipe([(69, 1), (68, 2)]) == "69x1+68x2"
          and format_recipe([(69, 1), (68, 2)], pretty=True) == "69×1 + 68×2")
    for bad in ("", "abc", "69x0", "69x", "x2", "69x1 + ", "69x11", "1+2+3+4+5+6"):
        try:
            parse_recipe(bad)
            ok_bad = bad == "69x1 + "      # хвостовой «+» прощаем
        except ValueError:
            ok_bad = bad != "69x1 + "
        check(f"recipe: «{bad}» -> {'принят' if bad == '69x1 + ' else 'отказ'}", ok_bad)

    vc = _FakeV(db, _FakeShop({67: 0.001, 68: 0.5, 69: 2.0}))
    ok_r, txt_r = shop_cp.set_recipe(vc, 510, "69x1 + 68x2")
    row_r = db.get_shop_restock(510)
    check("set_recipe: сохранён состав, position_id = первая позиция",
          ok_r and row_r["recipe"] == "69x1+68x2" and row_r["position_id"] == 69)
    check("set_recipe: ответ с позициями, строкой KEY + KEY + KEY и суммой закупки 3",
          "KEY + KEY + KEY" in txt_r and "POS69" in txt_r and "POS68" in txt_r and "<b>3</b>" in txt_r)
    check("set_recipe: несуществующая позиция -> отказ, состав не тронут",
          shop_cp.set_recipe(_FakeV(db, _FakeShop({69: 2.0}, errors=[68])), 510, "69x1 + 68x3")[0] is False
          and db.get_shop_restock(510)["recipe"] == "69x1+68x2")
    check("set_recipe: мусор -> отказ", shop_cp.set_recipe(vc, 510, "69 и 68")[0] is False)
    check("set_recipe: магазин выключен -> отказ", shop_cp.set_recipe(_FakeV(db, None), 510, "69x1+68x2")[0] is False)
    txt_r = shop_cp.format_shop_panel_text(vc, 510)
    check("panel: комбо-лот показывает состав, позиции и закупку за продажу",
          "69×1 + 68×2" in txt_r and "POS69" in txt_r and "POS68" in txt_r
          and "Закупка за одну продажу сейчас: <b>3</b>" in txt_r)
    db.set_shop_restock(510, buy_restock=4)
    check("panel: расчёт докупки по позициям (69 — 4 шт., 68 — 8 шт.)",
          "позиция 69 — 4 шт." in shop_cp.format_shop_panel_text(vc, 510)
          and "позиция 68 — 8 шт." in shop_cp.format_shop_panel_text(vc, 510))
    db.add_shop_keys(510, 69, 900, ["HELD-69"], unit_cost=2.0, recipe=[(69, 1), (68, 2)])
    check("panel: отложенные ключи видны", "ждёт остальные ключи" in shop_cp.format_shop_panel_text(vc, 510)
          and "позиция 69 — 1 шт." in shop_cp.format_shop_panel_text(vc, 510))
    check("set_recipe: «69» -> обычный лот, состав очищен",
          shop_cp.set_recipe(vc, 510, "69")[0] and db.get_shop_restock(510)["recipe"] is None)
    shop_cp.set_recipe(vc, 510, "69x1 + 68x2")
    check("привязка по ID сбрасывает состав (лот снова обычный)",
          shop_cp.bind_position(vc, 510, "67")[0] and db.get_shop_restock(510)["recipe"] is None
          and db.get_shop_restock(510)["position_id"] == 67)
    check("panel: обычный лот — без блока комбо", "Комбо-лот" not in shop_cp.format_shop_panel_text(v, 500))

    # текст панели
    txt = shop_cp.format_shop_panel_text(v, 500)
    check("panel text: содержит позицию", "67" in txt)
    check("panel text: магазин вкл -> нет предупреждения о выкл", "Магазин выключен" not in txt)
    check("panel text: магазин выкл -> предупреждение", "Магазин выключен" in shop_cp.format_shop_panel_text(_FakeV(db, None), 500))

    # клавиатура: bound -> кнопки рестока есть; unbound -> нет
    flat = [b.callback_data for r in shop_cp.shop_panel_kb(v, 500).keyboard for b in r]
    check("kb bound: есть toggle", any(cd.startswith("shop.toggle:") for cd in flat))
    check("kb bound: есть unbind", any(cd.startswith("shop.unbind:") for cd in flat))
    check("kb bound: есть 'К лоту'", any(cd.startswith(f"{CBT.EDIT_ADUMP_LOT}:500") for cd in flat))
    flat2 = [b.callback_data for r in shop_cp.shop_panel_kb(v, 999).keyboard for b in r]
    check("kb unbound: нет toggle", not any(cd.startswith("shop.toggle:") for cd in flat2))
    check("kb unbound: есть привязать/поиск", any(cd.startswith("shop.bind:") for cd in flat2))

    # тумблер рестока (эмуляция toggle: enabled 0->1)
    db.set_shop_restock(500, restock_enabled=1)
    check("restock enabled -> в списке рестока", any(r["lot_id"] == 500 for r in db.list_shop_restock_enabled()))


def test_restock():
    print("\n=== shop_sync.restock (Часть A, моки — тратит деньги/пишет в FunPay) ===")
    from Utils import shop_sync
    # Каждый под-тест — своя свежая БД: restock_lots обрабатывает ВСЕ ресток-лоты в БД (верно для
    # прода, где один реальный аккаунт знает все лоты), поэтому изолируем случаи отдельными БД.

    # 1) штатный ресток: лот пуст, авто-выдача вкл -> купить buy_restock=5, дописать, реактивировать
    db = fresh_db("vtx_test_restock1.db")
    L = 700
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""}, titles_by_lot={L: "300 робуксов, Тест"})
    tg = TG()
    v = _FakeV(db, _FakeShop({67: 0.001}, balance="100"), account=acc, telegram=tg)
    check("restock: пополнил 1 лот", shop_sync.restock_lots(v) == 1)
    check("уведомление: название лота и цена покупки",
          any("300 робуксов, Тест" in t and "цена покупки" in t and "0.005" in t
              for _, t in tg.sent))
    check("restock: 5 ключей в secrets FunPay", len(_lines(acc.secrets[L])) == 5)
    check("restock: буфер выдан (0 невыданных)", db.count_undelivered_keys(L) == 0)
    check("restock: save_lot вызван", acc.save_calls == 1)
    check("restock: достаточно ключей -> 0 покупок", shop_sync.restock_lots(v) == 0)
    check("restock: save_lot больше не вызывался", acc.save_calls == 1)
    mc, allk = db.get_stock_costs(L, _lines(acc.secrets[L]))
    check("restock: закупка ключей записана (unit_cost=0.001)", allk and mc == 0.001)

    # 2) нехватка баланса -> алерт про баланс, не покупает, привязка сохранена
    db = fresh_db("vtx_test_restock2.db")
    L = 701
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    tg = TG()
    v = _FakeV(db, _FakeShop({67: 100.0}, balance="1"), account=_FakeAccount({L: ""}), telegram=tg)
    check("restock: нехватка баланса -> не покупает", shop_sync.restock_lots(v) == 0)
    check("restock: алерт про баланс DPGame", any("баланс" in t.lower() for _, t in tg.sent))
    check("restock: привязка сохранена после нехватки", db.get_shop_restock(L)["position_id"] == 67)

    # 3) магазин без стока (insufficient_products) -> алерт про сток, ничего не записано
    db = fresh_db("vtx_test_restock3.db")
    L = 702
    db.set_shop_restock(L, position_id=68, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    tg = TG()
    v = _FakeV(db, _FakeShop({68: 0.001}, purchase_error="insufficient_products"), account=acc, telegram=tg)
    shop_sync.restock_lots(v)
    check("restock: нет стока -> алерт про сток DPGame", any("сток" in t.lower() for _, t in tg.sent))
    check("restock: без стока secrets пуст", _lines(acc.secrets[L]) == [])

    # 4) авто-выдача выключена -> алерт, лот не трогаем
    db = fresh_db("vtx_test_restock4.db")
    L = 703
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    tg = TG()
    v = _FakeV(db, _FakeShop({67: 0.001}), account=_FakeAccount({L: ""}, auto_delivery=False), telegram=tg)
    shop_sync.restock_lots(v)
    check("restock: авто-выдача выкл -> алерт", any("авто-выдач" in t.lower() for _, t in tg.sent))

    # 5) MONEY-SAFETY: save_lot падает -> коды остаются в буфере (не потеряны), в FunPay не записаны
    db = fresh_db("vtx_test_restock5.db")
    L = 704
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""}, save_error=True)
    v = _FakeV(db, _FakeShop({67: 0.001}), account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("restock: save упал -> 5 кодов в буфере (оплачены, не потеряны)", db.count_undelivered_keys(L) == 5)
    check("restock: save упал -> secrets FunPay пуст", _lines(acc.secrets[L]) == [])
    # восстановление: save чинится -> досыл из буфера, без повторной покупки
    acc.save_error = False
    shop_sync.restock_lots(v)
    check("restock: досыл из буфера после восстановления", db.count_undelivered_keys(L) == 0)
    check("restock: ключи дописаны при досыле (5)", len(_lines(acc.secrets[L])) == 5)

    # 6) дедуп: коды уже в secrets FunPay (сбой после save до пометки) -> не задваиваем
    db = fresh_db("vtx_test_restock6.db")
    L = 705
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=1, buy_restock=2)
    db.add_shop_keys(L, 67, 9999, ["DUP-1", "DUP-2"])        # в буфере, delivered=0
    acc = _FakeAccount({L: "DUP-1\nDUP-2"})                  # и УЖЕ в secrets FunPay
    v = _FakeV(db, _FakeShop({67: 0.001}), account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("restock дедуп: не задвоил (в secrets по-прежнему 2)", len(_lines(acc.secrets[L])) == 2)
    check("restock дедуп: буфер помечен выданным", db.count_undelivered_keys(L) == 0)

    # 7) MONEY-SAFETY: ответ на покупку ПОТЕРЯЛСЯ, но сервер покупку провёл -> повтора нет,
    #    сверка находит её в истории и добирает коды (двойного списания нет)
    db = fresh_db("vtx_test_restock7.db")
    L = 706
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({67: 0.001}, purchase_network_fail="committed")
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg)
    shop_sync.restock_lots(v)
    check("net-fail: списание ровно одно", shop.charges == 1)
    check("net-fail: интент открыт (pending)", db.count_open_purchase_intents(L) == 1)
    check("net-fail: алерт «результат неизвестен»", any("неизвестен" in t.lower() for _, t in tg.sent))
    check("net-fail: secrets не тронут в сбойном проходе", _lines(acc.secrets[L]) == [])
    shop.purchase_network_fail = None
    shop_sync.restock_lots(v)   # сверка: нашла покупку в истории -> добрала коды -> дописала
    check("сверка: интент закрыт", db.count_open_purchase_intents(L) == 0)
    check("сверка: ключи доехали в FunPay (5)", len(_lines(acc.secrets[L])) == 5)
    check("сверка: ПОВТОРНОЙ покупки не было", shop.charges == 1)

    # 8) сеть упала ДО покупки (денег нет): после grace интент failed, ресток разблокируется
    db = fresh_db("vtx_test_restock8.db")
    L = 707
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({67: 0.001}, purchase_network_fail="lost")
    v = _FakeV(db, shop, account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("lost: денег не списано", shop.charges == 0)
    check("lost: интент pending (лот заблокирован)", db.count_open_purchase_intents(L) == 1)
    shop.purchase_network_fail = None
    shop_sync.restock_lots(v)   # grace ещё не вышел -> интент висит, покупки нет
    check("lost: до grace покупки нет", shop.charges == 0 and db.count_open_purchase_intents(L) == 1)
    old_grace = shop_sync.INTENT_FAIL_GRACE
    shop_sync.INTENT_FAIL_GRACE = -1
    try:
        shop_sync.restock_lots(v)
    finally:
        shop_sync.INTENT_FAIL_GRACE = old_grace
    check("lost: после grace интент failed и куплено заново",
          db.count_open_purchase_intents(L) == 0 and shop.charges == 1)
    check("lost: ключи дописаны", len(_lines(acc.secrets[L])) == 5)

    # 9) БД упала на буфере ПОСЛЕ покупки -> orphan + громкий алерт; сверка добирает через get_purchase
    db = fresh_db("vtx_test_restock9.db")
    L = 708
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({67: 0.001})
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg)
    orig_add = db.add_shop_keys
    def _boom(*a, **k):
        raise RuntimeError("db fail")
    db.add_shop_keys = _boom
    try:
        shop_sync.restock_lots(v)
    finally:
        db.add_shop_keys = orig_add
    check("db-fail: списание одно", shop.charges == 1)
    check("db-fail: интент orphan открыт", db.count_open_purchase_intents(L) == 1)
    check("db-fail: громкий алерт про буфер", any("буфер" in t.lower() for _, t in tg.sent))
    shop_sync.restock_lots(v)   # сверка добирает по purchase_id
    check("db-fail: сверка закрыла интент", db.count_open_purchase_intents(L) == 0)
    check("db-fail: ключи в FunPay, повтора покупки нет",
          len(_lines(acc.secrets[L])) == 5 and shop.charges == 1)

    # 10) легаси-строка: ресток включён, но порог 0 -> алерт вместо молчания, покупки нет
    db = fresh_db("vtx_test_restock10.db")
    L = 709
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=0, buy_restock=5)
    shop = _FakeShop({67: 0.001})
    tg = TG()
    v = _FakeV(db, shop, account=_FakeAccount({L: ""}), telegram=tg)
    shop_sync.restock_lots(v)
    check("порог 0: покупки нет", shop.charges == 0)
    check("порог 0: алерт о ненастроенном рестоке", any("порог" in t.lower() for _, t in tg.sent))

    # 11) замок лота: демпер держит лот -> ресток пропускает; после release — покупает
    db = fresh_db("vtx_test_restock11.db")
    L = 710
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    shop = _FakeShop({67: 0.001})
    acc = _FakeAccount({L: ""})
    v = _FakeV(db, shop, account=acc, telegram=TG())
    db.acquire_lot_lock(L, "dumper")
    shop_sync.restock_lots(v)
    check("замок: лот занят демпером -> покупки нет", shop.charges == 0 and acc.save_calls == 0)
    db.release_lot_lock(L, "dumper")
    shop_sync.restock_lots(v)
    check("замок: после освобождения купил и дописал",
          shop.charges == 1 and len(_lines(acc.secrets[L])) == 5)
    check("замок: ресток отпустил замок за собой", db.acquire_lot_lock(L, "dumper") is True)
    db.release_lot_lock(L, "dumper")

    # 12) ГОНКА С ПРОДАЖЕЙ: пока шла покупка, Авто-выдача продала ключ -> свежий слепок перед
    #     save_lot НЕ воскрешает проданный ключ (раньше старый слепок вернул бы его в продажу)
    class _RaceAccount(_FakeAccount):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.reads = 0
        def get_lot_fields(self, lot_id):
            self.reads += 1
            if self.reads == 2:   # свежее чтение ПОСЛЕ покупки: OLD-1 уже продан покупателем
                cur = _lines(self.secrets.get(int(lot_id), ""))
                self.secrets[int(lot_id)] = "\n".join(cur[1:])
            return super().get_lot_fields(lot_id)
    db = fresh_db("vtx_test_restock12.db")
    L = 711
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=2)
    acc = _RaceAccount({L: "OLD-1\nOLD-2"})
    v = _FakeV(db, _FakeShop({67: 0.001}), account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    final = _lines(acc.secrets[L])
    check("гонка: проданный ключ НЕ воскрешён", "OLD-1" not in final)
    check("гонка: остаток на месте + 2 новых (итого 3)",
          final and final[0] == "OLD-2" and len(final) == 3)

    # 12а) ТИХИЙ ОТКАЗ FunPay: save_lot вернул «успех», но форма не применилась -> самопроверка
    #      ловит это, ключи НЕ помечаются выданными, алерт; после «выздоровления» — досыл
    db = fresh_db("vtx_test_restock12a.db")
    L = 712
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""}, silent_drop=True)
    shop = _FakeShop({67: 0.001})
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg)
    shop_sync.restock_lots(v)
    check("тихий отказ: ключи НЕ помечены выданными", db.count_undelivered_keys(L) == 5)
    check("тихий отказ: алерт о непроверенной записи",
          any("не записались" in t.lower() for _, t in tg.sent))
    check("тихий отказ: покупка не повторяется при досыле", shop.charges == 1)
    acc.silent_drop = False
    shop_sync.restock_lots(v)   # досыл из буфера, без новой покупки
    check("тихий отказ: после восстановления ключи дописаны и проверены",
          len(_lines(acc.secrets[L])) == 5 and db.count_undelivered_keys(L) == 0)
    check("тихий отказ: денег списано по-прежнему один раз", shop.charges == 1)

    # 12б) урезанная форма (нет offer_id/csrf, напр. под 429): запись отложена — иначе offerSave
    #      создал бы ЛОТ-ДУБЛИКАТ; после нормальной формы — досыл без повторной покупки
    db = fresh_db("vtx_test_restock12b.db")
    L = 715
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""}, broken_form=True)
    shop = _FakeShop({67: 0.001})
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg)
    shop_sync.restock_lots(v)
    check("урезанная форма: save НЕ вызывался (нет дубликата)", acc.save_calls == 0)
    check("урезанная форма: ключи в буфере", db.count_undelivered_keys(L) == 5)
    check("урезанная форма: алерт", any("offer_id" in t for _, t in tg.sent))
    acc.broken_form = False
    shop_sync.restock_lots(v)
    check("урезанная форма: после нормальной формы досыл без повторной покупки",
          len(_lines(acc.secrets[L])) == 5 and shop.charges == 1)

    # 13) шлюз вернул 5xx ПОСЛЕ того, как бэкенд провёл покупку: НЕ считаем «точно не прошла» —
    #     интент остаётся открыт, сверка добирает без повторного списания
    db = fresh_db("vtx_test_restock13.db")
    L = 713
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({67: 0.001}, purchase_network_fail="http5xx")
    v = _FakeV(db, shop, account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("5xx: списание одно", shop.charges == 1)
    check("5xx: интент открыт (НЕ failed)", db.count_open_purchase_intents(L) == 1)
    shop.purchase_network_fail = None
    shop_sync.restock_lots(v)
    check("5xx: сверка добрала коды без повторной покупки",
          shop.charges == 1 and len(_lines(acc.secrets[L])) == 5)
    check("5xx: интент закрыт", db.count_open_purchase_intents(L) == 0)

    # 14) краш между буфером и закрытием интента: сверка видит доехавшие ключи этого интента ->
    #     закрывает его как done (а не ложное «покупка не прошла») и досылает без покупки
    db = fresh_db("vtx_test_restock14.db")
    L = 714
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=2, buy_restock=2)
    db.add_purchase_intent(L, 67, 2)                 # интент остался pending (краш до закрытия)
    db.add_shop_keys(L, 67, 4242, ["CR-1", "CR-2"])  # но покупка уже доехала до буфера
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({67: 0.001})
    v = _FakeV(db, shop, account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("crash-recovery: интент закрыт по ключам в буфере", db.count_open_purchase_intents(L) == 0)
    check("crash-recovery: ключи дописаны, повторной покупки нет",
          len(_lines(acc.secrets[L])) == 2 and shop.charges == 0)

    # ---- позиции «под заказ»: коды приходят не сразу (DPGame выкупает у поставщика: секунды..сутки).
    #      Их ждёт поток-ожидатель; здесь его проход poll_awaiting_orders вызывается вручную с
    #      управляемым временем now (без реального ожидания).
    CFG = {"orderPollStart": "10", "orderPollMax": "360"}

    # 15) экспонента: заказ создан в t0 -> опросы в t0+10, +30, +70 (10, 20, 40 с); коды на 3-м опросе
    #     -> дописаны в FunPay из потока-ожидателя, без участия прохода рестока
    db = fresh_db("vtx_test_restock15.db")
    L = 715
    db.set_shop_restock(L, position_id=90, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""}, titles_by_lot={L: "Под заказ, Тест"})
    shop = _FakeShop({90: 0.002}, on_demand=[90], order_polls=3)
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg, shop_cfg=CFG)
    t0 = 1_800_000_000
    real_time = time.time
    time.time = lambda: float(t0)          # ресток назначает первый опрос от «сейчас»
    try:
        check("под заказ: проход рестока купил, но не дописал", shop_sync.restock_lots(v) == 0 and shop.charges == 1)
    finally:
        time.time = real_time
    it = db.get_awaiting_intents()
    check("под заказ: интент awaiting с order_id и первым опросом через 10 с",
          len(it) == 1 and it[0]["order_id"] and it[0]["next_poll_ts"] == t0 + 10)
    check("под заказ: ожидатель разбужен", shop_sync.ORDER_WAKE.is_set())
    shop_sync.ORDER_WAKE.clear()
    check("под заказ: до срока опроса нет, ближайший = t0+10",
          shop_sync.poll_awaiting_orders(v, now=t0 + 5) == t0 + 10 and shop.order_calls == 0)
    check("под заказ: опрос #1 в t0+10 -> processing, следующий через 20 с",
          shop_sync.poll_awaiting_orders(v, now=t0 + 10) == t0 + 30 and shop.order_calls == 1)
    check("под заказ: опрос #2 в t0+30 -> processing, следующий через 40 с",
          shop_sync.poll_awaiting_orders(v, now=t0 + 30) == t0 + 70 and shop.order_calls == 2)
    check("под заказ: опрос #3 -> коды пришли, ждать больше нечего",
          shop_sync.poll_awaiting_orders(v, now=t0 + 70) is None and shop.order_calls == 3)
    check("под заказ: 5 ключей в secrets FunPay, интент закрыт, буфер выдан",
          len(_lines(acc.secrets[L])) == 5 and db.count_open_purchase_intents(L) == 0
          and db.count_undelivered_keys(L) == 0)
    mc, allk = db.get_stock_costs(L, _lines(acc.secrets[L]))
    check("под заказ: закупка ключей из заказа (unit_price=0.002)", allk and mc == 0.002)
    check("под заказ: уведомление о пополнении с названием лота",
          any("Под заказ, Тест" in t and "пополнен" in t for _, t in tg.sent))
    check("под заказ: проход рестока после доставки ничего не покупает",
          shop_sync.restock_lots(v) == 0 and shop.charges == 1)

    # 16) поставщик не выдал (failed, деньги вернулись) -> интент failed, алерт; следующий проход
    #     рестока покупает заново
    db = fresh_db("vtx_test_restock16.db")
    L = 716
    db.set_shop_restock(L, position_id=90, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({90: 0.002}, on_demand=[90], order_polls=1, order_outcome="failed")
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg, shop_cfg=CFG)
    shop_sync.restock_lots(v)
    check("под заказ failed: опрос -> ждать нечего, ничего не дописано",
          shop_sync.poll_awaiting_orders(v, now=time.time() + 60) is None and _lines(acc.secrets[L]) == [])
    check("под заказ failed: возврат один, интент закрыт (failed)",
          shop.refunds == 1 and db.count_open_purchase_intents(L) == 0)
    check("под заказ failed: алерт про возврат денег", any("возвращены" in t for _, t in tg.sent))
    shop.order_outcome = "completed"
    shop_sync.restock_lots(v)
    shop_sync.poll_awaiting_orders(v, now=time.time() + 60)
    check("под заказ failed: следующий проход купил заново, ожидатель дописал",
          shop.charges == 2 and len(_lines(acc.secrets[L])) == 5 and db.count_open_purchase_intents(L) == 0)

    # 17) заказ висит часами: паузы удваиваются до потолка 360 с и дальше не растут; проход рестока
    #     всё это время НЕ покупает повторно; расписание живёт в БД (переживёт рестарт)
    db = fresh_db("vtx_test_restock17.db")
    L = 717
    db.set_shop_restock(L, position_id=90, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({90: 0.002}, on_demand=[90], order_outcome="stuck")
    v = _FakeV(db, shop, account=acc, telegram=TG(), shop_cfg=CFG)
    shop_sync.restock_lots(v)
    now = float(db.get_awaiting_intents()[0]["next_poll_ts"])
    delays = []
    for _ in range(8):
        nxt = shop_sync.poll_awaiting_orders(v, now=now)
        delays.append(int(nxt - now))
        now = nxt
    check("экспонента: 20, 40, 80, 160, 320, 360, 360, 360", delays == [20, 40, 80, 160, 320, 360, 360, 360])
    check("экспонента: счётчик опросов в БД", db.get_awaiting_intents()[0]["polls"] == 8)
    check("экспонента: за всё время повторной покупки нет",
          shop_sync.restock_lots(v) == 0 and shop.charges == 1 and _lines(acc.secrets[L]) == [])
    shop.order_outcome = "completed"
    shop_sync.poll_awaiting_orders(v, now=now)
    check("экспонента: коды пришли спустя часы -> дописаны, повторной покупки нет",
          len(_lines(acc.secrets[L])) == 5 and shop.charges == 1 and db.count_open_purchase_intents(L) == 0)

    # 18) заказ без кодов дольше orderStaleAlert -> алерт владельцу (троттлится); лот заблокирован
    db = fresh_db("vtx_test_restock18.db")
    L = 718
    db.set_shop_restock(L, position_id=90, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({90: 0.002}, on_demand=[90], order_outcome="stuck")
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg, shop_cfg=dict(CFG, orderStaleAlert="3600"))
    shop_sync.restock_lots(v)
    shop_sync.poll_awaiting_orders(v, now=time.time() + 60)
    check("завис: до порога алерта нет", not any("без кодов" in t for _, t in tg.sent))
    v.MAIN_CFG["Shop"]["orderStaleAlert"] = "1"      # живой конфиг: порог 1 с -> уже просрочен
    shop_sync.poll_awaiting_orders(v, now=time.time() + 3600)
    check("завис: алерт «без кодов», покупки нет, лот заблокирован",
          any("без кодов" in t for _, t in tg.sent) and shop.charges == 1
          and db.count_open_purchase_intents(L) == 1)

    # ---- сток магазина ДО FunPay + дайджест «нет стока» + кэш позиций + троттлинг в БД
    from tg_bot.utils import NotificationTypes

    # 19) нет стока в DPGame: FunPay не трогаем, покупку не пробуем; один дайджест за проход в группу
    #     остатков (products_alert, не critical); повтор того же набора — не раньше ALERT_THROTTLE
    db = fresh_db("vtx_test_restock19.db")
    L1, L2 = 719, 720
    db.set_shop_restock(L1, position_id=91, restock_enabled=1, min_stock=3, buy_restock=5)
    db.set_shop_restock(L2, position_id=92, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L1: "", L2: ""})
    shop = _FakeShop({91: 0.001, 92: 0.001})
    shop.stock = {91: 0, 92: 0}
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg)
    check("нет стока: покупок и обращений к FunPay нет",
          shop_sync.restock_lots(v) == 0 and shop.purchase_calls == 0 and acc.fetch_calls == 0)
    digests = [(nt, t) for nt, t in tg.sent if "Нет стока" in t]
    check("нет стока: ОДИН дайджест на обе позиции типом products_alert",
          len(digests) == 1 and digests[0][0] == NotificationTypes.products_alert
          and "позиция 91" in digests[0][1] and "позиция 92" in digests[0][1]
          and not any(nt == NotificationTypes.critical for nt, _ in tg.sent))
    shop_sync._reset_position_cache(v)   # новый проход
    shop_sync.restock_lots(v)
    check("нет стока: тот же набор -> повторного дайджеста нет",
          sum(1 for _, t in tg.sent if "Нет стока" in t) == 1 and acc.fetch_calls == 0)
    shop.stock[92] = 100                 # одна позиция пополнилась -> набор изменился
    shop_sync._reset_position_cache(v)
    check("сток появился: лот 720 пополнен, лот 719 по-прежнему пропущен",
          shop_sync.restock_lots(v) == 1 and len(_lines(acc.secrets[L2])) == 5 and acc.secrets[L1] == "")
    check("сток появился: новый набор -> новый дайджест только по позиции 91",
          sum(1 for _, t in tg.sent if "Нет стока" in t) == 2
          and "позиция 92" not in [t for _, t in tg.sent if "Нет стока" in t][-1])

    # 20) стока меньше докупки -> покупаем сколько есть (а не падаем на insufficient_products)
    db = fresh_db("vtx_test_restock20.db")
    L = 721
    db.set_shop_restock(L, position_id=93, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({93: 0.001})
    shop.stock = {93: 2}
    v = _FakeV(db, shop, account=acc, telegram=TG())
    check("мало стока: куплено 2 из 5 и дописано",
          shop_sync.restock_lots(v) == 1 and shop.charges == 1 and len(_lines(acc.secrets[L])) == 2)
    check("мало стока: закупка за ключ записана из ответа (0.001)",
          db.get_stock_costs(L, _lines(acc.secrets[L])) == (0.001, True))

    # 21) нет стока, но в буфере невыданные ключи (прошлый сбой) -> досыл в FunPay всё равно идёт
    db = fresh_db("vtx_test_restock21.db")
    L = 722
    db.set_shop_restock(L, position_id=94, restock_enabled=1, min_stock=3, buy_restock=5)
    db.add_shop_keys(L, 94, 5151, ["B-1", "B-2"])
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({94: 0.001})
    shop.stock = {94: 0}
    v = _FakeV(db, shop, account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("нет стока + буфер: ключи дописаны, покупки нет",
          len(_lines(acc.secrets[L])) == 2 and shop.purchase_calls == 0 and db.count_undelivered_keys(L) == 0)

    # 22) кэш позиций на проход: sync_prices + restock_lots читают позицию ОДИН раз
    db = fresh_db("vtx_test_restock22.db")
    L = 723
    db.set_shop_restock(L, position_id=95, restock_enabled=1, min_stock=3, buy_restock=5)
    acc = _FakeAccount({L: ""})
    shop = _FakeShop({95: 0.001})
    v = _FakeV(db, shop, account=acc, telegram=TG())
    shop_sync.sync_prices(v)
    shop_sync.restock_lots(v)
    check("кэш позиций: один get_position на проход (синк цен + ресток + покупка)",
          shop.position_calls == 1 and shop.charges == 1 and len(_lines(acc.secrets[L])) == 5)
    shop_sync.restock_lots(v)
    check("кэш позиций: новый проход перечитывает позицию", shop.position_calls == 2)

    # 23) троттлинг алертов переживает рестарт (отметка в meta БД, а не в памяти процесса)
    db = fresh_db("vtx_test_restock23.db")
    v = _FakeV(db, _FakeShop({}), account=_FakeAccount({}), telegram=TG())
    check("троттлинг: первый алерт проходит", shop_sync._throttle_ok(v, "t_key") is True)
    check("троттлинг: повтор подавлен", shop_sync._throttle_ok(v, "t_key") is False)
    shop_sync._ALERT_TS.clear()          # «рестарт»: память процесса пуста, БД та же
    check("троттлинг: после рестарта повтор всё ещё подавлен", shop_sync._throttle_ok(v, "t_key") is False)
    check("троттлинг: отметка в meta БД", db.get_meta("alert_ts:t_key") is not None)

    # ---- себестоимость по факту закупки (решение пользователя: считать только при докупе)
    # 24) демперский лот: product_price = самая дорогая закупка среди ключей В ЛОТЕ; магазин
    #     подешевел -> не снижаем, пока дорогие ключи не проданы; неизвестная закупка блокирует
    #     снижение, но не повышение; цену FunPay демперского лота ресток не трогает
    db = fresh_db("vtx_test_restock24.db")
    L = 724
    db.set_shop_restock(L, position_id=96, restock_enabled=1, min_stock=3, buy_restock=2)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "1")
    db.set_dumping_field(L, "product_price", "0.005")   # старое значение от синка по цене магазина
    acc = _FakeAccount({L: ""}, prices_by_lot={L: 1.0})
    shop = _FakeShop({96: 0.004})
    v = _FakeV(db, shop, account=acc, telegram=TG())
    pp = lambda: float(db.get_dumping_lot(L)["product_price"])
    shop_sync.restock_lots(v)                       # купили 2 по 0.004
    check("себестоимость: после докупа = фактическая закупка (0.004, не 0.005 магазина)", pp() == 0.004)
    check("себестоимость: демперский лот — цену FunPay ресток не трогает", acc.lot_prices[L] == 1.0)
    shop.prices[96] = 0.002                         # магазин подешевел
    shop_sync.restock_lots(v)                       # в лоте 2 по 0.004 (< 3) -> докуп 2 по 0.002
    check("себестоимость: курс вниз, дорогие ключи ещё в лоте -> остаётся 0.004",
          pp() == 0.004 and len(_lines(acc.secrets[L])) == 4)
    acc.secrets[L] = "\n".join(_lines(acc.secrets[L])[2:])   # проданы 2 старых (FunPay выдаёт сверху)
    shop_sync.restock_lots(v)                       # 2 по 0.002 (< 3) -> докуп 2 по 0.002
    check("себестоимость: дорогие проданы -> снижена до 0.002", pp() == 0.002)
    acc.secrets[L] = "MANUAL-1"                     # ручной ключ с неизвестной закупкой
    shop.prices[96] = 0.001
    shop_sync.restock_lots(v)                       # докуп 2 по 0.001
    check("себестоимость: неизвестная закупка блокирует снижение (остаётся 0.002)", pp() == 0.002)
    acc.secrets[L] = "MANUAL-1"
    shop.prices[96] = 0.01
    shop_sync.restock_lots(v)                       # докуп 2 по 0.01
    check("себестоимость: неизвестная закупка не мешает повышению (0.01)", pp() == 0.01)

    # 25) синк цены магазина лоты с рестоком не трогает (позиция не читается, product_price цел)
    db = fresh_db("vtx_test_restock25.db")
    L = 725
    db.set_shop_restock(L, position_id=97, restock_enabled=1, min_stock=3, buy_restock=2)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "product_price", "0.5")
    shop = _FakeShop({97: 0.3})
    v = _FakeV(db, shop, account=_FakeAccount({L: ""}), telegram=TG())
    shop_sync.sync_prices(v)
    check("синк цен: лот с рестоком пропущен (позиция не читалась, product_price не тронут)",
          shop.position_calls == 0 and db.get_dumping_lot(L)["product_price"] == "0.5")

    # 26) лот ВНЕ демпера с рестоком: цена FunPay снижается при докупе, когда дорогие ключи
    #     распроданы и закупка всех известна (раньше это делал только периодический синк)
    db = fresh_db("vtx_test_restock26.db")
    L = 726
    db.set_shop_restock(L, position_id=98, restock_enabled=1, min_stock=3, buy_restock=2)
    db.add_dumping_lot(L)
    db.set_dumping_field(L, "enabled", "0")
    db.set_dumping_field(L, "markup", "10")
    acc = _FakeAccount({L: ""}, prices_by_lot={L: 9.0})
    shop = _FakeShop({98: 2.65})
    tg = TG()
    v = _FakeV(db, shop, account=acc, telegram=tg)
    shop_sync.restock_lots(v)                       # 2 по 2.65: цель 3.11, цена 9.0 выше -> снижена
    check("авто-цена@докуп: снижена до безубытка 3.11", acc.lot_prices[L] == 3.11
          and any("снижена" in t and "дозакупе" in t for _, t in tg.sent))
    shop.prices[98] = 2.0
    shop_sync.restock_lots(v)                       # в лоте 2 по 2.65 -> докуп 2 по 2.0
    check("авто-цена@докуп: дорогие ключи в лоте -> цена не снижена", acc.lot_prices[L] == 3.11)
    acc.secrets[L] = "\n".join(_lines(acc.secrets[L])[2:])   # дорогие проданы
    shop_sync.restock_lots(v)                       # докуп 2 по 2.0 -> цель 2.35
    check("авто-цена@докуп: дорогие проданы -> снижена до 2.35", acc.lot_prices[L] == 2.35)


class _ShortShop(_FakeShop):
    """Магазин, который по позиции short_pos на первой её покупке выдаёт на 1 код меньше заказанного."""
    short_pos = None
    _shorted = False

    def purchase(self, position_id, quantity=1):
        rec = super().purchase(position_id, quantity)
        if position_id == self.short_pos and not self._shorted:
            self._shorted = True
            rec["products"] = rec["products"][:-1]
        return rec


class _FailPosShop(_FakeShop):
    """Магазин, который отказывает в покупке позиций из fail_pos (insufficient_products), пока они там."""
    fail_pos = ()

    def purchase(self, position_id, quantity=1):
        if position_id in self.fail_pos:
            self.purchase_calls += 1
            raise ShopAPIError(400, "insufficient_products", "err")
        return super().purchase(position_id, quantity)


def _parts(line):
    from Utils.db import BUNDLE_SEP
    return line.split(BUNDLE_SEP)


def _pos_of(code):
    """Мок-магазин выдаёт коды вида K<позиция>-<покупка>-<n> -> позиция."""
    return int(code[1:].split("-")[0])


def test_combo():
    print("\n=== комбо-лоты: состав «69x1 + 68x2» -> строка KEY + KEY + KEY ===")
    from Utils import shop_sync
    R = [(69, 1), (68, 2)]

    # ---- БД: сборка строк из ключей разных позиций
    db = fresh_db("vtx_test_combo_db.db")
    check("db: пришли только ключи 69 -> строк нет, 2 отложены",
          db.add_shop_keys(1, 69, 10, ["A1", "A2"], unit_cost=2.0, recipe=R) == 0
          and db.count_undelivered_keys(1) == 0 and db.held_by_position(1) == {69: 2})
    check("db: пришли 4 ключа 68 -> собраны 2 строки",
          db.add_shop_keys(1, 68, 11, ["B1", "B2", "B3", "B4"], unit_cost=0.5, recipe=R) == 2)
    rows = db.get_undelivered_keys(1)
    check("db: порядок ключей в строке — по составу (69, затем 68, 68)",
          [r["code"] for r in rows] == ["A1 + B1 + B2", "A2 + B3 + B4"])
    check("db: закупка строки = 2.0 + 0.5 + 0.5", all(abs(r["unit_cost"] - 3.0) < 1e-9 for r in rows))
    check("db: отложенных не осталось", db.held_by_position(1) == {})
    check("db: обе покупки оставили след (сверка не доберёт их повторно)",
          db.count_purchase_keys(10) == 2 and db.count_purchase_keys(11) >= 1)
    check("db: некратный приход -> лишние ключи отложены (68: 3 шт. = 1 строка + 1)",
          db.add_shop_keys(2, 69, 12, ["A1", "A2"], unit_cost=2.0, recipe=R) == 0
          and db.add_shop_keys(2, 68, 13, ["B1", "B2", "B3"], unit_cost=0.5, recipe=R) == 1
          and db.held_by_position(2) == {69: 1, 68: 1})
    check("db: недостающий ключ пришёл позже -> вторая строка из отложенных + нового",
          db.add_shop_keys(2, 68, 14, ["B4"], unit_cost=0.7, recipe=R) == 1
          and db.get_undelivered_keys(2)[-1]["code"] == "A2 + B3 + B4"
          and abs(db.get_undelivered_keys(2)[-1]["unit_cost"] - 3.2) < 1e-9)
    check("db: неизвестная закупка одного ключа -> закупка строки неизвестна",
          db.add_shop_keys(3, 69, 15, ["A"], recipe=R) == 0
          and db.add_shop_keys(3, 68, 16, ["B", "C"], unit_cost=0.5, recipe=R) == 1
          and db.get_undelivered_keys(3)[0]["unit_cost"] is None)
    check("db: ключ позиции не из состава откладывается, в строку не попадает",
          db.add_shop_keys(4, 77, 17, ["Z"], unit_cost=1.0, recipe=R) == 0
          and db.held_by_position(4) == {77: 1} and db.count_undelivered_keys(4) == 0)
    db.add_shop_keys(5, 69, 18, ["A"], unit_cost=2.0, recipe=R)
    check("db: состав сменили на обычный лот 69 -> отложенный ключ 69 выходит строкой",
          db.assemble_shop_lines(5, [(69, 1)]) == 1 and db.get_undelivered_keys(5)[0]["code"] == "A")
    check("db: обычный лот — поведение прежнее",
          db.add_shop_keys(6, 67, 19, ["P", "Q"], unit_cost=0.3) == 2
          and db.add_shop_keys(6, 67, 20, ["S"], unit_cost=0.3, recipe=[(67, 1)]) == 1
          and [r["code"] for r in db.get_undelivered_keys(6)] == ["P", "Q", "S"])

    def setup(name, lot, shop, min_stock=2, buy=3, recipe="69x1+68x2", dump=True, secrets=""):
        db = fresh_db(name)
        db.set_shop_restock(lot, position_id=69, recipe=recipe, restock_enabled=1,
                            min_stock=min_stock, buy_restock=buy)
        if dump:
            db.add_dumping_lot(lot)
        acc = _FakeAccount({lot: secrets})
        tg = TG()
        return db, acc, tg, _FakeV(db, shop, account=acc, telegram=tg)

    def qty_by_pos(shop):
        out = {}
        for h in shop.history:
            out[h["position"]["id"]] = out.get(h["position"]["id"], 0) + h["quantity"]
        return out

    # ---- 1) штатно: порог 2, докупка 3 продажи -> 3 ключа позиции 69 и 6 ключей позиции 68
    L = 900
    shop = _FakeShop({69: 2.0, 68: 0.5}, balance="100")
    db, acc, tg, v = setup("vtx_test_combo1.db", L, shop)
    check("combo: лот пополнен", shop_sync.restock_lots(v) == 1)
    lines = _lines(acc.secrets[L])
    check("combo: две покупки — 69 × 3 и 68 × 6", shop.charges == 2 and qty_by_pos(shop) == {69: 3, 68: 6})
    check("combo: 3 строки, в каждой ключ 69 + два ключа 68 (в порядке состава)",
          len(lines) == 3 and all([_pos_of(k) for k in _parts(x)] == [69, 68, 68] for x in lines))
    bought_codes = sorted(c for h in shop.history for c in h["products"])
    check("combo: все 9 купленных ключей в лоте, без потерь и повторов",
          sorted(k for x in lines for k in _parts(x)) == bought_codes)
    check("combo: закупка строки = 2.0 + 2 × 0.5 = 3.0", db.get_stock_costs(L, lines) == (3.0, True))
    check("combo: в демпер (product_price) записана стоимость трёх ключей",
          float(db.get_dumping_lot(L)["product_price"]) == 3.0)
    check("combo: уведомление — комплекты, состав и сумма 3 × 3 = 9",
          any("комплект" in t and "69×1 + 68×2" in t and "3 × 3 = <b>9</b>" in t for _, t in tg.sent))
    check("combo: буфер пуст, отложенных нет", db.count_undelivered_keys(L) == 0 and db.held_by_position(L) == {})
    check("combo: строк хватает -> новых покупок нет", shop_sync.restock_lots(v) == 0 and shop.charges == 2)
    acc.secrets[L] = lines[0]                          # продано 2 строки, осталась 1 < порога 2
    check("combo: остаток ниже порога (в строках) -> докуплено ещё на 3 продажи",
          shop_sync.restock_lots(v) == 1 and qty_by_pos(shop) == {69: 6, 68: 12}
          and len(_lines(acc.secrets[L])) == 4)

    # ---- 2) подорожала одна позиция состава: себестоимость = самая дорогая строка в лоте
    shop.prices[68] = 1.0
    acc.secrets[L] = _lines(acc.secrets[L])[0]
    shop_sync.restock_lots(v)
    check("combo: позиция 68 подорожала -> себестоимость лота 2.0 + 2 × 1.0 = 4.0",
          float(db.get_dumping_lot(L)["product_price"]) == 4.0)

    # ---- 3) баланс проверяется на ВЕСЬ состав до первой покупки (3×2.0 + 6×0.5 = 9 > 8)
    L = 901
    shop = _FakeShop({69: 2.0, 68: 0.5}, balance="8")
    db, acc, tg, v = setup("vtx_test_combo3.db", L, shop)
    check("combo: денег на весь состав нет -> ни одной покупки, алерт про баланс",
          shop_sync.restock_lots(v) == 0 and shop.purchase_calls == 0
          and any("баланс" in t.lower() for _, t in tg.sent))

    # ---- 4) сток: ограничивает самая дефицитная позиция (68: 5 шт. -> 2 продажи)
    L = 902
    shop = _FakeShop({69: 2.0, 68: 0.5})
    shop.stock = {69: 100, 68: 5}
    db, acc, tg, v = setup("vtx_test_combo4.db", L, shop)
    check("combo: сток 68 = 5 -> куплено на 2 продажи (69 × 2, 68 × 4)",
          shop_sync.restock_lots(v) == 1 and qty_by_pos(shop) == {69: 2, 68: 4}
          and len(_lines(acc.secrets[L])) == 2)
    shop = _FakeShop({69: 2.0, 68: 0.5})
    shop.stock = {69: 100, 68: 1}
    db, acc, tg, v = setup("vtx_test_combo4b.db", L, shop)
    check("combo: позиции 68 нет даже на одну продажу -> НИЧЕГО не куплено (и 69 тоже), FunPay не трогаем",
          shop_sync.restock_lots(v) == 0 and shop.purchase_calls == 0 and acc.fetch_calls == 0)
    check("combo: в дайджесте «нет стока» — именно дефицитная позиция 68",
          any("Нет стока" in t and "позиция 68" in t for _, t in tg.sent))

    # ---- 5) вторая позиция не купилась (отказ магазина): первая уже оплачена -> отложена, в лот
    #         неполная строка не пишется; позже докупается ТОЛЬКО недостающее
    L = 903
    shop = _FailPosShop({69: 2.0, 68: 0.5})
    shop.fail_pos = (68,)
    db, acc, tg, v = setup("vtx_test_combo5.db", L, shop)
    check("сбой 2-й позиции: лот не пополнен, в secrets пусто", shop_sync.restock_lots(v) == 0 and acc.secrets[L] == "")
    check("сбой 2-й позиции: 3 ключа позиции 69 оплачены и отложены",
          qty_by_pos(shop) == {69: 3} and db.held_by_position(L) == {69: 3} and db.count_undelivered_keys(L) == 0)
    check("сбой 2-й позиции: владелец получил алерт", any("позиции 68" in t for _, t in tg.sent))
    shop_sync.restock_lots(v)
    check("сбой 2-й позиции: повторный проход позицию 69 заново НЕ покупает", qty_by_pos(shop) == {69: 3})
    shop.fail_pos = ()
    check("сбой 2-й позиции: магазин ожил -> докуплены только 6 ключей 68, лот собран",
          shop_sync.restock_lots(v) == 1 and qty_by_pos(shop) == {69: 3, 68: 6}
          and len(_lines(acc.secrets[L])) == 3 and db.held_by_position(L) == {})
    check("сбой 2-й позиции: строки полные и в порядке состава",
          all([_pos_of(k) for k in _parts(x)] == [69, 68, 68] for x in _lines(acc.secrets[L])))

    # ---- 6) магазин выдал на 1 ключ меньше: неполная строка не пишется, ключи ждут, потом докуп
    L = 904
    shop = _ShortShop({69: 2.0, 68: 0.5})
    shop.short_pos = 68
    db, acc, tg, v = setup("vtx_test_combo6.db", L, shop, min_stock=2, buy=2)
    shop_sync.restock_lots(v)                          # 69 × 2 пришло 2; 68 × 4 пришло 3
    check("недовыдача: собрана 1 полная строка, 1 ключ 69 и 1 ключ 68 отложены",
          len(_lines(acc.secrets[L])) == 1 and db.held_by_position(L) == {69: 1, 68: 1})
    shop_sync.restock_lots(v)                          # 1 строка < порога 2 -> на 2 продажи минус отложенные
    lines = _lines(acc.secrets[L])
    check("недовыдача: докуп учитывает отложенные (69: 2−1 = 1, 68: 4−1 = 3)",
          [(h["position"]["id"], h["quantity"]) for h in shop.history[2:]] == [(69, 1), (68, 3)])
    all_keys = [k for x in lines for k in _parts(x)]
    check("недовыдача: 3 полные строки, ни один ключ не потерян и не задвоен",
          len(lines) == 3 and all([_pos_of(k) for k in _parts(x)] == [69, 68, 68] for x in lines)
          and len(set(all_keys)) == 9 and db.held_by_position(L) == {})

    # ---- 7) одна позиция «под заказ»: вторая покупается сразу и ждёт; строка собирается, когда
    #         заказ выдал коды; до этого лот заблокирован от повторных покупок
    L = 905
    shop = _FakeShop({69: 2.0, 68: 0.5}, on_demand=[69], order_polls=1)
    db, acc, tg, v = setup("vtx_test_combo7.db", L, shop, min_stock=1, buy=1)
    shop_sync.restock_lots(v)
    check("под заказ: куплены обе позиции, лот пока пуст, ключи 68 отложены, заказ 69 ждёт",
          qty_by_pos(shop) == {69: 1, 68: 2} and acc.secrets[L] == ""
          and db.held_by_position(L) == {68: 2} and len(db.get_awaiting_intents()) == 1)
    shop_sync.restock_lots(v)
    check("под заказ: пока заказ в обработке — повторных покупок нет", shop.charges == 2)
    shop_sync.poll_awaiting_orders(v, now=time.time() + 3600)
    lines = _lines(acc.secrets[L])
    check("под заказ: код пришёл -> строка собрана и записана в лот, закупка 3.0",
          len(lines) == 1 and [_pos_of(k) for k in _parts(lines[0])] == [69, 68, 68]
          and db.get_stock_costs(L, lines) == (3.0, True) and db.held_by_position(L) == {}
          and len(db.get_awaiting_intents()) == 0)

    # ---- 8) заказ «под заказ» провалился: деньги вернулись, отложенные ключи 68 НЕ докупаются заново
    L = 906
    shop = _FakeShop({69: 2.0, 68: 0.5}, on_demand=[69], order_polls=1, order_outcome="failed")
    db, acc, tg, v = setup("vtx_test_combo8.db", L, shop, min_stock=1, buy=1)
    shop_sync.restock_lots(v)
    shop_sync.poll_awaiting_orders(v, now=time.time() + 3600)
    check("отказ поставщика: интент закрыт, лот пуст, ключи 68 по-прежнему отложены",
          len(db.get_awaiting_intents()) == 0 and acc.secrets[L] == "" and db.held_by_position(L) == {68: 2})
    shop.order_outcome = "completed"
    shop_sync.restock_lots(v)
    check("отказ поставщика: следующий проход заказывает только позицию 69",
          [(h["position"]["id"], h["quantity"]) for h in shop.history] == [(69, 1), (68, 2), (69, 1)])
    shop_sync.poll_awaiting_orders(v, now=time.time() + 7200)
    check("отказ поставщика: после выдачи строка собрана", len(_lines(acc.secrets[L])) == 1)

    # ---- 9) потерянный ответ на покупку 1-й позиции: вторую не покупаем, сверка добирает, без дублей
    L = 907
    shop = _FakeShop({69: 2.0, 68: 0.5}, purchase_network_fail="committed")
    db, acc, tg, v = setup("vtx_test_combo9.db", L, shop, min_stock=1, buy=1)
    shop_sync.restock_lots(v)
    check("сетевой сбой: покупка 69 прошла, ответ потерян -> позицию 68 не покупаем, лот пуст",
          qty_by_pos(shop) == {69: 1} and acc.secrets[L] == "" and db.count_open_purchase_intents(L) == 1)
    shop.purchase_network_fail = None
    shop_sync.restock_lots(v)                          # сверка находит покупку 69, докупает 68
    check("сетевой сбой: сверка добрала ключ 69, докуплена только 68, строка собрана, двойной покупки нет",
          qty_by_pos(shop) == {69: 1, 68: 2} and len(_lines(acc.secrets[L])) == 1
          and [_pos_of(k) for k in _parts(_lines(acc.secrets[L])[0])] == [69, 68, 68])

    # ---- 10) лот БЕЗ рестока, но с составом: себестоимость = сумма цен магазина по составу
    db = fresh_db("vtx_test_combo10.db")
    db.set_shop_restock(910, position_id=69, recipe="69x1+68x2")
    db.add_dumping_lot(910)
    db.set_dumping_field(910, "enabled", "1")
    shop = _FakeShop({69: 2.0, 68: 0.75})
    v = _FakeV(db, shop)
    check("синк цены: product_price = 2.0 + 2 × 0.75 = 3.5",
          shop_sync.sync_prices(v) == 1 and float(db.get_dumping_lot(910)["product_price"]) == 3.5)
    shop.prices[68] = 0
    check("синк цены: битая цена одной позиции -> себестоимость не тронута",
          shop_sync.sync_prices(v) == 0 and float(db.get_dumping_lot(910)["product_price"]) == 3.5)

    # ---- 11) одна позиция × 2 («68x2») — частный случай того же механизма
    L = 911
    shop = _FakeShop({68: 0.5})
    db, acc, tg, v = setup("vtx_test_combo11.db", L, shop, recipe="68x2")
    db.set_shop_restock(L, position_id=68)
    shop_sync.restock_lots(v)
    check("68x2: одна покупка на 6 ключей, 3 строки по 2 ключа",
          qty_by_pos(shop) == {68: 6} and [len(_parts(x)) for x in _lines(acc.secrets[L])] == [2, 2, 2])

    # ---- 12) битый состав в БД -> не покупаем вообще (алерт), а не продаём не тот товар
    L = 912
    shop = _FakeShop({69: 2.0, 68: 0.5})
    db, acc, tg, v = setup("vtx_test_combo12.db", L, shop, recipe="мусор")
    check("битый состав: покупок нет, алерт владельцу",
          shop_sync.restock_lots(v) == 0 and shop.purchase_calls == 0 and any("состав" in t for _, t in tg.sent))

    # ---- 13) обычный лот рядом не затронут
    L = 913
    shop = _FakeShop({67: 0.5})
    db = fresh_db("vtx_test_combo13.db")
    db.set_shop_restock(L, position_id=67, restock_enabled=1, min_stock=2, buy_restock=3)
    acc = _FakeAccount({L: ""})
    v = _FakeV(db, shop, account=acc, telegram=TG())
    shop_sync.restock_lots(v)
    check("обычный лот: 3 ключа, по одному в строке",
          qty_by_pos(shop) == {67: 3} and [len(_parts(x)) for x in _lines(acc.secrets[L])] == [1, 1, 1])


if __name__ == "__main__":
    test_client()
    test_db()
    test_sync()
    test_price_floor()
    test_panel()
    test_restock()
    test_combo()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
