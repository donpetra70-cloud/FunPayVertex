# -*- coding: utf-8 -*-
"""
Тесты общего снимка лота (Utils/lot_cache.py): ресток, авто-цена и демпер принимают решение по
снимку и не читают лот с FunPay повторно, а любая запись в лот идёт только со свежего чтения.

Запуск: venv\\Scripts\\python.exe tests\\test_lot_cache.py
"""
import os
import sys
import tempfile
import time
from types import SimpleNamespace as NS

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from FunPayAPI import types
from FunPayAPI.account import Account
from Utils.db import Database
from Utils import lot_cache, shop_sync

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


def lot_form(lot_id, secrets="", price="10.0", active="on", auto_delivery="on"):
    """Поля формы лота в том же порядке, что на FunPay (демпер читает поля после secrets как фильтры)."""
    return {"active": active, "offer_id": str(lot_id), "csrf_token": "tok", "price": price,
            "auto_delivery": auto_delivery, "fields[summary][ru]": f"Лот {lot_id}",
            "secrets": secrets, "fields[type]": "Gems"}


class Acc:
    """Мок FunPay на настоящих LotFields: считает чтения, запись коммитит только при save_lot и
    повторяет защиту настоящего Account.save_lot (объект из снимка сохранять нельзя)."""
    id = 1
    username = "me"

    def __init__(self, lots):
        self.lots = {int(k): dict(v) for k, v in lots.items()}
        self.reads = 0
        self.saved = []            # (lot_id, поля на момент сохранения)
        self.cached_save_attempts = 0

    def get_lot_fields(self, lot_id):
        self.reads += 1
        form = self.lots.get(int(lot_id))
        if form is None:
            return None
        # Цена для покупателя на FunPay = цена лота + комиссия (здесь 25 %), как на реальной странице.
        table_price = float(form["price"]) * 1.25
        return types.LotFields(int(lot_id), {}, table_price, 20.0, "USD", dict(form))

    def save_lot(self, lot):
        if getattr(lot, "from_cache", False):
            self.cached_save_attempts += 1
            raise RuntimeError("save from snapshot")
        posted = dict(lot.renew_fields().fields)
        # Как на FunPay: форма лота при следующем чтении приходит в том же порядке полей.
        fields = {k: posted.get(k, val) for k, val in self.lots[int(lot.lot_id)].items()}
        self.lots[int(lot.lot_id)] = fields
        self.saved.append((int(lot.lot_id), fields))
        hook = getattr(self, "lot_saved_hook", None)
        if hook is not None:
            hook(lot.lot_id)


class Shop:
    def __init__(self, price=1.0, balance=100.0, stock=50):
        self.price, self.balance, self.stock = price, balance, stock
        self.bought = 0

    def get_position(self, pid):
        return {"id": int(pid), "name": "Ключ", "price": self.price, "products_available": self.stock,
                "fulfillment_type": "auto"}

    def get_me(self):
        return {"balance": str(self.balance)}

    def purchase(self, pid, quantity=1):
        self.bought += quantity
        codes = [f"KEY-{self.bought - i}" for i in range(quantity)]
        return {"success": True, "purchase": {"id": self.bought, "total_price": self.price * quantity,
                                              "unit_price": self.price},
                "products": [{"code": c} for c in codes], "codes": codes}


class TG:
    def __init__(self):
        self.sent = []

    def send_notification(self, text, notification_type=None, **kw):
        self.sent.append(text)


def make_v(name, lots, shop=None, cache_ttl=None):
    db = fresh_db(name)
    v = NS(db=db, account=Acc(lots), shop=shop or Shop(), telegram=TG())
    if cache_ttl is not None:
        v.MAIN_CFG = {"Other": {"lotCacheTtl": str(cache_ttl)}}
    lot_cache.install(v)
    return v


def lines(s):
    return [x for x in (s or "").split("\n") if x.strip()]


def test_storage():
    print("\n=== хранилище снимков в БД ===")
    db = fresh_db("vtx_lc_store.db")
    check("снимка нет -> None", db.lot_snapshot_get(1, 600) is None)
    check("снимок сохранён", db.lot_snapshot_put(1, "A", time.time() - 1) is True)
    check("снимок читается", db.lot_snapshot_get(1, 600) == "A")
    check("устаревший снимок не отдаётся", db.lot_snapshot_get(1, -1) is None)
    db.lot_snapshot_drop(1)
    check("после сброса снимка нет", db.lot_snapshot_get(1, 600) is None)
    check("чтение, начатое ДО сброса, сохранить нельзя (лот успели изменить)",
          db.lot_snapshot_put(1, "OLD", time.time() - 5) is False and db.lot_snapshot_get(1, 600) is None)
    time.sleep(0.02)
    check("чтение, начатое ПОСЛЕ сброса, сохраняется",
          db.lot_snapshot_put(1, "NEW", time.time()) is True and db.lot_snapshot_get(1, 600) == "NEW")
    db.lot_snapshot_put(2, "B", time.time())
    db.lot_snapshot_drop()
    check("общий сброс убирает все снимки",
          db.lot_snapshot_get(1, 600) is None and db.lot_snapshot_get(2, 600) is None)
    check("после общего сброса старое чтение не сохраняется даже для нового лота",
          db.lot_snapshot_put(3, "OLD", time.time() - 5) is False)
    db2 = Database(db.path)
    time.sleep(0.02)
    db.lot_snapshot_put(4, "SHARED", time.time())
    check("снимок виден второму подключению (другой процесс)", db2.lot_snapshot_get(4, 600) == "SHARED")
    db2.lot_snapshot_drop(4)
    check("сброс из второго подключения виден первому", db.lot_snapshot_get(4, 600) is None)


def test_cache():
    print("\n=== lot_cache: чтение, сброс, защита от сохранения ===")
    v = make_v("vtx_lc_cache.db", {10: lot_form(10, "K1\nK2", price="7.5")})
    a = lot_cache.get(v, 10)
    b = lot_cache.get(v, 10)
    check("первое чтение — с FunPay, второе — из снимка", v.account.reads == 1
          and not lot_cache.is_cached(a) and lot_cache.is_cached(b))
    check("снимок повторяет лот: цена, активность, ключи, валюта, table_price",
          b.price == 7.5 and b.active is True and b.fields["secrets"] == "K1\nK2"
          and b.currency == "USD" and b.table_price == a.table_price and b.lot_id == 10)
    check("порядок полей формы сохранён (демпер читает фильтры после secrets)",
          list(b.fields) == list(a.fields))
    try:
        v.account.save_lot(b)
        saved = True
    except RuntimeError:
        saved = False
    check("лот из снимка сохранить нельзя", saved is False and not v.account.saved)

    real = Account("golden")
    real._Account__initiated = True
    real.method = lambda *a_, **k: (_ for _ in ()).throw(AssertionError("запрос не должен уйти"))
    try:
        real.save_lot(b)
        guard = False
    except RuntimeError:
        guard = True
    except AssertionError:
        guard = False
    check("настоящий Account.save_lot тоже отказывается сохранять лот из снимка", guard)

    dropped = []
    real.lot_saved_hook = dropped.append
    fresh_lot = v.account.get_lot_fields(10)

    def failing(*a_, **k):
        raise OSError("network down")
    real.method = failing
    try:
        real.save_lot(fresh_lot)
    except OSError:
        pass
    check("Account.save_lot сбрасывает снимок даже при сбое сохранения", dropped == [10])

    f = lot_cache.fresh(v, 10)
    f.price = 9.0
    v.account.save_lot(f)
    reads = v.account.reads
    c = lot_cache.get(v, 10)
    check("сохранение лота сбрасывает снимок: следующее чтение — с FunPay, с новой ценой",
          v.account.reads == reads + 1 and not lot_cache.is_cached(c) and c.price == 9.0)

    lot_cache.drop(v, 10)
    reads = v.account.reads
    lot_cache.get(v, 10)
    check("ручной сброс (продажа) -> чтение с FunPay", v.account.reads == reads + 1)
    check("лота нет на FunPay -> None, снимок не создаётся",
          lot_cache.get(v, 999) is None and lot_cache.get(v, 999) is None and v.account.reads == reads + 3)

    v = make_v("vtx_lc_off.db", {10: lot_form(10)}, cache_ttl=0)
    lot_cache.get(v, 10)
    lot_cache.get(v, 10)
    check("lotCacheTtl = 0 выключает снимки: каждое чтение — с FunPay", v.account.reads == 2)

    v = make_v("vtx_lc_ttl.db", {10: lot_form(10)}, cache_ttl=600)
    lot_cache.get(v, 10)
    with v.db._connect() as conn:
        conn.execute("UPDATE lot_snapshots SET ts = ts - 700;")
    lot_cache.get(v, 10)
    check("снимок старше TTL не используется", v.account.reads == 2)


def test_restock():
    print("\n=== ресток: решение по снимку, покупка и запись — по свежему чтению ===")
    L, P = 500, 67
    v = make_v("vtx_lc_restock.db", {L: lot_form(L, "A\nB\nC")})
    v.db.set_shop_restock(L, position_id=P, restock_enabled=1, min_stock=2, buy_restock=3)
    shop_sync.restock_lots(v)
    shop_sync.restock_lots(v)
    shop_sync.restock_lots(v)
    check("ключей хватает: три прохода рестока = одно чтение лота, покупок нет",
          v.account.reads == 1 and v.shop.bought == 0 and not v.account.saved)

    # снимок прочитал «демпер» (другое подключение к той же БД) — ресток его использует
    v = make_v("vtx_lc_restock2.db", {L: lot_form(L, "A\nB\nC")})
    v.db.set_shop_restock(L, position_id=P, restock_enabled=1, min_stock=2, buy_restock=3)
    dumper_v = NS(db=Database(v.db.path), account=v.account)
    lot_cache.get(dumper_v, L)
    reads = v.account.reads
    shop_sync.restock_lots(v)
    check("лот уже прочитан демпером -> ресток с FunPay не читает", v.account.reads == reads)

    # продажа: ключей стало мало
    v.account.lots[L]["secrets"] = "C"
    shop_sync.restock_lots(v)
    check("без сброса снимка ресток ещё видит старое количество (до TTL)", v.shop.bought == 0)
    lot_cache.drop(v, L)                      # это делает обработчик нового заказа
    done = shop_sync.restock_lots(v)
    check("после сброса по продаже: ресток перечитал лот и докупил 3 ключа",
          done == 1 and v.shop.bought == 3)
    check("ключи дописаны в конец, старый ключ на месте",
          lines(v.account.lots[L]["secrets"])[0] == "C" and len(lines(v.account.lots[L]["secrets"])) == 4)
    check("ни одной попытки сохранить лот из снимка", v.account.cached_save_attempts == 0)

    # по снимку ключей мало, а на сайте их уже добавили вручную -> деньги не тратим
    v = make_v("vtx_lc_restock3.db", {L: lot_form(L, "A")})
    v.db.set_shop_restock(L, position_id=P, restock_enabled=1, min_stock=2, buy_restock=3)
    lot_cache.get(v, L)                       # снимок: 1 ключ
    v.account.lots[L]["secrets"] = "A\nM1\nM2"   # владелец добавил ключи руками на сайте
    reads = v.account.reads
    shop_sync.restock_lots(v)
    check("по снимку мало ключей -> перед покупкой лот перечитан, ключей хватает, покупки нет",
          v.account.reads == reads + 1 and v.shop.bought == 0 and not v.account.saved)

    # по снимку авто-выдача включена, а на сайте её выключили -> не покупаем
    v = make_v("vtx_lc_restock4.db", {L: lot_form(L, "")})
    v.db.set_shop_restock(L, position_id=P, restock_enabled=1, min_stock=2, buy_restock=3)
    lot_cache.get(v, L)
    v.account.lots[L]["auto_delivery"] = ""
    shop_sync.restock_lots(v)
    check("авто-выдачу выключили на сайте -> перед покупкой это замечено, покупки нет", v.shop.bought == 0)

    # невыданные ключи в буфере -> лот читается свежим, снимок не используется
    v = make_v("vtx_lc_restock5.db", {L: lot_form(L, "A\nB\nC")})
    v.db.set_shop_restock(L, position_id=P, restock_enabled=1, min_stock=2, buy_restock=3)
    lot_cache.get(v, L)
    v.account.lots[L]["secrets"] = "B\nC"     # «A» продан уже после снимка
    v.db.add_shop_keys(L, P, 1, ["BUF-1"], unit_cost=1.0)
    shop_sync.restock_lots(v)
    got = lines(v.account.lots[L]["secrets"])
    check("досыл из буфера идёт по свежему лоту: проданный ключ «A» не вернулся",
          got == ["B", "C", "BUF-1"] and v.account.cached_save_attempts == 0)


def test_autoprice():
    print("\n=== авто-цена: решение по снимку, изменение цены — по свежему чтению ===")
    L = 600
    at_floor = str(shop_sync._min_lot_price(5.0, "0"))
    v = make_v("vtx_lc_price.db", {L: lot_form(L, "", price=at_floor)})
    row = {"markup": "0"}
    check("цена равна безубытку -> менять нечего", shop_sync._enforce_autoprice(v, L, 5.0, row) is False)
    shop_sync._enforce_autoprice(v, L, 5.0, row)
    check("повторная проверка — без чтения с FunPay", v.account.reads == 1 and not v.account.saved)

    floor = shop_sync._min_lot_price(11.0, "0")
    changed = shop_sync._enforce_autoprice(v, L, 11.0, row)
    check("закупка подорожала -> лот перечитан с FunPay и поднят до безубытка",
          changed is True and v.account.reads == 2 and float(v.account.lots[L]["price"]) == floor)
    check("сохранён свежий лот, а не снимок", v.account.cached_save_attempts == 0
          and len(v.account.saved) == 1)
    check("замок лота отпущен", v.db.acquire_lot_lock(L, "probe", ttl=5) is True)
    v.db.release_lot_lock(L, "probe")

    # по снимку цену надо поднять, а на сайте её уже подняли вручную -> ничего не сохраняем
    v = make_v("vtx_lc_price2.db", {L: lot_form(L, "", price="10.0")})
    lot_cache.get(v, L)
    v.account.lots[L]["price"] = str(floor)
    check("цену уже подняли вручную: после свежего чтения сохранять нечего",
          shop_sync._enforce_autoprice(v, L, 11.0, row) is False and not v.account.saved)

    # лот выключили на сайте после снимка -> свежая проверка это видит
    v = make_v("vtx_lc_price3.db", {L: lot_form(L, "", price="10.0")})
    lot_cache.get(v, L)
    v.account.lots[L]["active"] = ""
    check("лот выключен на сайте: по свежему чтению цену не трогаем",
          shop_sync._enforce_autoprice(v, L, 11.0, row) is False and not v.account.saved)


def test_dumper():
    print("\n=== демпер: решение по снимку, сохранение — по свежему чтению ===")
    if not os.path.exists(os.path.join(ROOT, "configs", "_main.cfg")):
        print("[--] пропущено: модуль демпера требует configs/_main.cfg (на чистой копии его нет)")
        return
    cwd = os.getcwd()
    try:
        import dumper
    finally:
        os.chdir(cwd)

    L = "700"

    class Cfg:
        data = {"max_limit": "", "min_limit": "", "only_autodelivery": "0", "only_online": "0",
                "product_price": "1", "markup": "0", "dumping_percent": "1", "lots_filter": ""}

        def get(self, lot_id, key):
            return self.data[key]

        def getboolean(self, lot_id, key):
            return self.data[key] == "1"

    def rival(price):
        return NS(price=price, seller=NS(username="rival", seller_online=True), auto_delivery=True,
                  title="Gems", html='<a data-f-type="gems" href="#">x</a>')

    v = make_v("vtx_lc_dumper.db", {int(L): lot_form(L, "K1\nK2", price="10.0")})
    v.ADUMP_CFG = Cfg()
    same = [rival(10.0)]
    dumper._dump_locked(v, L, same)               # первый проход выставляет цену под соперника
    v.account.saved.clear()
    r1 = dumper._dump_locked(v, L, same)          # снимок сброшен сохранением -> чтение с FunPay
    reads = v.account.reads
    r2 = dumper._dump_locked(v, L, same)
    r3 = dumper._dump_locked(v, L, same)
    check("цена не меняется: повторные проходы демпера лот с FunPay не читают",
          [r1, r2, r3] == [(False, "Price not changed")] * 3 and v.account.reads == reads
          and not v.account.saved)

    v.account.lots[int(L)]["secrets"] = "K2"          # «K1» продан после снимка
    dumped, note = dumper._dump_locked(v, L, [rival(6.0)])
    check("соперник подешевел -> демпер перечитал лот и сохранил новую цену",
          dumped is True and v.account.reads == reads + 1 and len(v.account.saved) == 1)
    check("сохранён свежий лот: проданный ключ «K1» не вернулся",
          v.account.lots[int(L)]["secrets"] == "K2" and v.account.cached_save_attempts == 0)
    reads = v.account.reads
    dumper._dump_locked(v, L, [rival(6.0)])
    check("после сохранения снимок сброшен: следующий проход читает лот с FunPay",
          v.account.reads == reads + 1)


def test_handlers():
    print("\n=== сброс снимков по событиям ===")
    import handlers
    L = 800
    v = make_v("vtx_lc_handlers.db", {L: lot_form(L, "A"), 801: lot_form(801, "B")})
    v.db.upsert_lots([(L, 1, 0, "Гемы 30"), (801, 1, 0, "Гемы 80")])
    lot_cache.get(v, L)
    lot_cache.get(v, 801)
    handlers.lot_cache_new_order_handler(v, NS(order=NS(description="Гемы 30, 1 шт.")))
    reads = v.account.reads
    lot_cache.get(v, 801)
    lot_cache.get(v, L)
    check("новый заказ сбрасывает снимок только своего лота", v.account.reads == reads + 1)
    handlers.lot_cache_new_order_handler(v, NS(order=NS(description="Неизвестный товар")))
    reads = v.account.reads
    lot_cache.get(v, 801)
    lot_cache.get(v, L)
    check("заказ с неопределённым лотом сбрасывает все снимки", v.account.reads == reads + 2)
    handlers.start_lot_cache_handler(v)
    reads = v.account.reads
    lot_cache.get(v, L)
    check("старт бота сбрасывает все снимки", v.account.reads == reads + 1)
    check("обработчик сброса стоит первым среди обработчиков нового заказа",
          handlers.BIND_TO_NEW_ORDER[0] is handlers.lot_cache_new_order_handler)


if __name__ == "__main__":
    test_storage()
    test_cache()
    test_restock()
    test_autoprice()
    test_dumper()
    test_handlers()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
