# -*- coding: utf-8 -*-
"""
Тесты обвязки Фазы 3 (инкремент №1): REST-клиент магазина (Utils/shop_client.py на моках) и новые
таблицы БД shop_restock / shop_keys (Utils/db.py). Сеть не трогается, деньги не тратятся.

Запуск: venv\\Scripts\\python.exe tests\\test_shop.py
"""
import os
import sys
import tempfile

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
            return FakeResp(200, {"success": True, "purchase": {"id": 7, "quantity": json["quantity"],
                                                                "products": ["KEY-1", "KEY-2"]}})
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


class _FakeShop:
    """Мок магазина для sync_prices: position_id -> price; errors -> позиции, которые бросают ShopAPIError."""
    def __init__(self, prices, errors=(), balance="100", purchase_error=None):
        self.prices = dict(prices)
        self.errors = set(errors)
        self.balance = balance
        self.purchase_error = purchase_error   # код ShopAPIError на purchase, или None
        self._pid = 1000

    def get_position(self, position_id):
        if position_id in self.errors:
            raise ShopAPIError(500, "boom", "err")
        return {"id": position_id, "name": f"POS{position_id}",
                "price": self.prices.get(position_id), "products_available": 100}

    def search_catalog(self, q, limit=10, offset=0):
        return [{"id": pid, "name": f"POS{pid}", "price": pr, "products_available": 100}
                for pid, pr in self.prices.items()]

    def get_me(self):
        return {"balance": self.balance}

    def purchase(self, position_id, quantity=1):
        if self.purchase_error:
            raise ShopAPIError(400, self.purchase_error, "err")
        self._pid += 1
        return {"id": self._pid, "quantity": quantity,
                "products": [f"K{position_id}-{i}" for i in range(quantity)]}


class _FakeLot:
    """Мок LotFields: живой словарь fields + свойство active + edit_fields."""
    def __init__(self, lot_id, secrets="", auto_delivery="on", active=True):
        self.lot_id = lot_id
        self.fields = {"secrets": secrets, "auto_delivery": auto_delivery}
        self.active = active

    def edit_fields(self, d):
        self.fields.update(d)


class _FakeAccount:
    """Мок FunPay: secrets коммитятся ТОЛЬКО при успешном save_lot; get_lot_fields отдаёт свежий лот
    (как реальный re-read страницы). Точно моделирует потерю записи при сбое save."""
    def __init__(self, secrets_by_lot, auto_delivery=True, save_error=False, missing=()):
        self.secrets = {int(k): v for k, v in secrets_by_lot.items()}
        self.auto_delivery = auto_delivery
        self.save_error = save_error
        self.missing = set(int(x) for x in missing)
        self.save_calls = 0

    def get_lot_fields(self, lot_id):
        lid = int(lot_id)
        if lid in self.missing:
            return None
        return _FakeLot(lid, secrets=self.secrets.get(lid, ""),
                        auto_delivery="on" if self.auto_delivery else "", active=True)

    def save_lot(self, lot_fields):
        self.save_calls += 1
        if self.save_error:
            raise RuntimeError("save failed")
        self.secrets[int(lot_fields.lot_id)] = lot_fields.fields.get("secrets", "")


def _lines(s):
    return [x for x in (s or "").split("\n") if x.strip()]


class TG:
    """Мок Telegram: записывает отправленные уведомления как (notification_type, text)."""
    def __init__(self):
        self.sent = []

    def send_notification(self, text, notification_type=None, **kw):
        self.sent.append((notification_type, text))


class _FakeV:
    def __init__(self, db, shop, account=None, telegram=None):
        self.db = db
        self.shop = shop
        self.account = account
        self.telegram = telegram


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
    check("set units_per_sale 0 -> отказ (minv=1)", shop_cp.set_restock_int(v, 500, "units_per_sale", "0")[0] is False)
    check("set units_per_sale 2", shop_cp.set_restock_int(v, 500, "units_per_sale", "2")[0] and db.get_shop_restock(500)["units_per_sale"] == 2)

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
    acc = _FakeAccount({L: ""})
    v = _FakeV(db, _FakeShop({67: 0.001}, balance="100"), account=acc, telegram=TG())
    check("restock: пополнил 1 лот", shop_sync.restock_lots(v) == 1)
    check("restock: 5 ключей в secrets FunPay", len(_lines(acc.secrets[L])) == 5)
    check("restock: буфер выдан (0 невыданных)", db.count_undelivered_keys(L) == 0)
    check("restock: save_lot вызван", acc.save_calls == 1)
    check("restock: достаточно ключей -> 0 покупок", shop_sync.restock_lots(v) == 0)
    check("restock: save_lot больше не вызывался", acc.save_calls == 1)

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


if __name__ == "__main__":
    test_client()
    test_db()
    test_sync()
    test_panel()
    test_restock()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
