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
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# Windows-консоль по умолчанию cp1251 — кириллица/эмодзи в выводе иначе роняют print.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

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
    db.upsert_lots([(lid, 1013, 0, t) for lid, t in REGISTRY])
    check("реестр лотов записан", db.lots_count() == len(REGISTRY))
    n1 = db.insert_order(order_id="A1", lot_id=1, status="Оплачен")
    n2 = db.insert_order(order_id="A1", lot_id=1, status="Оплачен")
    check("идемпотентность вставки", n1 is True and n2 is False)
    check("1 несинхронизированный", len(db.get_unsynced_orders()) == 1)
    db.mark_synced("A1")
    check("mark_synced", len(db.get_unsynced_orders()) == 0)
    db.set_order_status("A1", "Закрыт")
    check("смена статуса -> ресинк", len(db.get_unsynced_orders()) == 1)

    # mark_synced со снимком: параллельное изменение (новый статус/вылеченный лот) НЕ затирается
    db.mark_synced("A1", status="Оплачен", lot_id=1)   # снимок устарел (статус уже «Закрыт»)
    check("mark_synced: устаревший снимок не применился", len(db.get_unsynced_orders()) == 1)
    db.mark_synced("A1", status="Закрыт", lot_id=1)    # свежий снимок
    check("mark_synced: свежий снимок применился", len(db.get_unsynced_orders()) == 0)
    db.set_order_lot("A1", 2, "Другой лот")            # самолечение сменило лот -> ресинк
    db.mark_synced("A1", status="Закрыт", lot_id=1)    # выгрузка шла со старым лотом
    check("mark_synced: вылеченный лот не затёрт", len(db.get_unsynced_orders()) == 1)
    db.mark_synced("A1", status="Закрыт", lot_id=2)
    check("mark_synced: после выгрузки нового лота — синхронизирован", len(db.get_unsynced_orders()) == 0)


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
    def batch_update(self, data, **kw):
        # применяет [{'range': 'B5:C5'|'F5', 'values': [[...]]}] к self.rows (как gspread)
        import re as _re
        for item in data:
            m = _re.match(r"([A-Z])(\d+)", item["range"])
            col, row = ord(m.group(1)) - ord("A") + 1, int(m.group(2))
            for i, val in enumerate(item["values"][0]):
                self.rows[row - 2][col - 1 + i] = val


class FakeSpreadsheet:
    def __init__(self): self.ws = FakeWorksheet()
    def get_worksheet(self, i): return self.ws
    def batch_update(self, body): pass


class FakeOrder:
    def __init__(self, oid, desc, price, amount, buyer, status, date=None):
        self.id, self.description, self.price = oid, desc, price
        self.amount, self.buyer_username, self.status = amount, buyer, status
        self.date = date


class FakeAccount:
    def __init__(self, sells): self._sells = sells
    def get_sells(self, start_from=None, **kwargs): return None, list(self._sells)


class FakeVertex:
    def __init__(self, db, sheet, account):
        self.db, self.spreadsheet, self.account, self.tg_profile = db, sheet, account, None


def test_integration():
    print("\n=== Интеграция orders.py (mock-таблица) ===")
    db = fresh_db("vtx_test_int.db")
    db.upsert_lots([(lid, 1013, 0, t) for lid, t in REGISTRY])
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

    # Самолечение ДОЕЗЖАЕТ до таблицы: заказ уже в таблице с пустым лотом, потом лот вылечился —
    # существующая строка дозаполняется (раньше else-ветка upsert писала только статус).
    o2 = FakeOrder("ORD2", "9999 Неизвестный товар", 1.0, 1, "C", OrderStatuses.PAID)
    orders.register_order(v, o2); orders.sync_pending_orders(v)
    r2 = next(r for r in rows() if r[0] == "ORD2")
    check("заказ неизвестного лота в таблице с пустым ID лота", r2[2] is None)
    db.upsert_lots([(777, 1013, 0, "9999 Неизвестный товар")], full_refresh=False)
    orders.reresolve_unmatched_orders(v)
    orders.sync_pending_orders(v)
    r2 = next(r for r in rows() if r[0] == "ORD2")
    check("вылеченный ID лота дозаполнен в СУЩЕСТВУЮЩЕЙ строке", r2[2] == 777)
    check("название лота дозаполнено", r2[1] == "9999 Неизвестный товар")
    check("дубль строки не появился", sum(1 for r in rows() if r[0] == "ORD2") == 1)

    # === Догон офлайн-заказов по ID (стоп на первом известном), без дат ===
    # В БД уже есть ORD1 (известный). get_sells отдаёт (свежие->старые): 2 новых, затем известный
    # ORD1, затем ещё более старый (не в БД). Догон добавляет новые и ОСТАНАВЛИВАЕТСЯ на ORD1.
    o_new1 = FakeOrder("NEW1", "100 робуксов, Global", 2.67, 1, "X", OrderStatuses.PAID)
    o_new2 = FakeOrder("NEW2", "660 UC, Пополнение по ID", 8.5, 1, "Y", OrderStatuses.PAID)
    o_older = FakeOrder("OLDER1", "60 UC, Пополнение по ID", 3.0, 1, "Z", OrderStatuses.CLOSED)
    v.account = FakeAccount([o_new1, o_new2, o1, o_older])   # o1 = ORD1 уже в БД -> граница
    n_catch = orders.catch_up_missed_orders(v); orders.sync_pending_orders(v)
    check("догон добавил 2 новых офлайн-заказа",
          n_catch == 2 and db.order_exists("NEW1") and db.order_exists("NEW2"))
    check("догон остановился на известном (старый не тронут)", not db.order_exists("OLDER1"))
    check("догнанные заказы попали в таблицу",
          any(r[0] == "NEW1" for r in rows()) and any(r[0] == "NEW2" for r in rows()))

    # Повторный догон — 0 (первый же заказ уже известен).
    check("догон идемпотентен (0 при повторе)", orders.catch_up_missed_orders(v) == 0)

    # На пустой БД догон ничего не тянет (нет границы -> не тащим всю историю).
    empty_db = fresh_db("vtx_test_catchup_empty.db")
    empty_db.upsert_lots([(lid, 1013, 0, t) for lid, t in REGISTRY])
    ev = FakeVertex(empty_db, FakeSpreadsheet(), FakeAccount([o_new1, o_new2]))
    check("догон на пустой БД ничего не добавляет", orders.catch_up_missed_orders(ev) == 0)


def test_registry_memory():
    print("\n=== Реестр с памятью (распроданные лоты, история названий, самолечение NULL) ===")
    db = fresh_db("vtx_test_registry.db")
    sheet = FakeSpreadsheet()
    v = FakeVertex(db, sheet, FakeAccount([]))

    # Полный реестр из «профиля»: 2 лота.
    db.upsert_lots([(101, 1013, 0, "60 UC, Пополнение кодом"),
                    (102, 1013, 0, "HKD, Подарочная карта, 40")])

    # 1. Лот 102 распродался -> пропал из профиля -> обновление реестра БЕЗ него.
    db.upsert_lots([(101, 1013, 0, "60 UC, Пополнение кодом")])
    check("распроданный лот НЕ удалён из реестра", db.lots_count() == 2)
    m = orders.resolve_order_lot(v, "HKD, Подарочная карта, 40, 1 шт.")
    check("заказ распроданного лота матчится (2-й проход)", m["lot_id"] == 102 and not m["ambiguous"])
    m_live = orders.resolve_order_lot(v, "60 UC, Пополнение кодом")
    check("живой активный лот матчится как раньше (1-й проход)", m_live["lot_id"] == 101)

    # 2. Переименование: тот же ID, новое название. Заказ под СТАРЫМ названием матчится по истории.
    db.upsert_lots([(101, 1013, 0, "60 UC МГНОВЕННО (код)")])
    m_old = orders.resolve_order_lot(v, "60 UC, Пополнение кодом, 2 шт.")
    check("старое название после переименования матчится (история)", m_old["lot_id"] == 101)
    m_new = orders.resolve_order_lot(v, "60 UC МГНОВЕННО (код)")
    check("новое название матчится (активный)", m_new["lot_id"] == 101)

    # 3. Приоритет активного: новый активный лот с названием, которое исторически было у другого.
    db.upsert_lots([(101, 1013, 0, "60 UC МГНОВЕННО (код)"),
                    (103, 1013, 0, "HKD, Подарочная карта, 40")])
    m_pri = orders.resolve_order_lot(v, "HKD, Подарочная карта, 40")
    check("активный лот приоритетнее исторического (без ложной неоднозначности)",
          m_pri["lot_id"] == 103 and not m_pri["ambiguous"])

    # 4. Пустое обновление (сбой парсинга профиля) реестр НЕ обнуляет.
    check("пустое обновление -> реестр не тронут", db.upsert_lots([]) == 0 and db.lots_count() == 3)
    check("активные кандидаты уцелели", len(db.get_lot_candidates(active_only=True)) > 0)

    # 5. Самолечение: заказ неизвестного лота -> NULL; лот появился в реестре -> дозаполнился + ресинк.
    o = FakeOrder("NULL1", "2800 V-Bucks Fortnite", 12.0, 1, "B", OrderStatuses.PAID)
    orders.register_order(v, o)
    row = db.get_order("NULL1")
    check("заказ неизвестного лота записан с NULL", row is not None and row["lot_id"] is None)
    db.mark_synced("NULL1")   # имитируем «уже выгружен в таблицу с NULL»
    db.upsert_lots([(104, 1013, 0, "2800 V-Bucks Fortnite")], full_refresh=False)
    healed = orders.reresolve_unmatched_orders(v)
    row2 = db.get_order("NULL1")
    check("самолечение дозаполнило лот", healed == 1 and row2["lot_id"] == 104)
    check("вылеченный заказ помечен на ресинк в таблицу", row2["synced"] == 0)
    check("повторное самолечение идемпотентно", orders.reresolve_unmatched_orders(v) == 0)

    # 6. Распроданный БОЛЕЕ КОНКРЕТНЫЙ лот побеждает активный короткий (старый 2-проходный матчер
    #    ошибался: заказ «660 uc…» уходил активному «60 uc…», до истории дело не доходило).
    db.upsert_lots([(105, 1013, 0, "60 UC, Пополнение по ID"),
                    (106, 1013, 0, "660 UC, Пополнение по ID")])
    db.upsert_lots([(105, 1013, 0, "60 UC, Пополнение по ID")])   # 106 распродан -> active=0
    m_long = orders.resolve_order_lot(v, "660 UC, Пополнение по ID, 2 шт.")
    check("распроданный конкретный лот побеждает активный короткий",
          m_long["lot_id"] == 106 and not m_long["ambiguous"])
    m_short = orders.resolve_order_lot(v, "60 UC, Пополнение по ID, 1 шт.")
    check("короткий заказ по-прежнему уходит активному короткому лоту", m_short["lot_id"] == 105)

    # 7. Переименование без ложной неоднозначности: лот 107 переименован (старое имя в истории),
    #    лот 108 теперь носит это имя. Заказ по имени должен уйти 108 (текущее название бьёт
    #    историческое при ничьей), а не помечаться ambiguous.
    db.upsert_lots([(107, 1013, 0, "777 Gems"), (108, 1013, 0, "Другой товар")])
    db.upsert_lots([(107, 1013, 0, "777 Gems Global"), (108, 1013, 0, "777 Gems")])
    m_ren = orders.resolve_order_lot(v, "777 Gems, 1 шт.")
    check("текущее название бьёт историческое при ничьей (без ложной неоднозначности)",
          m_ren["lot_id"] == 108 and not m_ren["ambiguous"])


if __name__ == "__main__":
    test_matcher()
    test_tricky_descriptions()
    test_db()
    test_integration()
    test_registry_memory()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
