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

import logging
import os
import sqlite3
from datetime import datetime
from threading import Lock
from typing import Any, Iterable

logger = logging.getLogger("FPV.db")

DEFAULT_DB_PATH = "storage/vertex.db"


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
                    updated_at        TEXT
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
                """
            )

    # ---------------------------------------------------------------- lots
    def replace_lots(self, lots: Iterable[tuple[int, int | None, int | None, str]]) -> int:
        """
        Полностью пересобирает реестр лотов из свежего списка.
        lots: итерабельный из (lot_id, subcategory_id, subcategory_type, title).
        Возвращает кол-во записанных лотов.
        """
        now = datetime.now().isoformat(timespec="seconds")
        rows = [(int(lid), sub_id, sub_type, title, now) for lid, sub_id, sub_type, title in lots]
        if not rows:
            return 0
        with self._write_lock, self._connect() as conn:
            conn.execute("DELETE FROM lots;")
            conn.executemany(
                "INSERT OR REPLACE INTO lots(lot_id, subcategory_id, subcategory_type, title, updated_at)"
                " VALUES (?, ?, ?, ?, ?);",
                rows,
            )
        return len(rows)

    def get_lots(self) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT lot_id, subcategory_id, subcategory_type, title FROM lots;"
            ).fetchall()

    def lots_count(self) -> int:
        with self._connect() as conn:
            return conn.execute("SELECT COUNT(*) FROM lots;").fetchone()[0]

    # -------------------------------------------------------------- orders
    def order_exists(self, order_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute(
                "SELECT 1 FROM orders WHERE order_id = ? LIMIT 1;", (str(order_id),)
            ).fetchone() is not None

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
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE orders SET lot_id = ?, lot_title = ? WHERE order_id = ?;",
                (lot_id, lot_title, str(order_id)),
            )

    def get_unsynced_orders(self, limit: int = 100) -> list[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM orders WHERE synced = 0 ORDER BY created_at LIMIT ?;",
                (limit,),
            ).fetchall()

    def mark_synced(self, order_id: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._write_lock, self._connect() as conn:
            conn.execute(
                "UPDATE orders SET synced = 1, sheet_synced_at = ? WHERE order_id = ?;",
                (now, str(order_id)),
            )

    def get_order(self, order_id: str) -> sqlite3.Row | None:
        with self._connect() as conn:
            return conn.execute(
                "SELECT * FROM orders WHERE order_id = ?;", (str(order_id),)
            ).fetchone()
