# -*- coding: utf-8 -*-
"""
Регрессионные тесты учёта заказов (Фаза 1a): сопоставление лота, БД, синхронизация.

Запуск из корня проекта:
    venv\\Scripts\\python.exe tests\\test_orders.py

Не требует внешних зависимостей и сети. Код выхода != 0 при любом провале.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from FunPayAPI.common.enums import OrderStatuses
from Utils.lot_matcher import resolve_lot, match_lot
from Utils.db import Database
from Utils import orders

COLUMNS = ["ID Заказа", "Товар", "ID Лота", "Сумма", "Количество", "Статус", "Дата", "Время"]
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


# --- реальные данные (lot_id -> title из auto_dumping.cfg) ---
REGISTRY = [
    (34701633, "60 UC, Пополнение по ID"),
    (34712588, "660 UC, Пополнение по ID"),
    (55398297, "60 UC, Пополнение кодом"),
    (55398548, "660 UC, Пополнение кодом"),
    (41404141, "100 робуксов, RU"),
    (41404147, "100 робуксов, Global"),
]


def test_matcher():
    print("\n=== Сопоставление заказ -> ID лота ===")
    cases = [
        ("660 UC, Пополнение по ID", 34712588),   # 60 ⊂ 660
        ("60 UC, Пополнение по ID", 34701633),
        ("660 UC, Пополнение кодом", 55398548),    # по ID vs кодом
        ("100 робуксов, Global", 41404147),        # RU vs Global
        ("100 робуксов, RU", 41404141),
        ("  660 UC,   Пополнение по ID  ", 34712588),  # нормализация
        ("Неизвестный товар", None),
    ]
    for desc, expected in cases:
        lot_id, _ = resolve_lot(desc, REGISTRY)
        check(f"{desc!r} -> {lot_id}", lot_id == expected)


def test_tricky_descriptions():
    """Реальные особенности FunPay: мусор-префикс, регион-суффикс, неоднозначность."""
    print("\n=== Особенности описаний FunPay ===")

    # 1. Мусор в начале описания ("Xbox, Apex Legends, ...") — префикс не мешает.
    apex = [
        (59116295, "🚀 Apex Legends – 1000 Coins ⚡ Мгновенная выдача | 100% рабочий ключ | Все регионы XBOX ⚡"),
        (59117500, "🚀 Apex Legends – 11500 Coins ⚡ Мгновенная выдача | 100% рабочий ключ | Все регионы XBOX ⚡"),
        (16070203, "🔥Моментальная выдача!🔥 Apex: 1000 Coins✅100% ВАЛИД✅🔑 ЛЮБОЙ РЕГИОН EA / ORIGIN 🔑🅰"),
    ]
    lid, _ = resolve_lot(
        "Xbox, Apex Legends, 🚀 Apex Legends – 1000 Coins ⚡ Мгновенная выдача | 100% рабочий ключ | Все регионы XBOX ⚡, 1000 монет",
        apex)
    check("мусор-префикс: Apex 1000 XBOX -> 59116295 (не 11500, не EA)", lid == 59116295)

    # 2. Регион-суффикс, полные названия в реестре — различаем верно.
    roblox = [
        (45451718, "2000 робуксов, Россия"),
        (45451738, "2000 робуксов, Другие страны"),
    ]
    lid_ru, _ = resolve_lot("2000 робуксов, Россия", roblox)
    lid_ot, _ = resolve_lot("2000 робуксов, Другие страны", roblox)
    check("регион-суффикс: 'Россия' -> 45451718", lid_ru == 45451718)
    check("регион-суффикс: 'Другие страны' -> 45451738", lid_ot == 45451738)

    # 3. Неоднозначность: в реестре одинаковое базовое название без региона.
    #    Матчер НЕ должен молча угадывать — помечает ambiguous.
    base_only = [
        (45451718, "2000 робуксов"),
        (45451738, "2000 робуксов"),
    ]
    r = match_lot("2000 робуксов, Россия", base_only)
    check("неоднозначность детектируется (ambiguous=True)", r["ambiguous"] is True)
    check("неоднозначность: перечислены оба лота", set(r["tied_ids"]) == {45451718, 45451738})

    # 4. Однозначный случай неоднозначным НЕ помечается.
    r2 = match_lot("2000 робуксов, Россия", roblox)
    check("однозначный случай: ambiguous=False", r2["ambiguous"] is False and r2["lot_id"] == 45451718)


def test_db():
    print("\n=== БД ===")
    db = fresh_db("vtx_test_db.db")
    db.replace_lots([(lid, 1013, 0, t) for lid, t in REGISTRY])
    check("реестр лотов записан", db.lots_count() == len(REGISTRY))
    n1 = db.insert_order(order_id="A1", lot_id=1, status="Оплачен")
    n2 = db.insert_order(order_id="A1", lot_id=1, status="Оплачен")
    check("идемпотентность вставки", n1 is True and n2 is False)
    check("1 несинхронизированный", len(db.get_unsynced_orders()) == 1)
    db.mark_synced("A1")
    check("mark_synced", len(db.get_unsynced_orders()) == 0)
    db.set_order_status("A1", "Закрыт")
    check("смена статуса -> ресинк", len(db.get_unsynced_orders()) == 1)


# --- mock-таблица для интеграции ---
class FakeWorksheet:
    def __init__(self):
        self.rows = []
        self._properties = {"sheetId": 0}
    def get(self, rng): return [COLUMNS]
    def col_values(self, col): return ["ID Заказа"] + [str(r[col - 1]) for r in self.rows]
    def append_row(self, values): self.rows.append(list(values))
    def update_cell(self, r, c, value): self.rows[r - 2][c - 1] = value
    def clear(self): self.rows = []
    def update(self, **kw): pass


class FakeSpreadsheet:
    def __init__(self): self.ws = FakeWorksheet()
    def get_worksheet(self, i): return self.ws
    def batch_update(self, body): pass


class FakeOrder:
    def __init__(self, oid, desc, price, amount, buyer, status):
        self.id, self.description, self.price = oid, desc, price
        self.amount, self.buyer_username, self.status = amount, buyer, status


class FakeAccount:
    def __init__(self, sells): self._sells = sells
    def get_sells(self): return None, list(self._sells)


class FakeVertex:
    def __init__(self, db, sheet, account):
        self.db, self.spreadsheet, self.account, self.tg_profile = db, sheet, account, None


def test_integration():
    print("\n=== Интеграция orders.py (mock-таблица) ===")
    db = fresh_db("vtx_test_int.db")
    db.replace_lots([(lid, 1013, 0, t) for lid, t in REGISTRY])
    sheet = FakeSpreadsheet()
    v = FakeVertex(db, sheet, FakeAccount([]))
    rows = lambda: sheet.ws.rows

    o1 = FakeOrder("ORD1", "660 UC, Пополнение по ID", 8.5, 1, "A", OrderStatuses.PAID)
    orders.register_order(v, o1); orders.sync_pending_orders(v)
    check("заказ в таблице с верным ID лота", len(rows()) == 1 and rows()[0][2] == 34712588)

    orders.register_order(v, o1); orders.sync_pending_orders(v)
    check("нет дубля", len(rows()) == 1)

    o1c = FakeOrder("ORD1", "660 UC, Пополнение по ID", 8.5, 1, "A", OrderStatuses.CLOSED)
    orders.register_status_change(v, o1c); orders.sync_pending_orders(v)
    check("статус обновлён в той же строке", len(rows()) == 1 and rows()[0][5] == "Закрыт")

    o2 = FakeOrder("ORD2", "100 робуксов, Global", 2.67, 2, "B", OrderStatuses.PAID)
    v.account = FakeAccount([o1, o2])
    added = orders.reconcile_orders(v); orders.sync_pending_orders(v)
    check("сверка добавила пропущенный заказ", added == 1 and len(rows()) == 2 and rows()[1][2] == 41404147)

    orders.seed_from_sheet(v)
    orders.reconcile_orders(v); orders.sync_pending_orders(v)
    check("seed предотвращает дубли существующих", len(rows()) == 2)


if __name__ == "__main__":
    test_matcher()
    test_tricky_descriptions()
    test_db()
    test_integration()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
