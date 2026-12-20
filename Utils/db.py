"""
Локальная база данных FunPay Vertex (SQLite) — единый источник правды.

Хранит:
  - lots    : реестр лотов продавца (id оффера FunPay + подкатегория + название)
              для надёжного сопоставления «заказ -> ID лота».
  - orders  : заказы (для учёта в Google Sheets без пропусков и с корректным ID лота).

Особенности:
  - Режим WAL: к БД можно безопасно обращаться одновременно из основного бота
    и из отдельного процесса демпера, а также из разных потоков.
  - На каждую операцию открывается своё короткоживущее соединение — не нужно
    заботиться о разделении соединения между потоками.
"""
from __future__ import annotations

import configparser
import logging
import os
import re
import sqlite3
import time
from datetime import datetime
from threading import Lock
from typing import Any, Iterable

logger = logging.getLogger("FPV.db")

DEFAULT_DB_PATH = "storage/vertex.db"

# ---- настройки автодемпинга (таблица dumping_settings) ----
# 11 «живых» полей секции лота из старого configs/auto_dumping.cfg
# (мёртвые fakePrice/realPrice из удалённого Fake Price НЕ переносим).
_DUMPING_COLS = ("name", "enabled", "only_online", "only_autodelivery",
                 "dumping_percent", "max_limit", "min_limit", "lots_filter",
                 "product_price", "markup")
_DUMPING_BOOL_COLS = frozenset(("enabled", "only_online", "only_autodelivery"))
# Шаблон по умолчанию при добавлении лота (как старый add_lot в панели).
_DUMPING_DEFAULTS = {
    "name": "", "enabled": 1, "only_online": 0, "only_autodelivery": 0,
    "dumping_percent": "1.0", "max_limit": "", "min_limit": "", "lots_filter": "",
    "product_price": "", "markup": "",
}
_BOOL_TRUE = frozenset(("1", "yes", "true", "on"))
_BOOL_FALSE = frozenset(("0", "no", "false", "off", ""))
_UNSET = object()   # маркер «fallback не передан» (как configparser._UNSET)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _to_db_bool(v) -> int:
    return 1 if str(v).strip().lower() in _BOOL_TRUE else 0


# ---- Фаза 3: комбинированные лоты (shop_restock.recipe) ----
# Состав одной продажи лота: «69x1+68x2» = 1 ключ позиции 69 и 2 ключа позиции 68 в ОДНОЙ строке
# secrets («K69 + K68 + K68»). Пусто — обычный лот: 1 ключ позиции position_id в строке.
BUNDLE_SEP = " + "   # разделитель ключей в одной строке secrets
KEY_HELD = 2         # shop_keys.delivered: ключ куплен, но ждёт остальные ключи состава
                     # (0 — строка готова к выдаче, 1 — выдана / вошла в собранную строку)
RECIPE_MAX_PARTS = 5     # позиций в составе
RECIPE_MAX_KEYS = 10     # ключей в одной продаже суммарно (защита от опечатки вида 68x200)


def parse_recipe(text) -> list[tuple[int, int]]:
    """«69x1 + 68x2» -> [(69, 1), (68, 2)]. Количество можно опустить («69» = 69x1); знак
    количества — x / х (кириллица) / *; разделитель позиций — + или запятая. Повтор позиции
    складывается. Порядок сохраняется — в этом порядке ключи идут в строке. ValueError с
    понятным текстом — на любой мусор."""
    parts = [p.strip() for p in re.split(r"[+,;]", str(text or "")) if p.strip()]
    if not parts:
        raise ValueError("состав пуст")
    out: dict[int, int] = {}
    for part in parts:
        m = re.fullmatch(r"(\d+)(?:\s*[xXхХ*×]\s*(\d+))?", part)
        if not m:
            raise ValueError(f"не понял «{part}» — нужен вид ID или IDxКОЛ-ВО, например 69x1 + 68x2")
        pid, qty = int(m.group(1)), int(m.group(2) or 1)
        if pid < 1 or qty < 1:
            raise ValueError(f"в «{part}» ID и количество должны быть больше 0")
        out[pid] = out.get(pid, 0) + qty
    if len(out) > RECIPE_MAX_PARTS:
        raise ValueError(f"слишком много позиций в составе (максимум {RECIPE_MAX_PARTS})")
    if sum(out.values()) > RECIPE_MAX_KEYS:
        raise ValueError(f"слишком много ключей в одной продаже (максимум {RECIPE_MAX_KEYS})")
    return list(out.items())


def format_recipe(recipe, pretty: bool = False) -> str:
    """[(69, 1), (68, 2)] -> «69x1+68x2» (для БД) или «69×1 + 68×2» (для человека)."""
    if pretty:
        return " + ".join(f"{p}×{q}" for p, q in recipe)
    return "+".join(f"{p}x{q}" for p, q in recipe)


# ---- Фаза 3: настройки авто-рестока магазина (таблица shop_restock) ----
_SHOP_RESTOCK_COLS = ("position_id", "restock_enabled", "min_stock", "buy_restock", "units_per_sale",
                      "recipe", "operator", "auto_off")

# ---- Операторские заказы (таблица operator_orders): состояния ----
# await_email   — заказ FunPay оплачен, ждём от покупателя почту аккаунта;
# await_confirm — почта распознана, ждём «да»;
# buying        — подтверждено, покупка в DPGame ещё не сделана (ждёт баланс/доступность);
# purchasing    — POST покупки отправлен, ответ ещё не записан (после сбоя = исход неизвестен);
# in_work       — заказ DPGame создан, оператор выполняет (в т.ч. ждёт код входа);
# done / manager / closed — конец: выполнен / передан менеджеру / возврат на FunPay до покупки.
OP_ACTIVE_STATES = ("await_email", "await_confirm", "buying", "purchasing", "in_work")
_OP_COLS = ("lot_id", "position_id", "chat_id", "buyer", "amount", "done_units", "state", "email",
            "dp_order_id", "dp_status", "code_req", "code_asked_ts", "reminders", "last_buyer_ts",
            "hint_pending", "state_ts", "unit_cost", "note")


def _coerce_shop_field(key: str, value):
    """Приводит значение поля shop_restock к типу БД (все — целые; пусто/None -> NULL)."""
    if value is None or value == "":
        return None
    if key in ("restock_enabled", "operator", "auto_off"):
        return _to_db_bool(value)
    if key == "recipe":
        return str(value)
    return int(value)   # position_id / min_stock / buy_restock / units_per_sale


def _dumping_rows_from_cfg(cfg) -> list[dict]:
    """ConfigParser -> список строк dumping_settings (только 11 живых полей; секции = цифры)."""
    rows = []
    for section in cfg.sections():
        if not str(section).isdigit():
            continue
        d = {"lot_id": int(section)}
        for c in _DUMPING_COLS:
            raw = cfg.get(section, c, fallback=_DUMPING_DEFAULTS[c])
            d[c] = _to_db_bool(raw) if c in _DUMPING_BOOL_COLS else ("" if raw is None else str(raw))
        rows.append(d)
    return rows


class Database:
    def __init__(self, path: str = DEFAULT_DB_PATH):
        self.path = path
        # Сериализуем запись внутри процесса, чтобы не ловить "database is locked"
        # на частых мелких операциях (WAL отвечает за межпроцессный доступ).
        self._write_lock = Lock()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lots (
                    lot_id            INTEGER PRIMARY KEY,
                    subcategory_id    INTEGER,
                    subcategory_type  INTEGER,
                    title             TEXT,
                    active            INTEGER DEFAULT 1,
                    updated_at        TEXT
                );

                -- История названий лотов: НИКОГДА не чистится. Профиль FunPay показывает только
                -- активные лоты, а редактирование меняет название при том же ID — история позволяет
                -- матчеру находить лоты по распроданным/старым названиям (заказы за оффлайн-окно).
                CREATE TABLE IF NOT EXISTS lot_titles (
                    lot_id     INTEGER,
                    title      TEXT,
                    last_seen  TEXT,
                    PRIMARY KEY (lot_id, title)
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id        TEXT PRIMARY KEY,
                    lot_id          INTEGER,
                    lot_title       TEXT,
                    description     TEXT,
                    unit_price      REAL,
                    amount          INTEGER,
                    total_price     REAL,
                    status          TEXT,
                    buyer           TEXT,
                    order_date      TEXT,
                    order_time      TEXT,
                    created_at      TEXT,
                    synced          INTEGER DEFAULT 0,
                    sheet_synced_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_orders_synced ON orders(synced);
                CREATE INDEX IF NOT EXISTS idx_lots_subcat  ON lots(subcategory_id);

                CREATE TABLE IF NOT EXISTS meta (
                    key    TEXT PRIMARY KEY,
                    value  TEXT
                );

                CREATE TABLE IF NOT EXISTS dumping_settings (
                    lot_id            INTEGER PRIMARY KEY,
                    name              TEXT    DEFAULT '',
                    enabled           INTEGER DEFAULT 0,
                    only_online       INTEGER DEFAULT 0,
                    only_autodelivery INTEGER DEFAULT 0,
                    dumping_percent   TEXT    DEFAULT '1.0',
                    max_limit         TEXT    DEFAULT '',
                    min_limit         TEXT    DEFAULT '',
                    lots_filter       TEXT    DEFAULT '',
                    product_price     TEXT    DEFAULT '',
                    markup            TEXT    DEFAULT '',
                    updated_at        TEXT
                );

                -- Фаза 3: маппинг FunPay-лота на позицию магазина + настройки авто-рестока (на лот).
                CREATE TABLE IF NOT EXISTS shop_restock (
                    lot_id          INTEGER PRIMARY KEY,
                    position_id     INTEGER,
                    restock_enabled INTEGER DEFAULT 0,
                    min_stock       INTEGER DEFAULT 0,
                    buy_restock     INTEGER DEFAULT 0,
                    units_per_sale  INTEGER DEFAULT 1,
                    recipe          TEXT,                -- состав комбо-лота «69x1+68x2»; NULL — обычный лот
                    operator        INTEGER DEFAULT 0,   -- 1: позиция выполняется оператором DPGame (без ключей)
                    auto_off        INTEGER DEFAULT 0,   -- 1: лот выключен БОТОМ (нет баланса/позиция недоступна)
                    updated_at      TEXT
                );

                -- Операторские заказы: покупка в DPGame делается ПОСЛЕ оплаты на FunPay, на почту
                -- конкретного покупателя. Строка = один заказ FunPay (amount штук — по очереди).
                CREATE TABLE IF NOT EXISTS operator_orders (
                    fp_order_id   TEXT PRIMARY KEY,
                    lot_id        INTEGER,
                    position_id   INTEGER,
                    chat_id       TEXT,
                    buyer         TEXT,
                    amount        INTEGER DEFAULT 1,
                    done_units    INTEGER DEFAULT 0,
                    state         TEXT,
                    email         TEXT,
                    dp_order_id   TEXT,              -- текущий заказ DPGame
                    dp_status     TEXT,              -- его fulfillment_status на последнем опросе
                    code_req      TEXT,              -- метка запроса кода, на который уже просили покупателя
                    code_asked_ts INTEGER,
                    reminders     INTEGER DEFAULT 0, -- сколько напоминаний отправлено в текущей фазе
                    last_buyer_ts INTEGER,           -- когда покупатель писал в последний раз (для паузы)
                    hint_pending  INTEGER DEFAULT 0, -- 1: почта не найдена, 2: похоже на почту с ошибкой
                    state_ts      INTEGER,           -- когда вошли в текущее состояние
                    unit_cost     REAL,              -- закупка последней штуки
                    note          TEXT,              -- причина передачи менеджеру
                    created_ts    INTEGER,
                    updated_at    TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_operator_orders_state ON operator_orders(state);

                -- Фаза 3: буфер купленных ключей («оплаченные ключи не теряются»). Купили -> сюда
                -- (delivered=0) -> записали в secrets FunPay -> delivered=1. При сбое/рестарте досылаем.
                -- code = готовая строка secrets (у комбо-лота — «KEY + KEY + KEY», unit_cost — за всю
                -- строку); delivered=2 — ключ комбо-лота куплен, но ждёт остальные ключи состава.
                CREATE TABLE IF NOT EXISTS shop_keys (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    lot_id      INTEGER,
                    position_id INTEGER,
                    purchase_id INTEGER,
                    code        TEXT,
                    created_at  TEXT,
                    delivered   INTEGER DEFAULT 0,
                    unit_cost   REAL
                );
                CREATE INDEX IF NOT EXISTS idx_shop_keys_pending ON shop_keys(lot_id, delivered);

                -- Фаза 3: журнал намерений покупки. Строка пишется ДО POST /purchase: если ответ
                -- потерялся (сеть), покупка НЕ повторяется — сверка находит её в истории покупок
                -- магазина и добирает коды (иначе двойное списание или потеря оплаченных ключей).
                -- status: pending (исход неизвестен) / done / failed (не прошла) /
                --         orphan (куплено, но коды не добрались до буфера — добрать по purchase_id) /
                --         awaiting (куплено «под заказ»: код ещё у поставщика — опрашивать заказ order_id).
                CREATE TABLE IF NOT EXISTS shop_purchase_intents (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    lot_id      INTEGER,
                    position_id INTEGER,
                    quantity    INTEGER,
                    status      TEXT DEFAULT 'pending',
                    purchase_id INTEGER,
                    order_id    TEXT,
                    polls       INTEGER DEFAULT 0,   -- awaiting: сколько раз опросили заказ (экспонента)
                    next_poll_ts INTEGER,            -- awaiting: epoch следующего опроса (переживает рестарт)
                    created_at  TEXT,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_shop_intents_open
                    ON shop_purchase_intents(status, lot_id);

                -- Межпроцессный замок на FunPay-лот: save_lot постит ВСЕ поля лота, поэтому демпер
                -- (репрайс) и основной бот (ресток, дозапись secrets) не должны читать-менять-сохранять
                -- один лот одновременно — иначе один затирает запись другого (потеря купленных ключей).
                -- Хранится expires_ts ДЕРЖАТЕЛЯ: протухание судит его собственный ttl, а не ttl
                -- захватчика (иначе короткий ttl демпера крал бы живой длинный замок рестока).
                CREATE TABLE IF NOT EXISTS lot_locks (
                    lot_id      INTEGER PRIMARY KEY,
                    owner       TEXT,
                    expires_ts  INTEGER
                );

                -- Общий «снимок» лота (Utils/lot_cache.py): результат чтения lots/offerEdit, которым
                -- делятся основной бот и демпер, чтобы не читать один лот дважды. Только для решений;
                -- запись в лот — всегда со свежего чтения. payload NULL = снимок сброшен
                -- (dropped_ts — когда: чтение, начатое раньше сброса, сохранять нельзя).
                CREATE TABLE IF NOT EXISTS lot_snapshots (
                    lot_id      INTEGER PRIMARY KEY,
                    ts          REAL,
                    payload     TEXT,
                    dropped_ts  REAL
                );
                """
            )
            # Мягкая миграция существующих БД: колонка lots.active появилась позже.
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(lots);")}
            if "active" not in cols:
                conn.execute("ALTER TABLE lots ADD COLUMN active INTEGER DEFAULT 1;")
            # lot_locks: ранняя версия хранила acquired_ts (протухание судил захватчик — короткий
            # ttl крал живой длинный замок). Замки эфемерны — таблицу безопасно пересоздать.
            lcols = {r["name"] for r in conn.execute("PRAGMA table_info(lot_locks);")}
            if lcols and "expires_ts" not in lcols:
                conn.execute("DROP TABLE lot_locks;")
                conn.execute("CREATE TABLE lot_locks (lot_id INTEGER PRIMARY KEY, owner TEXT, "
                             "expires_ts INTEGER);")
            # shop_restock.recipe (состав комбо-лота) появился позже — мягкая миграция.
            rcols = {r["name"] for r in conn.execute("PRAGMA table_info(shop_restock);")}
            if rcols and "recipe" not in rcols:
                conn.execute("ALTER TABLE shop_restock ADD COLUMN recipe TEXT;")
            if rcols and "operator" not in rcols:
                conn.execute("ALTER TABLE shop_restock ADD COLUMN operator INTEGER DEFAULT 0;")
                conn.execute("ALTER TABLE shop_restock ADD COLUMN auto_off INTEGER DEFAULT 0;")
            # shop_keys.unit_cost (закупочная цена ключа) появилась позже — мягкая миграция.
            # У старых ключей закупка останется NULL: авто-снижение цены они блокируют (безопасно).
            kcols = {r["name"] for r in conn.execute("PRAGMA table_info(shop_keys);")}
            if kcols and "unit_cost" not in kcols:
                conn.execute("ALTER TABLE shop_keys ADD COLUMN unit_cost REAL;")
            # shop_purchase_intents.order_id (заказ «под заказ» в DPGame) появился позже.
            icols = {r["name"] for r in conn.execute("PRAGMA table_info(shop_purchase_intents);")}
            if icols and "order_id" not in icols:
                conn.execute("ALTER TABLE shop_purchase_intents ADD COLUMN order_id TEXT;")
            if icols and "polls" not in icols:
                conn.execute("ALTER TABLE shop_purchase_intents ADD COLUMN polls INTEGER DEFAULT 0;")
                conn.execute("ALTER TABLE shop_purchase_intents ADD COLUMN next_poll_ts INTEGER;")
            # Засеваем историю названий текущим реестром (разово безвредно: INSERT OR IGNORE).
            conn.execute("INSERT OR IGNORE INTO lot_titles(lot_id, title, last_seen) "
                         "SELECT lot_id, title, updated_at FROM lots WHERE title IS NOT NULL;")

    # ---------------------------------------------------------------- lots
    def upsert_lots(self, lots: Iterable[tuple[int, int | None, int | None, str]],
                    full_refresh: bool = True) -> int:
        """
        Обновляет реестр лотов БЕЗ удаления строк (реестр «помнит» распроданные лоты).

        full_refresh=True (обычное обновление из профиля): лоты, отсутствующие в переданном списке,
        помечаются active=0 и ОСТАЮТСЯ в реестре — профиль FunPay показывает только активные лоты,
        а ID лота умирает лишь при реальном удалении лота (пользователь делает это редко). Раньше
        здесь был DELETE FROM lots — из-за него распроданные за оффлайн лоты «забывались» и их
        заказы получали lot_id=NULL.
        full_refresh=False (досев, напр. из «Моих лотов»): только добавляет/обновляет переданные.

        Каждое название дописывается в историю lot_titles (для матчинга после переименований).
        lots: итерабельный из (lot_id, subcategory_id, subcategory_type, title).
        Возвращает кол-во обработанных лотов.
        """
        now = datetime.now().isoformat(timespec="seconds")
        rows = [(int(lid), sub_id, sub_type, title, now) for lid, sub_id, sub_type, title in lots]
        with self._write_lock, self._connect() as conn:
            if full_refresh:
                if not rows:
                    return 0   # пустой профиль = скорее сбой парсинга, чем «лотов нет» — не трогаем реестр
                conn.execute("UPDATE lots SET active = 0;")
            conn.executemany(
                "INSERT INTO lots(lot_id, subcategory_id, subcategory_type, title, active, updated_at) "
                "VALUES (?, ?, ?, ?, 1, ?) "
                "ON CONFLICT(lot_id) DO UPDATE SET subcategory_id = excluded.subcategory_id, "
                "subcategory_type = excluded.subcategory_type, title = excluded.title, "
                "active = 1, updated_at = excluded.updated_at;",
                rows,
            )
            conn.executemany(
                "INSERT INTO lot_titles(lot_id, title, last_seen) VALUES (?, ?, ?) "
                "ON CONFLICT(lot_id, title) DO UPDATE SET last_seen = excluded.last_seen;",
                [(r[0], r[3], now) for r in rows if r[3]],
            )
        return len(rows)

    def get_lots(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT lot_id, subcategory_id, subcategory_type, title FROM lots;"
            ).fetchall()

    def get_lot_candidates(self, active_only: bool) -> list[tuple[int, str]]:
        """Кандидаты (lot_id, title) для матчера. active_only=True — текущие названия активных лотов
        (обычный живой случай); False — ВСЁ: все лоты реестра + полная история названий."""
        with self._connect() as conn:
            if active_only:
                rows = conn.execute("SELECT lot_id, title FROM lots WHERE active = 1;").fetchall()
            else:
                rows = conn.execute("SELECT lot_id, title FROM lots "
                                    "UNION SELECT lot_id, title FROM lot_titles;").fetchall()
            return [(r["lot_id"], r["title"]) for r in rows if r["title"]]

    def lots_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM lots;").fetchone()[0]

    # -------------------------------------------------------------- orders
    def order_exists(self, order_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM orders WHERE order_id = ? LIMIT 1;", (str(order_id),)
            ).fetchone() is not None

    def orders_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM orders;").fetchone()[0]

    def insert_order(self, **fields: Any) -> bool:
        """
        Идемпотентно добавляет заказ (INSERT OR IGNORE по order_id).
        Возвращает True, если заказ был новым (добавлен), False — если уже был.
        Ожидаемые поля: order_id, lot_id, lot_title, description, unit_price,
        amount, total_price, status, buyer, order_date, order_time.
        """
        fields.setdefault("created_at", datetime.now().isoformat(timespec="seconds"))
        cols = ["order_id", "lot_id", "lot_title", "description", "unit_price",
                "amount", "total_price", "status", "buyer", "order_date",
                "order_time", "created_at"]
        values = [fields.get(c) for c in cols]
        values[0] = str(values[0])
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO orders({', '.join(cols)}) "
                f"VALUES ({', '.join('?' for _ in cols)});",
                values,
            )
            return cur.rowcount > 0

    def set_order_status(self, order_id: str, status: str) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE orders SET status = ?, synced = 0 WHERE order_id = ?;",
                (status, str(order_id)),
            )

    def set_order_lot(self, order_id: str, lot_id: int | None, lot_title: str | None) -> None:
        """Проставляет лот заказу и помечает на ресинк (upsert обновит ту же строку таблицы по ID)."""
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE orders SET lot_id = ?, lot_title = ?, synced = 0 WHERE order_id = ?;",
                (lot_id, lot_title, str(order_id)),
            )

    def get_unmatched_orders(self, limit: int = 500) -> list[sqlite3.Row]:
        """Заказы без определённого лота (lot_id IS NULL) — для самолечения после обновления реестра."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT order_id, description FROM orders WHERE lot_id IS NULL LIMIT ?;", (limit,)
            ).fetchall()

    def get_unsynced_orders(self, limit: int = 100) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM orders WHERE synced = 0 ORDER BY created_at LIMIT ?;",
                (limit,),
            ).fetchall()

    def mark_synced(self, order_id: str, status: str | None = None, lot_id=_UNSET) -> None:
        """Помечает заказ выгруженным в таблицу. status/lot_id — снимок строки, которая РЕАЛЬНО
        ушла в таблицу: если за время выгрузки (секунды сетевого I/O Google Sheets) заказ успел
        измениться (новый статус или вылеченный лот поставили synced=0), пометка НЕ применяется —
        заказ уйдёт в таблицу повторно со свежими данными. Без снимка безусловный UPDATE затирал
        параллельное изменение, и оно застревало несинхронизированным."""
        now = datetime.now().isoformat(timespec="seconds")
        sql = "UPDATE orders SET synced = 1, sheet_synced_at = ? WHERE order_id = ?"
        params: list = [now, str(order_id)]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        if lot_id is not _UNSET:
            sql += " AND lot_id IS ?"
            params.append(lot_id)
        with self._write_lock, self._connect() as conn:
            conn.execute(sql + ";", params)

    def get_order(self, order_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM orders WHERE order_id = ?;", (str(order_id),)
            ).fetchone()

    # ---------------------------------------------------------------- meta
    def get_meta(self, key: str) -> str | None:
        """Читает значение из таблицы meta (напр. watermark 'last_seen_ts')."""
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?;", (key,)).fetchone()
            return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        """Пишет/обновляет значение в таблице meta."""
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                (key, str(value)),
            )

    # ------------------------------------------------------ dumping_settings
    def list_dumping_lot_ids(self) -> list[str]:
        with self._connect() as conn:
            return [str(r[0]) for r in conn.execute(
                "SELECT lot_id FROM dumping_settings ORDER BY rowid;").fetchall()]

    def get_dumping_lot(self, lot_id) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM dumping_settings WHERE lot_id = ?;", (int(lot_id),)
            ).fetchone()

    def get_all_dumping_lots(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM dumping_settings ORDER BY rowid;").fetchall()

    def dumping_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM dumping_settings;").fetchone()[0]

    def add_dumping_lot(self, lot_id, **overrides) -> bool:
        """Идемпотентно добавляет лот в настройки демпинга (INSERT OR IGNORE) с дефолтным шаблоном
        (как старый add_lot). overrides переопределяют дефолты. True, если строка была новой."""
        vals = dict(_DUMPING_DEFAULTS)
        for k, v in overrides.items():
            if k in vals:
                vals[k] = _to_db_bool(v) if k in _DUMPING_BOOL_COLS else ("" if v is None else str(v))
        cols = ("lot_id",) + _DUMPING_COLS + ("updated_at",)
        row = [int(lot_id)] + [vals[c] for c in _DUMPING_COLS] + [_now()]
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO dumping_settings({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))});", row)
            return cur.rowcount > 0

    def set_dumping_field(self, lot_id, key: str, value) -> bool:
        """Обновляет одно поле (key из белого списка _DUMPING_COLS). True, если строка есть и обновлена."""
        if key not in _DUMPING_COLS:
            return False
        value = _to_db_bool(value) if key in _DUMPING_BOOL_COLS else ("" if value is None else str(value))
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE dumping_settings SET {key} = ?, updated_at = ? WHERE lot_id = ?;",
                (value, _now(), int(lot_id)))
            return cur.rowcount > 0

    def delete_dumping_lot(self, lot_id) -> bool:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM dumping_settings WHERE lot_id = ?;", (int(lot_id),))
            return cur.rowcount > 0

    def register_missing_dumping_lots(self, lots: Iterable[tuple], enabled: int = 0) -> int:
        """Добавляет отсутствующие лоты (INSERT OR IGNORE), enabled по умолчанию 0 (авто-регистрация
        новых лотов FunPay). lots: итерабельный (lot_id, name). Возвращает число реально добавленных."""
        vals = dict(_DUMPING_DEFAULTS)
        vals["enabled"] = 1 if enabled else 0
        cols = ("lot_id",) + _DUMPING_COLS + ("updated_at",)
        added = 0
        with self._write_lock, self._connect() as conn:
            now = _now()
            for lot_id, name in lots:
                try:
                    lid = int(lot_id)
                except (TypeError, ValueError):
                    continue
                row = [lid] + [(name or "") if c == "name" else vals[c] for c in _DUMPING_COLS] + [now]
                cur = conn.execute(
                    f"INSERT OR IGNORE INTO dumping_settings({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' * len(cols))});", row)
                added += cur.rowcount
        return added

    def replace_all_dumping(self, cfg) -> int:
        """Полностью заменяет настройки демпинга из ConfigParser (для загрузки конфига файлом)."""
        rows = _dumping_rows_from_cfg(cfg)
        cols = ("lot_id",) + _DUMPING_COLS + ("updated_at",)
        with self._write_lock, self._connect() as conn:
            now = _now()
            conn.execute("DELETE FROM dumping_settings;")
            for r in rows:
                conn.execute(
                    f"INSERT OR REPLACE INTO dumping_settings({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' * len(cols))});",
                    [r["lot_id"]] + [r[c] for c in _DUMPING_COLS] + [now])
        return len(rows)

    def import_dumping_from_config(self, cfg) -> int:
        """Разовый импорт auto_dumping.cfg в БД под флагом meta 'dumping_migrated'.
        Идемпотентно и потокобезопасно (флаг ставится в той же транзакции: если бот и демпер
        стартуют одновременно, второй увидит флаг и не задублирует). Возвращает число секций."""
        cols = ("lot_id",) + _DUMPING_COLS + ("updated_at",)
        with self._write_lock, self._connect() as conn:
            done = conn.execute("SELECT value FROM meta WHERE key='dumping_migrated';").fetchone()
            if done and str(done[0]) == "1":
                return 0
            rows = _dumping_rows_from_cfg(cfg)
            now = _now()
            for r in rows:
                conn.execute(
                    f"INSERT OR IGNORE INTO dumping_settings({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' * len(cols))});",
                    [r["lot_id"]] + [r[c] for c in _DUMPING_COLS] + [now])
            conn.execute("INSERT INTO meta(key, value) VALUES('dumping_migrated','1') "
                         "ON CONFLICT(key) DO UPDATE SET value='1';")
        return len(rows)

    # ------------------------------------------------- Фаза 3: shop_restock
    def get_shop_restock(self, lot_id) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM shop_restock WHERE lot_id = ?;",
                                (int(lot_id),)).fetchone()

    def list_shop_mapped(self) -> list[sqlite3.Row]:
        """Лоты с привязанной позицией магазина (для синка цены — Часть B, независимо от тумблера рестока)."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM shop_restock WHERE position_id IS NOT NULL ORDER BY lot_id;").fetchall()

    def list_shop_restock_enabled(self) -> list[sqlite3.Row]:
        """Лоты с включённым рестоком И привязанной позицией магазина (для будущего цикла авто-рестока)."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM shop_restock WHERE restock_enabled = 1 AND position_id IS NOT NULL "
                "ORDER BY lot_id;").fetchall()

    def set_shop_restock(self, lot_id, **fields) -> None:
        """Создаёт/обновляет строку рестока лота. Принимает подмножество _SHOP_RESTOCK_COLS
        (position_id / restock_enabled / min_stock / buy_restock / units_per_sale / recipe /
        operator / auto_off)."""
        updates = {k: fields[k] for k in _SHOP_RESTOCK_COLS if k in fields}
        with self._write_lock, self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO shop_restock(lot_id, updated_at) VALUES (?, ?);",
                         (int(lot_id), _now()))
            if updates:
                sets = ", ".join(f"{k} = ?" for k in updates) + ", updated_at = ?"
                params = [_coerce_shop_field(k, v) for k, v in updates.items()] + [_now(), int(lot_id)]
                conn.execute(f"UPDATE shop_restock SET {sets} WHERE lot_id = ?;", params)

    def delete_shop_restock(self, lot_id) -> bool:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM shop_restock WHERE lot_id = ?;", (int(lot_id),))
            return cur.rowcount > 0

    def is_lot_active(self, lot_id) -> bool | None:
        """Активен ли лот по реестру лотов (обновляется фоном); None — лота в реестре нет."""
        with self._connect() as conn:
            row = conn.execute("SELECT active FROM lots WHERE lot_id = ?;", (int(lot_id),)).fetchone()
            return None if row is None else bool(row["active"])

    # ------------------------------------------- операторские заказы (operator_orders)
    def op_create(self, fp_order_id, lot_id, position_id, chat_id, buyer, amount=1) -> bool:
        """Заводит операторский заказ в состоянии await_email. False — уже был (идемпотентно)."""
        now = int(time.time())
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO operator_orders(fp_order_id, lot_id, position_id, chat_id, buyer, "
                "amount, done_units, state, reminders, hint_pending, state_ts, created_ts, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 0, 'await_email', 0, 0, ?, ?, ?);",
                (str(fp_order_id), int(lot_id), int(position_id), str(chat_id), str(buyer or ""),
                 max(1, int(amount or 1)), now, now, _now()))
            return cur.rowcount > 0

    def op_get(self, fp_order_id) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM operator_orders WHERE fp_order_id = ?;",
                                (str(fp_order_id),)).fetchone()

    def op_update(self, fp_order_id, **fields) -> None:
        """Обновляет поля операторского заказа (подмножество _OP_COLS; None пишется как NULL)."""
        updates = {k: fields[k] for k in _OP_COLS if k in fields}
        if not updates:
            return
        sets = ", ".join(f"{k} = ?" for k in updates) + ", updated_at = ?"
        with self._write_lock, self._connect() as conn:
            conn.execute(f"UPDATE operator_orders SET {sets} WHERE fp_order_id = ?;",
                         list(updates.values()) + [_now(), str(fp_order_id)])

    def op_list_active(self) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(OP_ACTIVE_STATES))
        with self._connect() as conn:
            return conn.execute(f"SELECT * FROM operator_orders WHERE state IN ({marks}) "
                                "ORDER BY created_ts, fp_order_id;", OP_ACTIVE_STATES).fetchall()

    def op_active_by_chat(self, chat_id) -> sqlite3.Row | None:
        """Самый старый незавершённый операторский заказ в этом чате (сообщения покупателя — ему)."""
        marks = ",".join("?" * len(OP_ACTIVE_STATES))
        with self._connect() as conn:
            return conn.execute(
                f"SELECT * FROM operator_orders WHERE chat_id = ? AND state IN ({marks}) "
                "ORDER BY created_ts, fp_order_id LIMIT 1;", (str(chat_id),) + OP_ACTIVE_STATES).fetchone()

    # ---------------------------------------- Фаза 3: shop_keys (буфер ключей)
    def add_shop_keys(self, lot_id, position_id, purchase_id, codes: Iterable[str],
                      unit_cost=None, recipe=None) -> int:
        """Кладёт купленные коды в буфер. unit_cost — закупочная цена ЗА ключ (для авто-цены:
        снижать продажу можно, только когда дорогие ключи распроданы).

        recipe — состав одной продажи лота [(position_id, кол-во), ...] (см. parse_recipe).
        Обычный лот (recipe пуст или в нём один ключ): каждый код — готовая строка (delivered=0).
        Комбо-лот: коды копятся отложенными (delivered=KEY_HELD) по позициям, и как только
        набирается полный состав, собирается строка «K + K + K» в порядке состава — она и есть
        строка secrets, её unit_cost = сумма закупок ключей (None, если хоть одна неизвестна).
        Неполной строкой ключи в лот не попадают никогда. Всё — в одной транзакции.
        Возвращает число строк, ставших готовыми к выдаче."""
        codes = [str(c).strip() for c in codes if c is not None and str(c).strip()]
        recipe = [(int(p), int(q)) for p, q in (recipe or [])]
        combo = sum(q for _, q in recipe) > 1
        if not codes and not combo:
            return 0
        now = _now()
        lot = int(lot_id)
        pid = int(position_id) if position_id is not None else None
        buy = int(purchase_id) if purchase_id is not None else None
        try:
            cost = float(unit_cost) if unit_cost is not None else None
        except (TypeError, ValueError):
            cost = None
        ins = ("INSERT INTO shop_keys(lot_id, position_id, purchase_id, code, created_at, delivered, "
               "unit_cost) VALUES (?, ?, ?, ?, ?, ?, ?);")
        with self._write_lock, self._connect() as conn:
            if not combo:
                conn.executemany(ins, [(lot, pid, buy, c, now, 0, cost) for c in codes])
                return len(codes)
            # Пулы ключей по позициям состава: сначала уже отложенные (старые — первыми), затем новые.
            # Элемент: (id отложенной строки | None для нового кода, код, закупка).
            pools: dict[int, list] = {p: [] for p, _ in recipe}
            for h in conn.execute("SELECT id, position_id, code, unit_cost FROM shop_keys "
                                  "WHERE delivered = ? AND lot_id = ? ORDER BY id;", (KEY_HELD, lot)):
                if h["position_id"] in pools:
                    pools[h["position_id"]].append((h["id"], h["code"], h["unit_cost"]))
            stray = []   # коды позиции, которой в составе уже нет (состав сменили, пока ждали заказ)
            if pid in pools:
                pools[pid].extend((None, c, cost) for c in codes)
            else:
                stray = codes
            ready = min(len(pools[p]) // q for p, q in recipe)
            consumed = []
            for i in range(ready):
                group = [it for p, q in recipe for it in pools[p][i * q:(i + 1) * q]]
                costs = [g[2] for g in group]
                line_cost = sum(float(x) for x in costs) if all(x is not None for x in costs) else None
                conn.execute(ins, (lot, pid, buy, BUNDLE_SEP.join(g[1] for g in group), now, 0, line_cost))
                consumed += [(g[0],) for g in group if g[0] is not None]
            # Отложенные ключи, вошедшие в строку, закрываем: дальше живёт только собранная строка.
            if consumed:
                conn.executemany("UPDATE shop_keys SET delivered = 1 WHERE id = ?;", consumed)
            # Новые коды, не вошедшие в строку, откладываем до прихода остальных ключей состава.
            rest = [(lot, p, buy, it[1], now, KEY_HELD, it[2])
                    for p, q in recipe for it in pools[p][ready * q:] if it[0] is None]
            rest += [(lot, pid, buy, c, now, KEY_HELD, cost) for c in stray]
            if rest:
                conn.executemany(ins, rest)
        return ready

    def assemble_shop_lines(self, lot_id, recipe) -> int:
        """Собирает строки из уже купленных отложенных ключей (без новой покупки): нужно, когда
        состав поменяли в панели или недостающий ключ докуплен отдельным заказом. Обычный лот —
        отложенные ключи его позиции просто выпускаются строками. -> число готовых строк."""
        recipe = [(int(p), int(q)) for p, q in (recipe or [])]
        if sum(q for _, q in recipe) > 1:
            return self.add_shop_keys(lot_id, None, None, [], recipe=recipe)
        if not recipe:
            return 0
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("UPDATE shop_keys SET delivered = 0 WHERE delivered = ? AND lot_id = ? "
                               "AND position_id = ?;", (KEY_HELD, int(lot_id), recipe[0][0]))
            return cur.rowcount

    def held_by_position(self, lot_id) -> dict[int, int]:
        """Отложенные ключи лота: {position_id: сколько куплено и ждёт остальные ключи состава}."""
        with self._connect() as conn:
            return {r["position_id"]: r["n"] for r in conn.execute(
                "SELECT position_id, COUNT(*) AS n FROM shop_keys WHERE delivered = ? AND lot_id = ? "
                "GROUP BY position_id;", (KEY_HELD, int(lot_id)))}

    def get_stock_costs(self, lot_id, codes: Iterable[str]) -> tuple[float | None, bool]:
        """Закупочные цены ключей, которые сейчас в продаже (по строкам secrets лота).
        -> (максимальная ИЗВЕСТНАЯ закупка или None, известна ли закупка ВСЕХ строк).
        Строки с неизвестной закупкой (ручные / купленные до появления unit_cost) должны
        блокировать авто-СНИЖЕНИЕ цены — среди них может быть дорогой ключ."""
        uniq = list(dict.fromkeys(str(c) for c in codes if str(c).strip()))
        if not uniq:
            return None, True
        known: dict[str, float] = {}
        with self._connect() as conn:
            for i in range(0, len(uniq), 500):
                chunk = uniq[i:i + 500]
                marks = ",".join("?" * len(chunk))
                for row in conn.execute(
                        f"SELECT code, MAX(unit_cost) AS c FROM shop_keys "
                        f"WHERE lot_id = ? AND code IN ({marks}) AND unit_cost IS NOT NULL "
                        f"GROUP BY code;", [int(lot_id)] + chunk):
                    known[row["code"]] = float(row["c"])
        max_cost = max(known.values()) if known else None
        return max_cost, all(c in known for c in uniq)

    def get_undelivered_keys(self, lot_id=None) -> list[sqlite3.Row]:
        with self._connect() as conn:
            if lot_id is None:
                return conn.execute(
                    "SELECT * FROM shop_keys WHERE delivered = 0 ORDER BY id;").fetchall()
            return conn.execute(
                "SELECT * FROM shop_keys WHERE delivered = 0 AND lot_id = ? ORDER BY id;",
                (int(lot_id),)).fetchall()

    def count_undelivered_keys(self, lot_id) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM shop_keys WHERE delivered = 0 AND lot_id = ?;",
                                (int(lot_id),)).fetchone()[0]

    def mark_shop_keys_delivered(self, ids: Iterable[int]) -> None:
        ids = [(int(i),) for i in ids]
        if not ids:
            return
        with self._write_lock, self._connect() as conn:
            conn.executemany("UPDATE shop_keys SET delivered = 1 WHERE id = ?;", ids)

    def count_purchase_keys(self, purchase_id) -> int:
        """Сколько кодов этой покупки уже в буфере — защита сверки от повторного добора."""
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM shop_keys WHERE purchase_id = ?;",
                                (int(purchase_id),)).fetchone()[0]

    def count_keys_since(self, lot_id, position_id, created_at: str) -> int:
        """Коды этого лота/позиции, буферизованные НЕ РАНЬШЕ created_at. Сверка так распознаёт
        интент, чья покупка уже доехала до буфера (краш между add_shop_keys и закрытием интента):
        одновременно открыт максимум один интент на лот, значит такие коды — его."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM shop_keys WHERE lot_id = ? AND position_id = ? "
                "AND created_at >= ?;",
                (int(lot_id), int(position_id), str(created_at))).fetchone()[0]

    # ------------------------------- Фаза 3: журнал намерений покупки (интенты)
    def add_purchase_intent(self, lot_id, position_id, quantity) -> int:
        """Фиксирует намерение купить ДО POST /purchase. Возвращает id интента."""
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO shop_purchase_intents(lot_id, position_id, quantity, status, created_at) "
                "VALUES (?, ?, ?, 'pending', ?);",
                (int(lot_id), int(position_id), int(quantity), _now()))
            return int(cur.lastrowid)

    def set_purchase_intent(self, intent_id, status: str, purchase_id=None, order_id=None) -> None:
        """Обновляет исход интента (done/failed/orphan/awaiting) и, если известны, ID покупки
        магазина и ID заказа «под заказ». None — поле не трогаем."""
        sets, params = ["status = ?", "resolved_at = ?"], [status, _now()]
        if purchase_id is not None:
            sets.append("purchase_id = ?")
            params.append(int(purchase_id))
        if order_id is not None:
            sets.append("order_id = ?")
            params.append(str(order_id))
        params.append(int(intent_id))
        with self._write_lock, self._connect() as conn:
            conn.execute(f"UPDATE shop_purchase_intents SET {', '.join(sets)} WHERE id = ?;", params)

    def schedule_intent_poll(self, intent_id, polls: int, next_poll_ts: int) -> None:
        """awaiting-интент: сколько опросов сделано и когда следующий (экспоненциальная пауза)."""
        with self._write_lock, self._connect() as conn:
            conn.execute("UPDATE shop_purchase_intents SET polls = ?, next_poll_ts = ? WHERE id = ?;",
                         (int(polls), int(next_poll_ts), int(intent_id)))

    def get_awaiting_intents(self) -> list[sqlite3.Row]:
        """Интенты «под заказ» (коды ещё у поставщика) — для ожидателя заказов, старые первыми."""
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM shop_purchase_intents WHERE status = 'awaiting' ORDER BY id;").fetchall()

    def get_open_purchase_intents(self, lot_id=None) -> list[sqlite3.Row]:
        """Незавершённые интенты (pending — исход неизвестен; orphan — куплено, коды не добраны;
        awaiting — куплено «под заказ», коды ещё у поставщика)."""
        with self._connect() as conn:
            if lot_id is None:
                return conn.execute(
                    "SELECT * FROM shop_purchase_intents WHERE status IN ('pending','orphan','awaiting') "
                    "ORDER BY id;").fetchall()
            return conn.execute(
                "SELECT * FROM shop_purchase_intents WHERE status IN ('pending','orphan','awaiting') "
                "AND lot_id = ? ORDER BY id;", (int(lot_id),)).fetchall()

    def count_open_purchase_intents(self, lot_id) -> int:
        with self._connect() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM shop_purchase_intents WHERE status IN ('pending','orphan','awaiting') "
                "AND lot_id = ?;", (int(lot_id),)).fetchone()[0]

    def known_purchase_ids(self) -> set[int]:
        """ID покупок магазина, которые нам уже известны (буфер + интенты) — сверка ищет
        потерянную покупку среди НЕИЗВЕСТНЫХ, чтобы не присвоить чужую/старую."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT purchase_id FROM shop_keys WHERE purchase_id IS NOT NULL "
                "UNION SELECT purchase_id FROM shop_purchase_intents WHERE purchase_id IS NOT NULL;"
            ).fetchall()
            return {int(r[0]) for r in rows}

    # --------------------------------------- Фаза 3: межпроцессный замок лота
    def acquire_lot_lock(self, lot_id, owner: str, ttl: int = 300) -> bool:
        """Пытается взять замок на лот (демпер vs ресток vs авто-восстановление). True — замок наш.
        ttl — на сколько секунд НАШ замок останется валиден (пишется как expires_ts): протухание
        судит ttl ДЕРЖАТЕЛЯ, чужой ttl роли не играет. Свой же (после падения без release) замок
        перехватывается — каждый owner-строка должна работать в ОДНОМ потоке (для многопоточных
        вызовов owner делают уникальным на поток, см. handlers.update_lot_state)."""
        now = int(time.time())
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM lot_locks WHERE lot_id = ? AND (expires_ts < ? OR owner = ?);",
                (int(lot_id), now, owner))
            try:
                conn.execute("INSERT INTO lot_locks(lot_id, owner, expires_ts) VALUES (?, ?, ?);",
                             (int(lot_id), owner, now + max(1, int(ttl))))
                return True
            except sqlite3.IntegrityError:
                return False

    # ------------------------------------------------- снимки лотов (lot_snapshots)
    _SNAP_RESET_KEY = "lot_snapshots_reset_ts"

    def lot_snapshot_put(self, lot_id, payload: str, read_started: float) -> bool:
        """Кладёт снимок лота. read_started — когда НАЧАЛОСЬ чтение с FunPay: если после этого
        снимок сбрасывали (лот сохранили / продали), прочитанное могло устареть — не сохраняем."""
        now = time.time()
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT dropped_ts FROM lot_snapshots WHERE lot_id = ?;",
                               (int(lot_id),)).fetchone()
            reset = conn.execute("SELECT value FROM meta WHERE key = ?;",
                                 (self._SNAP_RESET_KEY,)).fetchone()
            last_drop = max(float(row["dropped_ts"] or 0) if row else 0.0,
                            float(reset[0]) if reset and reset[0] else 0.0)
            if last_drop >= read_started:
                return False
            conn.execute(
                "INSERT INTO lot_snapshots(lot_id, ts, payload, dropped_ts) VALUES (?, ?, ?, NULL) "
                "ON CONFLICT(lot_id) DO UPDATE SET ts = excluded.ts, payload = excluded.payload;",
                (int(lot_id), now, payload))
            return True

    def lot_snapshot_get(self, lot_id, max_age: float) -> str | None:
        """Снимок лота не старше max_age секунд, либо None."""
        with self._connect() as conn:
            row = conn.execute("SELECT ts, payload FROM lot_snapshots WHERE lot_id = ?;",
                               (int(lot_id),)).fetchone()
        if row is None or row["payload"] is None:
            return None
        age = time.time() - float(row["ts"] or 0)
        return row["payload"] if 0 <= age <= max_age else None

    def lot_snapshot_drop(self, lot_id=None) -> None:
        """Сбрасывает снимок лота (None — все снимки): лот сохранён, продан или бот перезапущен."""
        now = time.time()
        with self._write_lock, self._connect() as conn:
            if lot_id is None:
                conn.execute("DELETE FROM lot_snapshots;")
                conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value;",
                             (self._SNAP_RESET_KEY, repr(now)))
            else:
                conn.execute(
                    "INSERT INTO lot_snapshots(lot_id, ts, payload, dropped_ts) VALUES (?, NULL, NULL, ?) "
                    "ON CONFLICT(lot_id) DO UPDATE SET payload = NULL, dropped_ts = excluded.dropped_ts;",
                    (int(lot_id), now))

    def release_lot_lock(self, lot_id, owner: str) -> None:
        with self._write_lock, self._connect() as conn:
            conn.execute("DELETE FROM lot_locks WHERE lot_id = ? AND owner = ?;",
                         (int(lot_id), owner))


class _DumpingSection:
    """Прокси одной строки dumping_settings для доступа вида `key in section` и section[key]
    (нужно для keyboards.dumping_lot_panel). Если строки нет (row=None) — ведёт себя как пустая."""
    def __init__(self, row: sqlite3.Row | None):
        self._row = row

    def __contains__(self, key) -> bool:
        return self._row is not None and key in self._row.keys()

    def __getitem__(self, key):
        if self._row is None or key not in self._row.keys():
            raise KeyError(key)
        val = self._row[key]
        if key in _DUMPING_BOOL_COLS:
            return "1" if val else "0"
        return "" if val is None else str(val)

    def get(self, key, fallback=None):
        return self[key] if key in self else fallback

    def getboolean(self, key, fallback=None):
        if key not in self:
            return fallback
        val = self._row[key]
        return bool(val) if isinstance(val, int) else str(val).strip().lower() in _BOOL_TRUE


class DumpingSettings:
    """
    Обёртка над таблицей dumping_settings, повторяющая нужное подмножество интерфейса
    configparser.ConfigParser (sections/get/getboolean/getint/getfloat/set/add_section/
    remove_section/__getitem__/__contains__/write). Позволяет заменить vertex.ADUMP_CFG на БД,
    почти не трогая код панели/демпера/клавиатур.

    Чтения ВСЕГДА живые из БД — поэтому исчезает и гонка записи конфига между процессами
    (бот и демпер), и устаревание in-memory копии (перезапуск для подхвата чужих правок не нужен).
    """
    def __init__(self, db: "Database"):
        self._db = db

    # --- чтение ---
    def sections(self) -> list[str]:
        return self._db.list_dumping_lot_ids()

    def has_section(self, lot_id) -> bool:
        return self._db.get_dumping_lot(lot_id) is not None

    def _row_or_fallback(self, lot_id, fallback):
        row = self._db.get_dumping_lot(lot_id)
        if row is None and fallback is _UNSET:
            raise configparser.NoSectionError(str(lot_id))
        return row

    def get(self, lot_id, key, fallback=_UNSET):
        row = self._row_or_fallback(lot_id, fallback)
        if row is None:
            return fallback
        if key not in row.keys():
            if fallback is not _UNSET:
                return fallback
            raise configparser.NoOptionError(key, str(lot_id))
        val = row[key]
        if key in _DUMPING_BOOL_COLS:
            return "1" if val else "0"
        return "" if val is None else str(val)

    def getboolean(self, lot_id, key, fallback=_UNSET):
        row = self._row_or_fallback(lot_id, fallback)
        if row is None:
            return fallback
        if key not in row.keys():
            if fallback is not _UNSET:
                return fallback
            raise configparser.NoOptionError(key, str(lot_id))
        val = row[key]
        if isinstance(val, int):
            return bool(val)
        s = str(val).strip().lower()
        if s in _BOOL_TRUE:
            return True
        if s in _BOOL_FALSE and s != "":
            return False
        raise ValueError(f"Not a boolean: {val!r}")

    def getint(self, lot_id, key, fallback=_UNSET):
        row = self._row_or_fallback(lot_id, fallback)
        if row is None:
            return fallback
        if key not in row.keys():
            if fallback is not _UNSET:
                return fallback
            raise configparser.NoOptionError(key, str(lot_id))
        return int(row[key])

    def getfloat(self, lot_id, key, fallback=_UNSET):
        row = self._row_or_fallback(lot_id, fallback)
        if row is None:
            return fallback
        if key not in row.keys():
            if fallback is not _UNSET:
                return fallback
            raise configparser.NoOptionError(key, str(lot_id))
        return float(row[key])   # float('') кинет ValueError — как configparser (fallback к пустому не применяется)

    def __getitem__(self, lot_id):
        return _DumpingSection(self._db.get_dumping_lot(lot_id))

    def __contains__(self, lot_id) -> bool:
        return self.has_section(lot_id)

    # --- запись ---
    def set(self, lot_id, key, value):
        if not self._db.set_dumping_field(lot_id, key, value):
            if self._db.get_dumping_lot(lot_id) is None:
                raise configparser.NoSectionError(str(lot_id))
            # ключ не из белого списка (напр. мёртвые fakePrice/realPrice) — молча игнорируем

    def add_section(self, lot_id):
        self._db.add_dumping_lot(lot_id)

    def remove_section(self, lot_id) -> bool:
        return self._db.delete_dumping_lot(lot_id)

    def replace_all(self, cfg) -> int:
        """Заменить все настройки демпинга из ConfigParser (для загрузки конфига файлом)."""
        return self._db.replace_all_dumping(cfg)

    def write(self, fp=None):
        """No-op: запись идёт в БД по каждой операции. save_config(ADUMP_CFG) теперь не нужен."""
        return None
