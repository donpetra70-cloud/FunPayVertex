from __future__ import annotations
from contextlib import suppress
from functools import wraps
import json
import io
import math
import time
from typing import TYPE_CHECKING, Any, NoReturn

from cachetools import TTLCache

from bybit_api import BybitAPI
from tg_bot.utils import NotificationTypes, add_navigation_buttons
if TYPE_CHECKING:
    from vertex import Vertex

from collections import Counter
from itertools import chain
import sqlite3
import logging

def _mask_uc_code(code: str) -> str:
    if not code or len(code) < 8: 
        return "***"
    return f"{code[:4]}…{code[-4:]}"

def _fmt_json(obj: dict | list | str) -> str:
    try:
        if isinstance(obj, (dict, list)):
            s = json.dumps(obj, ensure_ascii=False)
        else:
            s = str(obj)
        return (s[:1500] + "…") if len(s) > 1500 else s
    except Exception:
        return "[unserializable]"
import os
import re
from FunPayAPI.common.enums import MessageTypes, OrderStatuses, SubCategoryTypes
from locales.localizer import Localizer

from threading import Thread
from telebot.types import CallbackQuery, Message, InlineKeyboardMarkup as K, InlineKeyboardButton as B
from tg_bot import CBT, static_keyboards, file_uploader
import requests
from requests.exceptions import RequestException, Timeout
from Utils.vertex_tools import format_order_text

from FunPayAPI.updater.events import LastChatMessageChangedEvent, NewMessageEvent, NewOrderEvent, OrderStatusChangedEvent


logger = logging.getLogger("TGBot")


localizer = Localizer()
_ = localizer.translate


UC_PACKS = [60, 325, 660, 1800, 3850, 8100]
MAX_ATTEMPTS = 5
TARGET_SUBACTEGORY_ID = 1013
DB_PATH = "storage/aca.db"
PUBG_ID_PATTERN = re.compile(r"^5\d{8,10}$")
PUBG_LOTS_PATERN = re.compile(r"^(\d+) UC, Пополнение по ID$")


PAID_ORDERS: TTLCache[str, bool] = TTLCache(maxsize=1000, ttl=60 * 10)
activated_codes: TTLCache[str, bool] = TTLCache(maxsize=10000, ttl=60 * 60 * 24)

#
# НОВАЯ СТРУКТУРА БД И ФУНКЦИИ
#

def initialize_db():
    os.makedirs("storage/cache", exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS state (
                buyer_username TEXT PRIMARY KEY,
                order_id TEXT,
                uc_amount INTEGER,
                attempt INTEGER,
                amount INTEGER
            )
        ''')
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS keys (
                key TEXT PRIMARY KEY,
                keys_uc_value INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'available',
                order_id TEXT,
                take TEXT,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # Ensure 'take' column exists (migration-safe)
        try:
            cursor.execute("PRAGMA table_info(keys)")
            cols = [row[1] for row in cursor.fetchall()]
            if 'take' not in cols:
                cursor.execute("ALTER TABLE keys ADD COLUMN take TEXT")
        except Exception:
            pass

        cursor.execute("""
            CREATE TRIGGER IF NOT EXISTS update_keys_timestamp
            AFTER UPDATE ON keys FOR EACH ROW
            WHEN OLD.status <> NEW.status OR OLD.order_id <> NEW.order_id OR OLD.take <> NEW.take
            BEGIN
                UPDATE keys SET updated_at = CURRENT_TIMESTAMP WHERE key = OLD.key;
            END;
        """)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS key_prices (
                keys_uc_value INTEGER,
                price INTEGER,
                PRIMARY KEY (keys_uc_value)
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS key_error_grant (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                uc_value INTEGER,
                buyer_username TEXT,
                order_id TEXT
            )
        ''')
        conn.commit()

initialize_db()


def mask_string(s: str) -> str:
    return "".join(f"{c}⁤" for c in s).rstrip("⁤")


def run_in_thread(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        thread = Thread(target=func, args=args, kwargs=kwargs, daemon=True)
        thread.start()
        return thread
    return wrapper

def get_keys_price(keys_uc_value: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT price FROM key_prices WHERE keys_uc_value = ?", (keys_uc_value,))
        row = cursor.fetchone()
    return row[0] if row else None


def set_keys_price(keys_uc_value: int, price: float) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('INSERT OR REPLACE INTO key_prices (keys_uc_value, price) VALUES (?, ?)', (keys_uc_value, price))
        conn.commit()
    logger.info("Установлена цена %s для ключей %s", price, keys_uc_value)


def load_keys(keys_uc_value: int, limit: int | None = None) -> list[str]:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        sql = "SELECT key FROM keys WHERE keys_uc_value = ? AND status = 'available'"
        params = (keys_uc_value,)
        if limit is not None:
            sql += " LIMIT ?"
            params = (keys_uc_value, limit)
        cursor.execute(sql, params)
        return [row[0] for row in cursor.fetchall()]


def get_and_lock_keys(keys_uc_value: int, limit: int, order_id: str) -> list[str]:
    """Атомарно выбирает N доступных ключей конкретного номинала и помечает их как processing под заказ."""
    if limit <= 0:
        return []
    with sqlite3.connect(DB_PATH, isolation_level="EXCLUSIVE") as conn:
        cur = conn.cursor()
        try:
            cur.execute("BEGIN EXCLUSIVE")
            cur.execute(
                "SELECT key FROM keys WHERE keys_uc_value = ? AND status = 'available' LIMIT ?",
                (keys_uc_value, limit)
            )
            rows = [r[0] for r in cur.fetchall()]
            if len(rows) < limit:
                conn.rollback()
                return []
            placeholders = ",".join(["?"] * len(rows))
            params = ["processing", order_id, *rows]
            cur.execute(
                f"UPDATE keys SET status = ?, order_id = ? WHERE key IN ({placeholders}) AND status = 'available'",
                params
            )
            if cur.rowcount != len(rows):
                conn.rollback()
                return []
            conn.commit()
            return rows
        except sqlite3.Error as e:
            conn.rollback()
            logger.error("Ошибка БД при захвате ключей: %s", e)
            return []


def get_and_lock_held_keys(order_id: str, uc_counts: dict) -> dict[int, list[str]] | None:
    """Переводит on_hold ключи заказа в used с пометкой take='manual', не меняя order_id."""
    with sqlite3.connect(DB_PATH, isolation_level='EXCLUSIVE') as conn:
        cursor = conn.cursor()
        try:
            cursor.execute('BEGIN EXCLUSIVE')
            found_keys: dict[int, list[str]] = {}
            for pack, amount in uc_counts.items():
                cursor.execute(
                    "SELECT key FROM keys WHERE order_id = ? AND keys_uc_value = ? AND status = 'on_hold' LIMIT ?",
                    (order_id, pack, amount)
                )
                rows = [r[0] for r in cursor.fetchall()]
                if len(rows) < amount:
                    conn.rollback()
                    return None
                found_keys[pack] = rows
            all_keys = [k for keys in found_keys.values() for k in keys]
            placeholders = ",".join(["?"] * len(all_keys))
            cursor.execute(
                f"UPDATE keys SET status = 'used', take = 'manual' WHERE key IN ({placeholders}) AND status = 'on_hold' AND order_id = ?",
                [*all_keys, order_id]
            )
            if cursor.rowcount != len(all_keys):
                conn.rollback()
                return None
            conn.commit()
            return found_keys
        except sqlite3.Error as e:
            conn.rollback()
            logger.error("Ошибка БД при переводе on_hold → used: %s", e)
            return None


def append_keys(keys_uc_value: int, keys: list[str]) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.executemany("INSERT OR IGNORE INTO keys (keys_uc_value, key, status) VALUES (?, ?, 'available')", [(keys_uc_value, key) for key in keys])
        conn.commit()



def release_keys(keys: list[str]) -> None:
    """Освободить ключи в пул (status=available, order_id=NULL)."""
    if not keys:
        return
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.cursor()
        placeholders = ",".join(["?"] * len(keys))
        cur.execute(f"UPDATE keys SET status = 'available', order_id = NULL WHERE key IN ({placeholders})", keys)
        conn.commit()
def update_key_status(keys: list[str], status: str, order_id: str | None = None) -> None:
    if not keys:
        return
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        if order_id:
            cursor.executemany("UPDATE keys SET status = ?, order_id = ? WHERE key = ?", [(status, order_id, k) for k in keys])
        else:
            cursor.executemany("UPDATE keys SET status = ? WHERE key = ?", [(status, k) for k in keys])
        conn.commit()

def release_processing_keys_by_order(order_id: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE keys SET status = 'available', order_id = NULL WHERE order_id = ? AND status IN ('processing', 'on_hold')", (order_id,))
        conn.commit()
        logger.info("Освобождены зарезервированные/замороженные ключи для отмененного заказа %s.", order_id)


def remove_keys(keys_uc_value: int, keys: list[str]) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.executemany("DELETE FROM keys WHERE keys_uc_value = ? AND key = ?", [(keys_uc_value, key) for key in keys])
        conn.commit()


def set_state(buyer_username: str, order_id: str, uc_amount: int, amount: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('INSERT OR REPLACE INTO state (buyer_username, order_id, uc_amount, attempt, amount) VALUES (?, ?, ?, 0, ?)', (buyer_username, order_id, uc_amount, amount))
        conn.commit()

def get_state(buyer_username: str) -> dict[str, Any] | None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM state WHERE buyer_username = ?', (buyer_username,))
        row = cursor.fetchone()
    if row:
        return {"buyer_username": row[0], "order_id": row[1], "uc_amount": row[2], "attempt": row[3], "amount": row[4]}
    return None

def update_state(buyer_username: str, state: dict[str, Any]) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('UPDATE state SET order_id = ?, uc_amount = ?, attempt = ?, amount = ? WHERE buyer_username = ?', (state.get("order_id"), state.get("uc_amount"), state.get("attempt", 0), state.get("amount"), buyer_username))
        conn.commit()

def delete_state(buyer_username: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM state WHERE buyer_username = ?', (buyer_username,))
        conn.commit()

def add_keys_error_grant(uc_value: int, buyer_username: str, order_id: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('INSERT INTO key_error_grant (uc_value, buyer_username, order_id) VALUES (?, ?, ?)', (uc_value, buyer_username, order_id))
        conn.commit()

def get_keys_error_grants(buyer_username: str) -> list[dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM key_error_grant WHERE buyer_username = ?', (buyer_username,))
        rows = cursor.fetchall()
    return [{"id": r[0], "uc_value": r[1], "buyer_username": r[2], "order_id": r[3]} for r in rows]

def remove_keys_error_grant(buyer_username: str) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM key_error_grant WHERE buyer_username = ?', (buyer_username,))
        conn.commit()


def activate_code(base_url: str, token: str, uc_code: str, player_id: str) -> dict[str, Any]:
    headers = {"X-Api-Key": token, "Content-Type": "application/json"}
    url = f"{base_url}/api/v1/pubg/activate"
    attempts = 3
    last_exc = None
    
    while attempts > 0:
        try:
            response = requests.post(url, headers=headers, json={"player_id": int(player_id), "uc_code": uc_code}, timeout=60)
            response.raise_for_status()
            response_json = response.json()
            if "data" in response_json and response_json.get("success"):
                 response_json['data']['status'] = 'success'
                 return response_json['data']
            return response_json
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            logger.warning("Ошибка сети/JSON при активации %s. Осталось попыток: %s. Ошибка: %s", uc_code, attempts - 1, exc)
        
        attempts -= 1
        if attempts > 0:
            time.sleep(2)
            
    logger.error("Все попытки активации ключа %s исчерпаны. Последняя ошибка: %s", uc_code, last_exc)
    return {"success": False, "status": "failed", "message": "Network or API error after multiple retries."}

def calculate_uc_packs(uc_amount: int) -> list[int]:
    if uc_amount == 300: return [325]
    if uc_amount == 360: return [325, 60]
    if uc_amount == 600: return [660]
    uc_combinations = []
    for pack in sorted(UC_PACKS, reverse=True):
        while uc_amount >= pack:
            uc_combinations.append(pack)
            uc_amount -= pack
    if uc_amount > 0:
        logger.error("Не удалось рассчитать комбинацию для %s UC", uc_amount)
        raise ValueError(f"Can't calculate UC packs for {uc_amount} UC")
    return uc_combinations

def round_up(value: float, decimal_places: int) -> float:
    factor = 10 ** decimal_places
    return math.ceil(value * factor) / factor

#
# НОВЫЙ БЭКЕНД ОБРАБОТКИ ЗАКАЗОВ
#

@run_in_thread
def order_handler(vtx: Vertex, e: NewOrderEvent):
    if not vtx.MAIN_CFG.getboolean("CodesActivator", "enabled"): return
    order = vtx.account.get_order(e.order.id)
    if int(order.subcategory.id) != TARGET_SUBACTEGORY_ID or not (match := re.match(r"(\d+) UC, Пополнение по ID", e.order.description)): return
    
    try:
        uc_amount = int(match.group(1))
        calculate_uc_packs(uc_amount)
    except ValueError:
        logger.error("Невозможно собрать заказ #%s на %s UC. Пропускаем.", order.id, match.group(1))
        return

    set_state(order.buyer_username, order.id, uc_amount, e.order.amount)
    chat = vtx.account.get_chat_by_name(order.buyer_username)
    init_message = format_order_text(vtx.MAIN_CFG.get("CodesActivator", "initMessage"), order)
    vtx.send_message(chat.id, init_message, order.buyer_username)

@run_in_thread
def message_handler(vtx: Vertex, e: NewMessageEvent | LastChatMessageChangedEvent):
    if not vtx.old_mode_enabled:
        if isinstance(e, LastChatMessageChangedEvent): return
        obj = e.message
        chat_id, chat_name, mtype, its_me = obj.chat_id, obj.chat_name, obj.type, obj.author_id == vtx.account.id
    else:
        obj = e.chat
        chat_id, chat_name, mtype, its_me = obj.id, obj.name, obj.last_message_type, not obj.unread
    
    if not vtx.MAIN_CFG.getboolean("CodesActivator", "enabled") or mtype is not MessageTypes.NON_SYSTEM or its_me or not obj.text:
        return
    
    raw_text = (obj.text or "").strip()
    digits_text = "".join(re.findall(r'\d+', raw_text))
    error_granted = get_keys_error_grants(chat_name)
    if error_granted:
        if raw_text.lower() in ["да", "yes"]:
            order_id_for_grant = error_granted[0]['order_id']
            uc_counts = Counter(grant['uc_value'] for grant in error_granted)
            
            # ИСПРАВЛЕНИЕ: Пытаемся забрать именно 'on_hold' ключи для этого заказа
            held_keys = get_and_lock_held_keys(order_id_for_grant, uc_counts)
            
            if not held_keys:
                vtx.send_message(chat_id, "К сожалению, произошла ошибка при выдаче зарезервированных ключей. Обратитесь к оператору.", chat_name)
                logger.error("Не удалось найти on_hold ключи для гранта по заказу %s", order_id_for_grant)
                return

            keys_text = "✅ Вы можете активировать следующие коды самостоятельно:\n\n"
            final_keys = list(chain(*held_keys.values()))
            for pack, pack_keys in held_keys.items():
                for key in pack_keys:
                    keys_text += f"{pack}UC - {key}\n"
            keys_text += "\nИнструкция по активации:\nhttps://teletype.in/@fikoloc/pubgUCcodes"
            
            update_key_status(final_keys, 'used', order_id_for_grant)
            remove_keys_error_grant(chat_name)
            vtx.send_message(chat_id, keys_text, chat_name)
            
            final_keys_str = "\n".join(final_keys)
            Thread(
                target=vtx.telegram.send_notification,
                args=(f"<b>✅ Пользователю <code>{chat_name}</code> выданы зарезервированные ключи по заказу <code>#{order_id_for_grant}</code>!</b>\n\n{final_keys_str}", None, NotificationTypes.pubg)
            ).start()
            
        return

    state = get_state(chat_name)
    if not state: return
    
    order = vtx.account.get_order(state["order_id"])
    if order.status is not OrderStatuses.PAID:
        delete_state(chat_name)
        return
    
    if not PUBG_ID_PATTERN.match(digits_text):
        if state["attempt"] < MAX_ATTEMPTS:
            state["attempt"] += 1
            update_state(chat_name, state)
            vtx.send_message(chat_id, format_order_text(vtx.MAIN_CFG.get("CodesActivator", "invalidMessage"), order), chat_name)
        else:
            release_processing_keys_by_order(order.id)
            delete_state(chat_name)
            vtx.send_message(chat_id, format_order_text(vtx.MAIN_CFG.get("CodesActivator", "attemptsMessage"), order), chat_name)
        return
    
    player_id = int(digits_text)
    if PAID_ORDERS.get(state['order_id']): return
    PAID_ORDERS[state['order_id']] = True

    base_url = vtx.MAIN_CFG.get("CodesActivator", "baseURL")
    token = vtx.MAIN_CFG.get("CodesActivator", "token")
    uc_packs_structure = Counter(calculate_uc_packs(state["uc_amount"]))
    locked_keys_pool, all_locked_keys_flat = {}, []

    for _ in range(order.amount):
        for pack, amount in uc_packs_structure.most_common():
            keys = get_and_lock_keys(pack, amount, order.id)
            if len(keys) < amount:
                if all_locked_keys_flat: release_keys(all_locked_keys_flat)
                delete_state(chat_name)
                vtx.send_message(chat_id, format_order_text(vtx.MAIN_CFG.get("CodesActivator", "errorMessage"), order), chat_name)
                Thread(
                    target=vtx.telegram.send_notification,
                    args=(f"<b>❗ Ошибка при обработке заказа <code>#{order.id}</code>: недостаточно ключей {pack}UC!</b>\nПокупатель: {chat_name}", None, NotificationTypes.pubg)
                ).start()
                return
            if pack not in locked_keys_pool: locked_keys_pool[pack] = []
            locked_keys_pool[pack].extend(keys)
            all_locked_keys_flat.extend(keys)

    vtx.send_message(chat_id, format_order_text(vtx.MAIN_CFG.get("CodesActivator", "processingMessage"), order), chat_name)
    
    activated_keys = []

    def freeze_order_and_notify(failed_key: str, reason_status: str, error_message: str):
        update_key_status([failed_key], reason_status, order.id)
        keys_to_hold = [k for k in all_locked_keys_flat if k != failed_key and k not in activated_keys]
        if keys_to_hold:
            update_key_status(keys_to_hold, 'on_hold', order.id)
        vtx.send_message(chat_id, "Ой, кажется, в ваш заказ попал проблемный ключ. Пожалуйста, ожидайте, оператор скоро подключится для решения проблемы.", chat_name)
        held_keys_str = "\n".join(f"• <code>{k}</code>" for k in keys_to_hold) if keys_to_hold else "Нет"
    
    def offer_all_keys_manually(error_message: str):
        logger.warning("Временная ошибка API (%s) для заказа #%s. Предлагаем ручную выдачу.", error_message, order.id)
        # ИСПРАВЛЕНИЕ: Меняем статус на on_hold, а не available
        keys_to_hold = list(set(all_locked_keys_flat) - set(activated_keys))
        update_key_status(keys_to_hold, 'on_hold', order.id)
        
        for pack, keys in locked_keys_pool.items():
            non_activated_count = len([k for k in keys if k not in activated_keys])
            for _ in range(non_activated_count):
                add_keys_error_grant(pack, chat_name, order.id)
        vtx.send_message(chat_id, """К сожалению, на сервере активации возникла временная проблема (возможно, капча или лимит на ваш ID), из-за которой автоматическая активация остановлена.
Проблема не в ключах, они все рабочие.

Вы можете забрать все ключи из вашего заказа и активировать их самостоятельно чуть позже. Напишите «Да» в чат, если хотите их получить ✅""", chat_name)

    current_key_num, total_keys, nickname = 1, len(all_locked_keys_flat), None
    
    for pack, keys_of_pack in locked_keys_pool.items():
        for key in keys_of_pack:
            response = activate_code(base_url, token, key, player_id)
            is_success = response.get("status") == "success"
            message = response.get("message", "Unknown error")

            if is_success and message == "Code activated":
                update_key_status([key], 'used', order.id)
                activated_keys.append(key)
                if not nickname: nickname = mask_string(response.get('player_name', player_id))
                vtx.send_message(chat_id, f"{current_key_num}/{total_keys}. Пак {pack}UC активирован на аккаунт: {nickname}!", chat_name)
                current_key_num += 1
                Thread(
                        target=vtx.telegram.send_notification,
                        args=(f"<b>✅ Ключ <code>{key}</code> активирован на ID <code>{player_id}</code> по заказу <code>#{order.id}</code>!</b>", None, NotificationTypes.pubg)
                ).start()
                continue

            logger.error("Ошибка активации ключа %s для заказа #%s: %s", key, order.id, message)
            
            if message == "Player not found":
                PAID_ORDERS.pop(state['order_id'], None)
                state["attempt"] += 1
                update_state(chat_name, state)
                vtx.send_message(chat_id, format_order_text(vtx.MAIN_CFG.get("CodesActivator", "invalidMessage"), order), chat_name)
                Thread(
                    target=vtx.telegram.send_notification,
                    args=(f"<b>❗ Ошибка при активации ключа <code>{key}</code> на ID <code>{player_id}</code>: Player not found!</b>\nЗаказ: #{order.id}, Покупатель: {chat_name}", None, NotificationTypes.pubg)
                ).start()
                return

            delete_state(chat_name)
            PAID_ORDERS.pop(state['order_id'], None)

            if message in ["Code already activated", "Invalid code"]:
                freeze_order_and_notify(key, 'invalid', f"Ключ оказался недействительным ({message}).")
                if response['message'] == "Code already activated":
                    Thread(
                        target=vtx.telegram.send_notification,
                        args=(f"<b>❗ Ошибка при активации ключа <code>{key}</code> на ID <code>{player_id}</code>: Code already activated!</b>\nЗаказ: #{order.id}, Покупатель: {chat_name}", None, NotificationTypes.pubg)
                    ).start()
                else:
                    Thread(
                        target=vtx.telegram.send_notification,
                        args=(f"<b>❗ Ошибка при активации ключа <code>{key}</code> на ID <code>{player_id}</code>: Invalid code!</b>\nЗаказ: #{order.id}, Покупатель: {chat_name}", None, NotificationTypes.pubg)
                    ).start()
                return
            
            elif message in ["Failed to activate code!", "Reached code activation limit for this user ID!"]:
                offer_all_keys_manually(message)
                Thread(
                    target=vtx.telegram.send_notification,
                    args=(f"<b>❗ Ошибка при активации ключа <code>{key}</code> на ID <code>{player_id}</code>: {message}</b>\nЗаказ: #{order.id}, Покупатель: {chat_name}", None, NotificationTypes.pubg)
                ).start()
                return

            else:
                # Вместо холодного сообщения о проблемном ключе предлагать ручную выдачу при неизвестной ошибке API
                offer_all_keys_manually(message)
                Thread(
                    target=vtx.telegram.send_notification,
                    args=(f"<b>❗ Неизвестная ошибка при активации ключа <code>{key}</code> на ID <code>{player_id}</code>: {message}</b>\nЗаказ: #{order.id}, Покупатель: {chat_name}", None, NotificationTypes.pubg)
                ).start()
                return

    delete_state(chat_name)
    success_message = format_order_text(vtx.MAIN_CFG.get("CodesActivator", "successMessage"), order).format(nickname=nickname)
    vtx.send_message(chat_id, success_message, chat_name)
    logger.info("Все ключи по заказу #%s успешно активированы.", order.id)

@run_in_thread
def order_status_changed_handler(vtx: Vertex, e: OrderStatusChangedEvent):
    if not vtx.MAIN_CFG.getboolean("CodesActivator", "enabled"): return
    order = vtx.account.get_order(e.order.id)
    if order.status is not OrderStatuses.PAID:
        delete_state(order.buyer_username)
        release_processing_keys_by_order(order.id)

#
# БЛОК TELEGRAM-ХЕНДЛЕРОВ И ОБНОВЛЕНИЯ ЛОТОВ (ЛОГИКА ИЗ СТАРОГО ФАЙЛА)
#

def calculate_lot_params(vertex: Vertex, keys: dict[int, list[str]] , uc_amount: int, rub_usd_rate: float, withdraw_comission: int | float) -> tuple[int, float, float]:
    uc_packs = calculate_uc_packs(uc_amount)
    packs_counter = Counter(uc_packs).most_common()
    available_packs = {pack: len(keys.get(pack, [])) for pack in UC_PACKS}
    max_lots = 10_000
    for pack, count in packs_counter:
        max_lots = min(max_lots, available_packs.get(pack, 0) // count)
    
    lot_amount = max_lots
    
    prices = []
    try:
        prices = [get_keys_price(pack) for pack in uc_packs]
        keys_price = sum((price or 0) for price in prices)
    except Exception:
        keys_price = 0
    new_price = 0
    if prices and all(price is not None for price in prices) and keys_price > 0:
        comission: float = vertex.MAIN_CFG.getfloat("CodesActivator", "comission", fallback=0.0)
        new_price = ((keys_price * rub_usd_rate) / (100 - comission) * 100) / (100 - withdraw_comission) * 100
        new_price = round_up(new_price, 2)
        
    return lot_amount, new_price, keys_price


def update_lots(vertex: Vertex) -> None:
    try:
        lots = vertex.account.get_trade_page_lots(SubCategoryTypes.COMMON, TARGET_SUBACTEGORY_ID)
        keys = {nominal: load_keys(nominal) for nominal in UC_PACKS}
        
        account_currency = vertex.account.currency
        withdraw_comission = 3 if account_currency == "RUB" else 6
        rub_usd_rate = 1.0
        if account_currency == "RUB":
            bybit_api: BybitAPI | None = getattr(vertex, "bybit_api", None)
            if bybit_api:
                rub_usd_rate = bybit_api.get_rate() or 1.0
            
        for lot in lots:
            try:
                if not (match := re.match(PUBG_LOTS_PATERN, lot.description)): continue
                
                uc_amount = int(match.group(1))
                lot_amount, new_price, raw_price = calculate_lot_params(vertex, keys, uc_amount, rub_usd_rate, withdraw_comission)
                
                dump_enabled = vertex.ADUMP_CFG.getboolean(str(lot.id), "enabled", fallback=False)
                if dump_enabled:
                    current_dumper_price = vertex.ADUMP_CFG.getfloat(str(lot.id), "product_price", fallback=0.0)
                    if abs(current_dumper_price - raw_price) > 0.01:
                        vertex.ADUMP_CFG.set(str(lot.id), "product_price", str(raw_price))
                        vertex.save_config(vertex.ADUMP_CFG, "configs/auto_dumping.cfg")
                        logger.info(f"Цена для лота #{lot.id} в auto_dumping.cfg обновлена на {raw_price}")

                price_to_check = lot.price
                if lot.amount != lot_amount or lot.is_active != bool(lot_amount) or (not dump_enabled and abs(price_to_check - new_price) > 0.01):
                    lot_fields = vertex.account.get_lot_fields(lot.id)
                    if not lot_fields:
                        logger.warning(f"Не удалось получить поля для лота #{lot.id}")
                        continue
                    
                    if not dump_enabled:
                        lot_fields.price = new_price
                        
                    lot_fields.amount = max(lot_amount, 1)
                    lot_fields.active = bool(lot_amount)
                    vertex.account.save_lot(lot_fields)
                    logger.info("Лот #%s на FunPay обновлен: кол-во=%s, активен=%s", lot.id, lot_amount, bool(lot_amount))
                    time.sleep(0.2)
                    
            except Exception as exc:
                logger.error("Ошибка при обработке лота %s: %s", getattr(lot, 'id', '?'), exc)
    except Exception as exc:
        logger.error("Критическая ошибка в update_lots: %s", exc, exc_info=True)


def lot_updater_loop(vertex: Vertex) -> NoReturn:
    logger.info("Запущен цикл обновления лотов pubg")
    while True:
        try:
            enabled = vertex.MAIN_CFG.getboolean("CodesActivator", "enabled", fallback=False)
            if vertex.account.is_initiated and enabled and not getattr(vertex, "paused", False):
                update_lots(vertex)
        except Exception as e:
            logger.error("Критическая ошибка в цикле обновления лотов: %s", e, exc_info=True)
        time.sleep(60 * 8)


def init_codes_activator_cp(vtx: Vertex, *args) -> None:
    MAIN_CBT = "aca"
    TOGGLE_CBT = f"{MAIN_CBT}.toggle"
    EDIT_TOKEN_CBT = f"{MAIN_CBT}.edit_token"
    EDIT_COMISSION_CBT = f"{MAIN_CBT}.edit_comission"
    UPDATE_LOTS_CBT = f"{MAIN_CBT}.update_lots"
    KEYS_NOMINALS_CBT = f"{MAIN_CBT}.keys_nominals"
    VIEW_FILE_CBT = f"{MAIN_CBT}.view_file"
    EDIT_KEYS_PRICE_CBT = f"{MAIN_CBT}.edit_keys_price"
    UPLOAD_KEYS_CBT = f"{MAIN_CBT}.upload_keys"
    DOWNLOAD_KEYS_CBT = f"{MAIN_CBT}.download_keys"
    CLEAR_KEYS_CBT = f"{MAIN_CBT}.clear_keys"
    MANUAL_ACTIVATION_CBT = f"{MAIN_CBT}.manual_activation"
    INPUT_ID_STATE = f"{MAIN_CBT}.input_id.state"
    INPUT_CODE_STATE = f"{MAIN_CBT}.input_code.state"
    PROFILE_LOTS_CBT = f"{MAIN_CBT}.profile_lots:"
    SELECT_LOT_CBT = f"{MAIN_CBT}.select_lot:"
    TOGGLE_ADUMP_CBT = f"{MAIN_CBT}.toggle_adump:"
    
    if not hasattr(vtx, "bybit_api"):
        setattr(vtx, "bybit_api", BybitAPI())
    
    Thread(target=lot_updater_loop, args=(vtx,), daemon=True).start()
    
    assert vtx.telegram is not None, "Telegram is not enabled"
    tg, bot = vtx.telegram, vtx.telegram.bot
    
    def menu(c: CallbackQuery):
        is_enabled = vtx.MAIN_CFG.getboolean("CodesActivator", "enabled")
        comission = vtx.MAIN_CFG.getfloat("CodesActivator", "comission", fallback=0.0)
        keyboard = K().add(B(f"{'🟢' if is_enabled else '🔴'} Активация кодов", callback_data=TOGGLE_CBT)) \
            .add(B("🔄 Обновить лоты", callback_data=UPDATE_LOTS_CBT)) \
            .add(B("⚡ Активировать код вручную", callback_data=MANUAL_ACTIVATION_CBT)) \
            .add(B("✏️ Токен", callback_data=EDIT_TOKEN_CBT), B("✏️ Комиссия", callback_data=EDIT_COMISSION_CBT)) \
            .add(B("🎫 Номиналы", callback_data=KEYS_NOMINALS_CBT)) \
            .add(B("🛒 Лоты", callback_data=f"{PROFILE_LOTS_CBT}0")) \
            .add(B(_("gl_back"), callback_data=CBT.MAIN2))
        bot.edit_message_text(f"<b>🎫 Управление активатором кодов:</b>\n<b>💰 Комиссия:</b> {comission}%", c.message.chat.id, c.message.id, reply_markup=keyboard)
    
    def toggle(c: CallbackQuery):
        is_enabled = vtx.MAIN_CFG.getboolean("CodesActivator", "enabled")
        vtx.MAIN_CFG.set("CodesActivator", "enabled", str(int(not is_enabled)))
        vtx.save_config()
        menu(c)
    
    def update_lots_callback(c: CallbackQuery):
        bot.answer_callback_query(c.id, "🔄 Обновление лотов...")
        update_lots(vtx)
    
    def edit_token(c: CallbackQuery):
        bot_m = bot.send_message(c.message.chat.id, "<b>✏️ Отправьте мне новый токен:</b>", reply_markup=static_keyboards.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, EDIT_TOKEN_CBT)
        bot.answer_callback_query(c.id)
    
    def act_edit_token(m: Message):
        tg.clear_state(m.chat.id, m.from_user.id, True)
        vtx.MAIN_CFG.set("CodesActivator", "token", m.text.strip())
        vtx.save_config()
        bot.send_message(m.chat.id, "✅ Токен успешно обновлён!")
    
    def edit_comission(c: CallbackQuery):
        bot_m = bot.send_message(c.message.chat.id, "<b>✏️ Укажите комиссию в %:</b>", reply_markup=static_keyboards.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, EDIT_COMISSION_CBT)
        bot.answer_callback_query(c.id)
    
    def act_edit_comission(m: Message):
        tg.clear_state(m.chat.id, m.from_user.id, True)
        try: comission = float(m.text.replace(",", "."))
        except (ValueError, TypeError): return bot.send_message(m.chat.id, "❌ Неверный формат комиссии")
        if not 0 <= comission <= 100: return bot.send_message(m.chat.id, "❌ Комиссия должна быть от 0 до 100%")
        vtx.MAIN_CFG.set("CodesActivator", "comission", str(comission))
        vtx.save_config()
        bot.send_message(m.chat.id, "✅ Комиссия успешно обновлена!")
    
    def progile_lots(c: CallbackQuery):
        offset = int(c.data.split(":")[-1])
        pubg_lots = vtx.account.get_trade_page_lots(SubCategoryTypes.COMMON, TARGET_SUBACTEGORY_ID)
        keyboard = K()
        lots = pubg_lots[offset: offset + 10]
        if not lots and offset > 0:
            offset = 0
            lots = pubg_lots[offset: offset + 10]
        for lot in lots:
            keyboard.add(B(f"{'🟢' if lot.is_active else '🔴'} {lot.description}", callback_data=f"{SELECT_LOT_CBT}{lot.id}:{offset}"))
        keyboard = add_navigation_buttons(keyboard, offset, 10, len(lots), len(pubg_lots), PROFILE_LOTS_CBT)
        keyboard.add(B(_("gl_back"), callback_data=MAIN_CBT))
        bot.edit_message_text("<b>🛒 Лоты PUBG:</b>", c.message.chat.id, c.message.id, reply_markup=keyboard)

    def select_lot(c: CallbackQuery):
        lot_id, offset = map(int, c.data.split(":")[1:])
        lot_fields = vtx.account.get_lot_fields(lot_id)
        if not lot_fields: return bot.answer_callback_query(c.id, "❌ Лот не найден")
        
        uc_amount = int(lot_fields.fields['fields[quantity2]'].replace(" UC", ""))
        uc_keys = calculate_uc_packs(uc_amount)
        prices = [get_keys_price(pack) for pack in uc_keys]
        prices_sum = sum(p or 0 for p in prices)
        
        dump_enabled = vtx.ADUMP_CFG.getboolean(str(lot_id), "enabled", fallback=False)
        text = (f"<b>🛒 Лот {lot_id}:</b>\n"
                f"<b>Номинал:</b> {uc_amount} UC\n"
                f"<b>Ключи:</b> {', '.join(map(str, uc_keys))}\n"
                f"<b>Цены ключей:</b> {', '.join(str(p) if p is not None else 'N/A' for p in prices)}\n"
                f"<b>Суммарная цена ключей:</b> {prices_sum} USD\n"
                f"<b>Демпинг:</b> {'✅ Включен' if dump_enabled else '❌ Выключен'}")
        keyboard = K().add(B("🔴 Включить демпинг" if not dump_enabled else "🟢 Выключить демпинг", callback_data=f"{TOGGLE_ADUMP_CBT}{lot_id}:{offset}")) \
                       .add(B(_("gl_back"), callback_data=f"{PROFILE_LOTS_CBT}{offset}"))
        bot.edit_message_text(text, c.message.chat.id, c.message.id, reply_markup=keyboard)

    def toggle_adump(c: CallbackQuery):
        lot_id, offset = c.data.split(":")[1:]
        if lot_id in vtx.ADUMP_CFG.sections():
            is_enabled = vtx.ADUMP_CFG.getboolean(lot_id, "enabled")
            vtx.ADUMP_CFG.set(lot_id, "enabled", "0" if is_enabled else "1")
        else:
            lot_fields = vtx.account.get_lot_fields(int(lot_id))
            uc_amount = int(lot_fields.fields['fields[quantity2]'].replace(" UC", ""))
            keys = {nominal: load_keys(nominal) for nominal in UC_PACKS}
            rub_usd_rate = 1.0
            if vtx.account.currency == "RUB" and hasattr(vtx, "bybit_api"):
                rub_usd_rate = vtx.bybit_api.get_rate() or 1.0
            _, _, raw_price = calculate_lot_params(vtx, keys, uc_amount, rub_usd_rate, 3 if vtx.account.currency == "RUB" else 6)
            
            vtx.ADUMP_CFG.add_section(lot_id)
            vtx.ADUMP_CFG.set(lot_id, "enabled", "1")
            vtx.ADUMP_CFG.set(lot_id, "name", f"{uc_amount} UC, Пополнение по ID")
            vtx.ADUMP_CFG.set(lot_id, "product_price", str(raw_price))
            vtx.ADUMP_CFG.set(lot_id, "only_online", "1")
            vtx.ADUMP_CFG.set(lot_id, "only_autodelivery", "0")
            vtx.ADUMP_CFG.set(lot_id, "dumping_percent", "1.0")
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        select_lot(c)
        bot.answer_callback_query(c.id, "✅ Состояние обновлено!")
    
    def keys_nominals(c: CallbackQuery):
        kb = K().add(*[B(f"Коды {uc} UC", callback_data=f"{VIEW_FILE_CBT}:{uc}") for uc in UC_PACKS]) \
               .add(B(_("gl_back"), callback_data=MAIN_CBT))
        bot.edit_message_text("<b>🎫 Номиналы кодов:</b>", c.message.chat.id, c.message.id, reply_markup=kb)

    def view_file(c: CallbackQuery):
        uc_value = int(c.data.split(":")[-1])
        keys = load_keys(uc_value)
        keys_string = "\n".join(keys[:20]) if keys else "<u>Ключи отсутствуют</u>"
        if len(keys) > 20: keys_string += f"\n... Ещё {len(keys) - 20} ключей"
        price = get_keys_price(uc_value)
        kb = K()
        price_text = "✏️ Установить цену" if price is None else "✏️ Изменить цену"
        kb.add(B(price_text, callback_data=f"{EDIT_KEYS_PRICE_CBT}:{uc_value}"))
        if price is not None: kb.add(B("➕ Загрузить ключи", callback_data=f"{UPLOAD_KEYS_CBT}:{uc_value}"))
        kb.add(B("🗑️ Очистить все ключи", callback_data=f"{CLEAR_KEYS_CBT}:{uc_value}"), B("📥 Скачать ключи", callback_data=f"{DOWNLOAD_KEYS_CBT}:{uc_value}"))
        kb.add(B(_("gl_back"), callback_data=KEYS_NOMINALS_CBT))
        bot.edit_message_text(f"<b>🔑 Коды {uc_value} UC:</b>\n<b>💰 Цена:</b> {price or 'N/A'} USD\n<b>🎫 Кодов:</b> {len(keys)}\n\n{keys_string}", c.message.chat.id, c.message.id, reply_markup=kb)

    def edit_keys_price(c: CallbackQuery):
        uc_value = int(c.data.split(":")[-1])
        bot_m = bot.send_message(c.message.chat.id, f"<b>✏️ Укажите цену в USD для ключей {uc_value} UC:</b>", reply_markup=static_keyboards.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, EDIT_KEYS_PRICE_CBT, data={"uc_value": uc_value})
        bot.answer_callback_query(c.id)

    def act_edit_keys_price(m: Message):
        state = tg.get_state(m.chat.id, m.from_user.id)
        tg.clear_state(m.chat.id, m.from_user.id, True)
        uc_value = int(state["data"]["uc_value"])
        try: price = float(m.text.replace(",", "."))
        except (ValueError, TypeError): return bot.send_message(m.chat.id, "❌ Неверный формат цены")
        if price <= 0: return bot.send_message(m.chat.id, "❌ Цена должна быть больше 0")
        set_keys_price(uc_value, price)
        bot.send_message(m.chat.id, "✅ Цена успешно обновлена!")
    
    def act_upload_keys(c: CallbackQuery):
        bot_m = bot.send_message(c.message.chat.id, "<b>✏️ Отправьте мне файл или ключи построчно:</b>", reply_markup=static_keyboards.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, UPLOAD_KEYS_CBT, data={"uc_value": int(c.data.split(":")[-1])})
        bot.answer_callback_query(c.id)

    def upload_keys(m: Message):
        state = tg.get_state(m.chat.id, m.from_user.id)
        uc_value = int(state["data"]["uc_value"])
        tg.clear_state(m.chat.id, m.from_user.id, True)
        keys = []
        if m.document:
            if file_uploader.check_file(tg, m) and file_uploader.download_file(tg, m):
                with open("storage/cache/temp_file.txt", "r", encoding="utf-8") as f:
                    keys = [line.strip() for line in f if line.strip()]
                os.remove("storage/cache/temp_file.txt")
        elif m.text:
            keys = [line.strip() for line in m.text.strip().split("\n") if line.strip()]
        if keys:
            append_keys(uc_value, keys)
            bot.send_message(m.chat.id, f"✅ Успешно загружено {len(keys)} ключей для {uc_value} UC!")

    def clear_keys(c: CallbackQuery):
        uc_value = int(c.data.split(":")[-1])
        keys = load_keys(uc_value)
        if not keys: return bot.answer_callback_query(c.id, "🔑 Ключи отсутствуют")
        remove_keys(uc_value, keys)
        bot.answer_callback_query(c.id, "🗑️ Ключи успешно удалены")
        view_file(c)
    
    def download_keys(c: CallbackQuery):
        uc_value = int(c.data.split(":")[-1])
        keys = load_keys(uc_value)
        if not keys: return bot.answer_callback_query(c.id, "🔑 Ключи отсутствуют")
        doc = io.BytesIO("\n".join(keys).encode("utf-8"))
        bot.send_document(c.message.chat.id, doc, visible_file_name=f"keys_{uc_value}.txt", caption=f"🔑 Коды {uc_value} UC")
        bot.answer_callback_query(c.id)

    def manual_activation(c: CallbackQuery):
        bot_m = bot.send_message(c.message.chat.id, "<b>✏️ Отправьте мне игровой ID:</b>", reply_markup=static_keyboards.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, INPUT_ID_STATE)
        bot.answer_callback_query(c.id)

    def act_input_code(m: Message):
        tg.clear_state(m.chat.id, m.from_user.id, True)
        if m.text is None or not PUBG_ID_PATTERN.match(m.text.strip()):
            return bot.send_message(m.chat.id, "❌ Неверный ID")

        bot_m = bot.send_message(m.chat.id, "<b>✏️ Отправьте мне код:</b>", reply_markup=static_keyboards.CLEAR_STATE_BTN())
        tg.set_state(m.chat.id, bot_m.id, m.from_user.id, INPUT_CODE_STATE, data={"player_id": m.text.strip()})
    
    def manual_process(m: Message):
        state = tg.get_state(m.chat.id, m.from_user.id)
        player_id = state["data"]["player_id"]
        tg.clear_state(m.chat.id, m.from_user.id, True)
        base_url = vtx.MAIN_CFG.get("CodesActivator", "baseURL")
        token = vtx.MAIN_CFG.get("CodesActivator", "token")

        response = activate_code(base_url, token, m.text.strip(), player_id)
        message = response.get("message", "Unknown error")
        if response.get("status") == "success":
            bot.send_message(m.chat.id, f"✅ Код активирован!\nНик: {response.get('player_name', 'N/A')}")
        else:
            bot.send_message(m.chat.id, f"❌ Ошибка: {message}")

    tg.cbq_handler(menu, lambda c: c.data == MAIN_CBT)
    tg.cbq_handler(toggle, lambda c: c.data == TOGGLE_CBT)
    tg.cbq_handler(update_lots_callback, lambda c: c.data == UPDATE_LOTS_CBT)
    tg.cbq_handler(edit_token, lambda c: c.data == EDIT_TOKEN_CBT)
    tg.msg_handler(act_edit_token, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, EDIT_TOKEN_CBT))
    tg.cbq_handler(edit_comission, lambda c: c.data == EDIT_COMISSION_CBT)
    tg.msg_handler(act_edit_comission, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, EDIT_COMISSION_CBT))
    tg.cbq_handler(keys_nominals, lambda c: c.data == KEYS_NOMINALS_CBT)
    tg.cbq_handler(view_file, lambda c: c.data.startswith(f"{VIEW_FILE_CBT}:"))
    tg.cbq_handler(edit_keys_price, lambda c: c.data.startswith(f"{EDIT_KEYS_PRICE_CBT}:"))
    tg.msg_handler(act_edit_keys_price, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, EDIT_KEYS_PRICE_CBT))
    tg.cbq_handler(act_upload_keys, lambda c: c.data.startswith(f"{UPLOAD_KEYS_CBT}:"))
    tg.file_handler(UPLOAD_KEYS_CBT, upload_keys)
    tg.msg_handler(upload_keys, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, UPLOAD_KEYS_CBT))
    tg.cbq_handler(clear_keys, lambda c: c.data.startswith(f"{CLEAR_KEYS_CBT}:"))
    tg.cbq_handler(download_keys, lambda c: c.data.startswith(f"{DOWNLOAD_KEYS_CBT}:"))
    tg.cbq_handler(progile_lots, lambda c: c.data.startswith(PROFILE_LOTS_CBT))
    tg.cbq_handler(select_lot, lambda c: c.data.startswith(SELECT_LOT_CBT))
    tg.cbq_handler(toggle_adump, lambda c: c.data.startswith(TOGGLE_ADUMP_CBT))
    tg.cbq_handler(manual_activation, lambda c: c.data == MANUAL_ACTIVATION_CBT)
    tg.msg_handler(act_input_code, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_ID_STATE))
    tg.msg_handler(manual_process, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_CODE_STATE))

BIND_TO_PRE_INIT = [init_codes_activator_cp]
BIND_TO_LAST_CHAT_MESSAGE_CHANGED = [message_handler]
BIND_TO_NEW_MESSAGE = [message_handler]
BIND_TO_NEW_ORDER = [order_handler]
BIND_TO_ORDER_STATUS_CHANGED = [order_status_changed_handler]