from __future__ import annotations
import logging
import math
import re
import sqlite3
from threading import Thread
from typing import Any, TYPE_CHECKING, Literal
from cachetools import TTLCache
from functools import wraps

from FragmentAPI.client import FragmentAPI
from FragmentAPI.models import SearchRecipientResponse
from FragmentAPI.exceptions import AccountAlreadyHasPremium
from FragmentAPI.utils import add_recepient_to_payload
from tg_bot.utils import NotificationTypes, add_navigation_buttons
from tg_bot import CBT, static_keyboards
if TYPE_CHECKING:
    from vertex import Vertex

from FunPayAPI import types, events
from FunPayAPI import enums
from telebot.types import CallbackQuery, Message, InlineKeyboardMarkup as K, InlineKeyboardButton as B
from bybit_api import BybitAPI

import json
import requests
import time
import os


INVISIBLE_SPACE = "⁤"
TELEGRAM_USERNAME_PATTERN = re.compile(r'(?:^https?://t\.me/|^@|^)([a-zA-Z0-9_]{5,32})(?:/)?$')
TELEGRAM_STARS_SUBCATEGORY_ID = 2418
TELEGRAM_PREMIUM_SUBCATEGORY_ID = 1391
MIN_STARS_QUANTITY = 50
MAX_STARS_QUANTITY = 1_000_000
STARS_USD_PRICE = 0.015
PREMIUM_MONTHS = [3, 6, 12]
PREMIUM_USD_PRICES = {3: 12, 6: 16, 12: 29}
MAX_ATTEMPTS = 3
FUNPAY_WITHDRAW_COMISSION = 6
IGNORE_SYMBOLS = ["!"]
HELP_COMMAND = "!помощь"
PAUSE_COMMAND = "!пауза"
RESUME_COMMAND = "!возобновить"
TONVIEWER_BASE_URL = "https://tonviewer.com/transaction/"
BYBIT_USER_ID = 217194552
PAID_ORDERS: dict[str, bool] = TTLCache(maxsize=1000, ttl=60 * 5)

logger = logging.getLogger("FPV.handlers")


def mask_string(string: str) -> str:
    return "".join(f"{char}{INVISIBLE_SPACE}" for char in string).rstrip(INVISIBLE_SPACE)


def mask_username(username):
    length = len(username)
    if length <= 3:
        return username[0] + '*' * (length - 1)
    else:
        return username[:3] + '*' * (length - 3)


def run_in_thread(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        def thread_target():
            try:
                func(*args, **kwargs)
            except Exception as e:
                logger.error("Ошибка в run_in_thread: %s", e)
                logger.debug("TRACEBACK", exc_info=True)

        thread = Thread(target=thread_target)
        thread.start()
        return thread

    return wrapper


class TonApiClient:
    def __init__(self, seed_phrase: str) -> None:
        self.seed_phrase = seed_phrase
        self.base_url = "http://localhost:8000"
    
    
    def _request(self, endpoint: str, data: dict = {}) -> dict:
        data.update({"seed_phrase": self.seed_phrase})
        response = requests.post(url=f"{self.base_url}/{endpoint}", data=data)
        response.raise_for_status()
        return response.json()
    
    
    def _request(self, endpoint: str, data: dict = {}) -> dict:
        data.update({"seed_phrase": self.seed_phrase})
        response = requests.post(url=f"{self.base_url}/{endpoint}", data=data)
        response.raise_for_status()
        return response.json()
    
    
    def transfer(self, destination: str, nano_amount: int, payload: str) -> tuple[bool, str, str]:
        data = self._request("transfer", data={
            "destination": destination,
            "nano_amount": nano_amount,
            "payload": payload
        })
        return data["status"] == "ok", data.get("message", "ok"), data.get("transaction_hash", "")
    
    
    def get_balance(self) -> float | None:
        data = self._request("get_balance")
        return data['balance'] if data['status'] == "ok" else None


class Settings:
    BASE_CONFIG = {
        "fragment_cookie": "",
        "ton_seed": "",
        "enabled": False,
        "stars": {
            "percent": 15,
            "lots_settings": {}
        },
        "premium": {
            "percent": 15,
            "lots_settings": {}
        }
    }
    CONFIG_PATH = "storage/cache/fragment_api_settings.json"
    
    def __init__(self) -> None:
        self.data: dict = self.load()
    
    def load(self) -> dict:
        if not os.path.exists(self.CONFIG_PATH):
            with open(self.CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.BASE_CONFIG, f, indent=4)
                
            return self.BASE_CONFIG
        
        with open(self.CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    
    
    def save(self) -> None:
        with open(self.CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=4)


class States:
    DB_PATH = "storage/cache/fragment_states.db"
    
    @classmethod
    def initialize_db(cls):
        if not os.path.exists(cls.DB_PATH):
            with sqlite3.connect(cls.DB_PATH) as conn:
                cursor = conn.cursor()
                cursor.execute('''
                    CREATE TABLE states (
                        order_id TEXT,
                        buyer_username TEXT,
                        quantity INTEGER,
                        order_amount INTEGER,
                        category TEXT,
                        attempts INTEGER,
                        paused BOOLEAN,
                        PRIMARY KEY (order_id, buyer_username)
                    )
                ''')
                conn.commit()

    @classmethod
    def set_state(cls, order_id: str, buyer_username: str, quantity: int, order_amount: int, category: Literal['stars', 'premium']) -> None:
        cls.initialize_db()
        with sqlite3.connect(cls.DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT OR REPLACE INTO states (order_id, buyer_username, quantity, order_amount, category, attempts, paused)
                VALUES (?, ?, ?, ?, ?, 0, 0)
            ''', (order_id, buyer_username, quantity, order_amount, category))
            conn.commit()
        logger.info("Добавлен стейт %s", f"{buyer_username} {order_id}")

    @classmethod
    def get_buyer_states(cls, buyer_username: str) -> list[dict[str, Any]]:
        cls.initialize_db()
        with sqlite3.connect(cls.DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM states WHERE buyer_username = ?', (buyer_username,))
            rows = cursor.fetchall()
        return [
            {
                "order_id": row[0],
                "buyer_username": row[1],
                "quantity": row[2],
                "order_amount": row[3],
                "category": row[4],
                "attempts": row[5],
                "paused": row[6]
            }
            for row in rows
        ]

    @classmethod
    def add_attempt(cls, order_id: str, buyer_username: str) -> None:
        cls.initialize_db()
        with sqlite3.connect(cls.DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE states
                SET attempts = attempts + 1
                WHERE order_id = ? AND buyer_username = ?
            ''', (order_id, buyer_username))
            conn.commit()
        logger.info("Добавлена попытка для стейта %s", f"{buyer_username} {order_id}")

    @classmethod
    def remove_state(cls, order_id: str, buyer_username: str) -> None:
        cls.initialize_db()
        with sqlite3.connect(cls.DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM states WHERE order_id = ? AND buyer_username = ?', (order_id, buyer_username))
            conn.commit()
        logger.info("Удален стейт %s", f"{buyer_username} {order_id}")

    @classmethod
    def pause_buyer_states(cls, buyer_username: str) -> None:
        cls.initialize_db()
        with sqlite3.connect(cls.DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE states
                SET paused = 1
                WHERE buyer_username = ?
            ''', (buyer_username,))
            conn.commit()
        logger.info("Пауза для покупателя %s", buyer_username)

    @classmethod
    def resume_buyer_states(cls, buyer_username: str) -> None:
        cls.initialize_db()
        with sqlite3.connect(cls.DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute('''
                UPDATE states
                SET paused = 0, attempts = 0
                WHERE buyer_username = ?
            ''', (buyer_username,))
            conn.commit()
        logger.info("Возобновление для покупателя %s", buyer_username)


settings = Settings()
fragment_api = FragmentAPI(settings.data["fragment_cookie"])
ton_api = TonApiClient(settings.data["ton_seed"])


def process_order(
    vertex: Vertex,
    category: Literal['stars', 'premium'],
    quantity: int,
    recipient: SearchRecipientResponse,
    username: str,
    order_amount: int
) -> tuple[bool, str, str]:
    
    balance = ton_api.get_balance()
    if category == "stars":
        usd_price = STARS_USD_PRICE * quantity
        full_amount = quantity * order_amount
    else:
        usd_price = PREMIUM_USD_PRICES[quantity]
        full_amount = quantity
        
    if (balance * fragment_api.ton_rate) < 15:
        # Low balance condition
        Thread(target=update_lots, args=(vertex, category)).start()
    
    if balance is None or ((balance * fragment_api.ton_rate) < usd_price):
        return False, "Недостаточно средств на балансе", None
    
    logger.info("Создание ордера %s, %s, %s", category, quantity, recipient.found.name)
    try:
        if category == "stars":
            init_buy_request = fragment_api.init_stars_buy_request(recipient.found.recipient, full_amount)
            buy_request = fragment_api.get_stars_buy_link(init_buy_request.req_id)
        else:
            init_buy_request = fragment_api.init_gift_premium_request(recipient.found.recipient, full_amount)
            buy_request = fragment_api.get_gift_premium_link(init_buy_request.req_id)
        
        success, message, transaction_hash = True, "OK", None
        logger.info("Создан ордер %s", recipient)
    except Exception as e:
        logger.info("Ошибка при создании ордера: %s", e)
        success, message, transaction_hash = False, str(e), None
        
    old_payload = buy_request.transaction.messages[0].fixed_payload
    masked_username = mask_username(username)
    new_payload = add_recepient_to_payload(old_payload, masked_username, category)

    if success:
        try:
            success, message, transaction_hash = ton_api.transfer(
                destination=buy_request.transaction.messages[0].address,
                nano_amount=buy_request.transaction.messages[0].amount,
                payload=new_payload
            )
            logger.info("Оплачен ордер %s, %s, %s", category, quantity, recipient.found.name)
        except Exception as e:
            logger.info("Ошибка при оплате ордера: %s", e)
            success, message, transaction_hash = False, str(e), None
    
    return success, message, transaction_hash


def username_error(vertex: Vertex, chat_id: int, buyer_username: str) -> None:
    logger.info("Получен неверный юзернейм, покупатель %s", buyer_username)
    vertex.send_message(chat_id, f"❗ Вы ввели неверное имя пользователя! Попробуйте ещё раз:", buyer_username)


def set_order_manual_state(vertex: Vertex, order_id: str, message: str, chat_id: int, buyer_username: str) -> None:
    logger.error("Ошибка при автопокупке fragment: %s, покупатель: %s", message, buyer_username)
    vertex.send_message(chat_id, f"❌ Ошибка при автоматическом выполнении заказа! Продавец свяжется с вами в ближайшее время.", buyer_username)
    States.remove_state(order_id, buyer_username)
    if vertex.telegram:
        Thread(
            target=vertex.telegram.send_notification,
            args=(f"<b>❌ Невозможно выполнить ордер автовыполнения fragment #{order_id} ({buyer_username})!</b>\n{message}",),
            kwargs={"notification_type": NotificationTypes.other}
        ).start()


def order_success(
    vertex: Vertex,
    order_id: str,
    chat_id: int,
    buyer_username: str,
    category: Literal['stars', 'premium'],
    quantity: int,
    account: str,
    transaction_hash: str | None = None
) -> None:
    logger.info("Автовыполнение fragment выполнено успешно, покупатель %s", buyer_username)
    account = mask_string(account)
    if category == "stars":
        message = f"✅ {quantity} звёзд упешно отправлены на аккаунт {account}!\nНе забудьте подтвердить заказ."
    else:
        message = f"✅ Подписка телеграм премиум на {quantity} мес. успешно отправлена на аккаунт {account}!\nНе забудьте подтвердить заказ."
    if transaction_hash:
        message += f"\n\nТранзакция: {TONVIEWER_BASE_URL}{transaction_hash}"
    vertex.send_message(chat_id, message, buyer_username)
    States.remove_state(order_id, buyer_username)


@run_in_thread
def order_handler(vertex: Vertex, event: events.NewOrderEvent, *args):
    buyer = event.order.buyer_username
    
    if any(
        [
            vertex.account.username == buyer,
            event.order.status != types.OrderStatuses.PAID,
            not settings.data["enabled"],
            buyer in vertex.blacklist,
        ]
    ):
        return
    
    order = vertex.account.get_order(event.order.id)
    if order.subcategory.id == TELEGRAM_STARS_SUBCATEGORY_ID:
        category = "stars"
        quantity = int(order.fields['Количество звёзд'].split()[0])
        if MIN_STARS_QUANTITY > (quantity * order.amount) > MAX_STARS_QUANTITY:
            return
    elif order.subcategory.id == TELEGRAM_PREMIUM_SUBCATEGORY_ID:
        category = "premium"
        quantity = int(order.fields['Тип'].split()[0])
        if quantity not in PREMIUM_MONTHS:
            return
    else:
        return
    
    chat = vertex.account.get_chat_by_name(buyer)
    assert chat is not None, "Чат не найден"
    
    logger.info("Получен заказ автовыполнения fragment, покупатель %s", buyer)
    
    username_in_fields = order.fields.get("Telegram Username")
    if not username_in_fields or not (match := TELEGRAM_USERNAME_PATTERN.search(username_in_fields)):
        username_error(vertex, chat.id, buyer)
        States.set_state(order.id, buyer, quantity, order.amount, category)
        return
    
    username = match.group(1)
    if category == "stars":
        amount = quantity * order.amount
        init_message = f"🔄️ Отправка {amount} Stars..."
        recipient_response = fragment_api.search_stars_recipient(username)
    else:
        amount = quantity
        init_message = f"🔄️ Отправка подписки премиум ({amount} мес.)..."
        
        try:
            recipient_response = fragment_api.search_premium_gift_recipient(username)
        except AccountAlreadyHasPremium:
            vertex.send_message(chat.id, "❗ У этого пользователя уже есть премиум подписка! Попробуйте ещё раз:", buyer)
            States.set_state(order.id, buyer, quantity, order.amount, category)
            return
        
    if recipient_response is None:
        username_error(vertex, chat.id, buyer)
        States.set_state(order.id, buyer, quantity, order.amount, category)
        return
    
    vertex.send_message(chat.id, init_message, buyer)
    try:
        success, message, transaction_hash = process_order(
            vertex=vertex,
            category=category,
            quantity=quantity,
            recipient=recipient_response,
            username=username,
            order_amount=order.amount
        )
        if not success:
            set_order_manual_state(
                vertex=vertex,
                order_id=order.id,
                message=message,
                chat_id=chat.id,
                buyer_username=buyer
            )
        else:
            order_success(
                vertex=vertex,
                order_id=order.id,
                chat_id=chat.id,
                buyer_username=buyer,
                category=category,
                quantity=amount,
                account=recipient_response.found.name,
                transaction_hash=transaction_hash
            )
            
            
    except Exception as exc:
        logger.error("Ошибка в thread_wrapper: %s", exc)
        logger.debug("TRACEBACK", exc_info=True)


@run_in_thread
def message_handler(vertex: Vertex, event: events.NewMessageEvent):
    author = event.message.author
    its_me = event.message.author_id == vertex.account.id
    chat_id = event.message.chat_id
    text = event.message.text
    
    if any(
        [
            its_me,
            event.message.badge,
            not text,
            not settings.data["enabled"],
            vertex.old_mode_enabled,
            author in vertex.blacklist,
            any([chr in text for chr in IGNORE_SYMBOLS]),
        ]
    ):
        return
    
    orders = States.get_buyer_states(author)

    for order in orders:
        order_obj = vertex.account.get_order(order['order_id'])
        if order_obj.status != types.OrderStatuses.PAID:
            States.remove_state(order['order_id'], author)
            continue
        
        if not (match := TELEGRAM_USERNAME_PATTERN.search(text)):
            if order['attempts'] >= MAX_ATTEMPTS:
                set_order_manual_state(
                    vertex=vertex,
                    order_id=order['order_id'],
                    message="Превышено кол-во попыток ввода юзернейма",
                    chat_id=chat_id,
                    buyer_username=author
                )
            else:
                username_error(vertex, chat_id, author)
                States.add_attempt(order['order_id'], author)
            return
        
        
        username = match.group(1)
        if order['category'] == "stars":
            amount = order['quantity'] * order['order_amount']
            init_message = f"🔄️ Отправка {amount} Stars..."
            recipient_response = fragment_api.search_stars_recipient(username)
        else:
            amount = order['quantity']
            init_message = f"🔄️ Отправка подписки премиум ({amount} мес.)..."
            
            try:
                recipient_response = fragment_api.search_premium_recipient(username)
            except AccountAlreadyHasPremium:
                if order['attempts'] >= MAX_ATTEMPTS:
                    set_order_manual_state(
                        vertex=vertex,
                        order_id=order['order_id'],
                        message="Превышено кол-во попыток ввода юзернейма",
                        chat_id=chat_id,
                        buyer_username=author
                    )
                else:
                    vertex.send_message(chat_id, "❗ У этого пользователя уже есть премиум подписка! Попробуйте ещё раз:", author)
                    States.add_attempt(order['order_id'], author)
                return
            
        if recipient_response is None:
            username_error(vertex, chat_id, author)
            return
        
        if PAID_ORDERS.get(order['order_id'], False) is True:
            continue
        
        PAID_ORDERS[order['order_id']] = True
        
        vertex.send_message(chat_id, init_message, author)
        try:
            success, message, transaction_hash = process_order(
                vertex=vertex,
                category=order['category'],
                quantity=order['quantity'],
                recipient=recipient_response,
                username=username,
                order_amount=order['order_amount']
            )
            if not success:
                set_order_manual_state(
                    vertex=vertex,
                    order_id=order['order_id'],
                    message=message,
                    chat_id=chat_id,
                    buyer_username=author
                )
            else:
                order_success(
                    vertex=vertex,
                    order_id=order['order_id'],
                    chat_id=chat_id,
                    buyer_username=author,
                    category=order['category'],
                    quantity=amount,
                    account=recipient_response.found.name,
                    transaction_hash=transaction_hash
                )
                
        except Exception as exc:
            logger.error("Ошибка в thread_wrapper: %s", exc)
            logger.debug("TRACEBACK", exc_info=True)


@run_in_thread
def command_handler(vertex: Vertex, event: events.NewMessageEvent):
    author = event.message.author
    its_me = event.message.author_id == vertex.account.id
    chat_id = event.message.chat_id
    text = event.message.text
    chat = vertex.account.get_chat_by_id(int(chat_id))
    
    if any(
        [
            event.message.badge,
            not text,
            not settings.data["enabled"],
            vertex.old_mode_enabled,
            not its_me and author in vertex.blacklist
        ]
    ):
        return
    
    states = States.get_buyer_states(chat.name)
    for order in states:
        order_obj = vertex.account.get_order(order['order_id'])
        if order_obj.status != types.OrderStatuses.PAID:
            States.remove_state(order['order_id'], chat.name)
            continue
        
        if text == HELP_COMMAND and not its_me:
            States.pause_buyer_states(chat.name)
            return
        
        if text == PAUSE_COMMAND and its_me:
            States.pause_buyer_states(chat.name)
            vertex.send_message(chat_id, "🔴 Автовыполнение приостановлено!", chat.name)
            return
        
        if text == RESUME_COMMAND and its_me:
            States.resume_buyer_states(chat.name)
            vertex.send_message(chat_id, "🟢 Автовыполнение возобновлено!", chat.name)
            return


@run_in_thread
def order_status_changed_handler(vertex: Vertex, event: events.OrderStatusChangedEvent):
    buyer = event.order.buyer_username
    
    if any(
        [
            vertex.account.username == buyer,
            event.order.status not in (types.OrderStatuses.CLOSED, types.OrderStatuses.REFUNDED),
            not settings.data["enabled"]
        ]
    ):
        return

    States.remove_state(event.order.id, buyer)


def update_lots(vertex: Vertex, only_one_category: str | None = None) -> None:
    try:
        if only_one_category is None:
            stars_lots = vertex.account.get_trade_page_lots(enums.SubCategoryTypes.COMMON, TELEGRAM_STARS_SUBCATEGORY_ID)
            premium_lots = vertex.account.get_trade_page_lots(enums.SubCategoryTypes.COMMON, TELEGRAM_PREMIUM_SUBCATEGORY_ID)
            all_lots = {lot: "stars" for lot in stars_lots} | {lot: "premium" for lot in premium_lots}
        else:
            lots = vertex.account.get_trade_page_lots(
                subcategory_type=enums.SubCategoryTypes.COMMON,
                subcategory_id=TELEGRAM_STARS_SUBCATEGORY_ID if only_one_category == "stars" else TELEGRAM_PREMIUM_SUBCATEGORY_ID
            )
            all_lots = {lot: only_one_category for lot in lots}
            
        balance = ton_api.get_balance()
        if not balance:
            return vertex.telegram.send_notification(
                text="❗ Не удалось получить баланс кошелька TON в цикле обновления лотов!",
                notification_type=NotificationTypes.other
            )

        for lot, category in all_lots.items():
            try:
                if category == "premium":
                    match = re.search(r", (\d{1,2}) месяц(?:ев|а)?, ", lot.description)
                else:
                    match = re.search(r"(\d{2,}) звёзд$", lot.description)
                
                if not match:
                    continue
                
                quantity = int(match.group(1))
                ton_rate = fragment_api.ton_rate
                
                if category == "stars":
                    usd_price_per_pack = STARS_USD_PRICE * quantity
                    new_amount = math.floor(balance * ton_rate / usd_price_per_pack)
                else:
                    usd_price_per_one = PREMIUM_USD_PRICES[quantity]
                    new_amount = math.floor(balance * ton_rate / usd_price_per_one)
                
                if bool(new_amount) != lot.is_active or (lot.amount and new_amount != lot.amount):
                    lot_fileds = vertex.account.get_lot_fields(lot.id)
                    
                    lot_fileds.active = new_amount > 0
                    lot_fileds.deactivate_after_sale = new_amount == 1
                    lot_fileds.amount = new_amount
                        
                    vertex.account.save_lot(lot_fileds)
                    time.sleep(0.3)
                    
            except Exception as exc:
                logger.error("Ошибка в lot_updater_loop: %s", exc)
                logger.debug("TRACEBACK", exc_info=True)
    
    except Exception as exc:
        logger.error("Ошибка в set_amount_loop: %s", exc)
        logger.debug("TRACEBACK", exc_info=True)


def lot_updater_loop(vertex: Vertex):
    logger.info("Запущен цикл обновления лотов fragment")
    
    while True:
        paused = getattr(vertex, "paused", False)
        if not vertex.account.is_initiated or not settings.data['enabled'] or paused:
            time.sleep(30)
            continue
        
        update_lots(vertex)
        
        time.sleep(60 * 15)


def main(vertex: Vertex):
    vertex_bybit_api = getattr(vertex, "bybit_api", None)
    if vertex_bybit_api is None:
        setattr(vertex, "bybit_api", BybitAPI(user_id=BYBIT_USER_ID))
    
    Thread(target=lot_updater_loop, args=(vertex,), daemon=True).start()
    
    tg = vertex.telegram
    bot = tg.bot
    lots_cache = TTLCache(maxsize=1000, ttl=60 * 5)
    
    MAIN_CBT = "fg"
    TOGGLE_CBT = f"{MAIN_CBT}:toggle"
    CATEGORY_CBT = f"{MAIN_CBT}:category"
    UPDATE_ALL_LOTS = f"{MAIN_CBT}:update_all_lots"
    CATEGORY_LOTS_CBT = f"{MAIN_CBT}:category_lots"
    EDIT_DEFAULT_COMISSION_CBT = f"{MAIN_CBT}:edit_default_comission"
    UPDATE_CATEGORY_LOTS_CBT = f"{MAIN_CBT}:update_category_lots"
    SELECT_LOT_CBT = f"{MAIN_CBT}:select_lot"
    EDIT_LOT_COMISSION_CBT = f"{MAIN_CBT}:edit_lot_comission"
    RESET_LOT_COMISSION_CBT = f"{MAIN_CBT}:reset_lot_comission"
    
    
    def get_lots_kb(category: str, offset: int) -> K:
        if (cached_lots := lots_cache.get(category)) is not None:
            all_lots = cached_lots
        else:
            subcategory_id = TELEGRAM_STARS_SUBCATEGORY_ID if category == "stars" else TELEGRAM_PREMIUM_SUBCATEGORY_ID
            all_lots = vertex.account.get_trade_page_lots(enums.SubCategoryTypes.COMMON, subcategory_id)
            lots_cache[category] = all_lots
        
        keyboard = K()
        lots = all_lots[offset: offset + 15]
        if not lots and offset != 0:
            offset = 0
            lots = all_lots[offset: offset + 15]

        for lot in lots:
            lot_settings: dict = settings.data[category]["lots_settings"].get(str(lot.id), {})
            default_comission = settings.data[category]["percent"]
            settings_comission: int | None = lot_settings.get("comission")
            comission = settings_comission or default_comission
            
            keyboard.add(
                B(
                    text=f"{'🟢' if lot.is_active else '🔴'} {comission}% | {lot.description}",
                    callback_data=f"{SELECT_LOT_CBT}:{category}:{lot.id}"
                )
            )

        keyboard = add_navigation_buttons(keyboard, offset, 15, len(lots),
                                        len(all_lots), CATEGORY_LOTS_CBT, extra=[category])

        keyboard.add(B("◀️ Назад", callback_data=f"{CATEGORY_CBT}:{category}"))
        return keyboard
    
    
    def get_lot_message(category: str, lot_id: int) -> tuple[str, K]:
        if (cached_lots := lots_cache.get(category)) is not None:
            all_lots = cached_lots
        else:
            subcategory_id = TELEGRAM_STARS_SUBCATEGORY_ID if category == "stars" else TELEGRAM_PREMIUM_SUBCATEGORY_ID
            all_lots = vertex.account.get_trade_page_lots(enums.SubCategoryTypes.COMMON, subcategory_id)
            lots_cache[category] = all_lots
        
        lot = next((lot for lot in all_lots if lot.id == lot_id), None)
        if not lot:
            return "<b>❌ Лот не найден</b>", K().add(B("◀️ Назад", callback_data=f"{CATEGORY_LOTS_CBT}:{category}:0"))
    
        if category == "stars":
            match = re.search(r"(\d{2,}) звёзд$", lot.description)
        else:
            match = re.search(r", (\d{1,2}) месяц(?:ев|а)?, ", lot.description)
        if not match:
            return "<b>❌ Лот не найден</b>", K().add(B("◀️ Назад", callback_data=f"{CATEGORY_LOTS_CBT}:{category}:0"))
        
        quantity = int(match.group(1))
        lot_settings: dict = settings.data[category]["lots_settings"].get(str(lot_id), {})
        default_comission = settings.data[category]["percent"]
        settings_comission: int = lot_settings.get("comission")
        comission_text = f"{settings_comission}%" if settings_comission else f"{default_comission}% (по умолчанию)"
        
        rub_usd_rate = vertex.bybit_api.get_rate()
        usd_price = STARS_USD_PRICE * quantity if category == "stars" else PREMIUM_USD_PRICES[quantity]
        rub_price = round(usd_price * rub_usd_rate, 2)
        
        message = f"🔧 <b>Настройки лота {lot.description}</b>\n\n" \
                    f"💰 <b>Цена на FP:</b> {lot.price} RUB \n" \
                    f"💸 <b>Закупочная цена:</b> {rub_price} RUB | {round(usd_price, 2)} USD\n" \
                    f"🔒 <b>Активен:</b> {'Да' if lot.is_active else 'Нет'}\n" \
                    f"📉 <b>Комиссия:</b> {comission_text}\n" \
                    f"🆔 <b>ID Лота:</b> {lot.id}"
        
        keyboard = K() \
            .add(
                B("📉 Изменить комиссию", callback_data=f"{EDIT_LOT_COMISSION_CBT}:{category}:{lot.id}"),
                B("📉 Сбросить комиссию", callback_data=f"{RESET_LOT_COMISSION_CBT}:{category}:{lot.id}")
            ) \
            .add(B("◀️ Назад", callback_data=f"{CATEGORY_LOTS_CBT}:{category}:0"))
            
        return message, keyboard
    
    
    def main_menu(call: CallbackQuery) -> None:
        ton_rate = round(fragment_api.ton_rate, 4)
        ton_balance = round(ton_api.get_balance(), 4)
        
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text="🔧 <b>Настройки FragmentAPI</b>\n\n" \
                 f"<b>Курс TON/USD:</b> <code>{ton_rate}</code>\n\n" \
                 f"<b>Баланс кошелька TON:</b> {ton_balance}",
            reply_markup=K() \
                .add(B("🔴 Выключить" if settings.data["enabled"] else "🟢 Включить", callback_data=TOGGLE_CBT)) \
                .add(B("👑 Настройки Premium", callback_data=f"{CATEGORY_CBT}:premium")) \
                .add(B("⭐ Настройки Stars", callback_data=f"{CATEGORY_CBT}:stars")) \
                .add(B("🔄️ Обновить все лоты", callback_data=UPDATE_ALL_LOTS))
                .add(B("◀️ Назад", callback_data=CBT.MAIN2))
        )
    
    
    def toggle_handler(call: CallbackQuery) -> None:
        settings.data["enabled"] = not settings.data["enabled"]
        settings.save()
        bot.answer_callback_query(call.id, "Состояние обновлено!")
        main_menu(call)
    
    
    def update_all_lots_handler(call: CallbackQuery) -> None:
        bot.answer_callback_query(call.id, "Процесс обновления запущен!")
        update_lots(vertex)
    
    
    def category_menu(call: CallbackQuery) -> None:
        category = call.data.split(":")[-1]
        default_comission = settings.data[category]["percent"]
        comission_text = f"Комиссия по умолчанию - {default_comission}%"
        
        if category == "stars":
            rate_message = f"{STARS_USD_PRICE} USD за 1 Stars"
        else:
            rate_message = "\n".join([f"{month} мес. - {round(price, 4)} USD" for month, price in PREMIUM_USD_PRICES.items()])
        
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"🔧 <b>Настройки категории {category}</b>\n\n{rate_message}\n\n{comission_text}",
            reply_markup=K() \
                .add(B(f"🔧 Лоты {category}", callback_data=f"{CATEGORY_LOTS_CBT}:{category}:0")) \
                .add(B("📉 Изменить комиссию по умолчанию", callback_data=f"{EDIT_DEFAULT_COMISSION_CBT}:{category}")) \
                .add(B("🔄️ Обновить лоты", callback_data=f"{UPDATE_CATEGORY_LOTS_CBT}:{category}")) \
                .add(B("◀️ Назад", callback_data=MAIN_CBT))
        )
    
    
    def update_category_lots(call: CallbackQuery) -> None:
        category = call.data.split(":")[-1]
        bot.answer_callback_query(call.id, "Процесс обновления запущен!")
        update_lots(vertex, only_one_category=category)
    
    
    def category_lots_handler(call: CallbackQuery) -> None:
        category, offset = call.data.split(":")[-2:]
        keyboard = get_lots_kb(category, int(offset))
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"🔧 <b>Лоты автовыполнения {category}</b>",
            reply_markup=keyboard
        )
    
    
    def select_lot(call: CallbackQuery) -> None:
        category, lot_id = call.data.split(":")[-2:]
        message, keyboard = get_lot_message(category, int(lot_id))
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=message,
            reply_markup=keyboard
        )
    
    
    def act_edit_lot_comission(call: CallbackQuery) -> None:
        category, lot_id = call.data.split(":")[-2:]
        result = bot.send_message(
            chat_id=call.message.chat.id,
            text="✏️ Введите новую комиссию для лота:",
            reply_markup=static_keyboards.CLEAR_STATE_BTN()
        )
        bot.answer_callback_query(call.id)
        tg.set_state(
            result.chat.id, result.id, call.from_user.id, EDIT_LOT_COMISSION_CBT, data={"lot_id": int(lot_id), "category": category}
        )
    
    
    def edit_lot_comission(message: Message) -> None:
        state = tg.get_state(message.chat.id, message.from_user.id)
        lot_id = state["data"]["lot_id"]
        category = state["data"]["category"]
        tg.clear_state(message.chat.id, message.from_user.id, True)
        
        try:
            comission = float(message.text.replace(",", "."))
        except ValueError:
            bot.send_message(message.chat.id, "❗ Введите число!")
            return

        if str(lot_id) not in settings.data[category]["lots_settings"]:
            settings.data[category]["lots_settings"][str(lot_id)] = {}
        
        settings.data[category]["lots_settings"][str(lot_id)]["comission"] = comission
        settings.save()
        
        bot.send_message(message.chat.id, "✅ Комиссия обновлена!")
        
    
    def reset_lot_comission(call: CallbackQuery) -> None:
        category, lot_id = call.data.split(":")[-2:]
        if lot_id in settings.data[category]["lots_settings"]:
            if "comission" in settings.data[category]["lots_settings"][str(lot_id)]:
                del settings.data[category]["lots_settings"][str(lot_id)]["comission"]
                settings.save()
        
        bot.answer_callback_query(call.id, "Комиссия сброшена!")
        select_lot(call)
    
    
    def act_edit_default_comission(call: CallbackQuery) -> None:
        category = call.data.split(":")[-1]
        result = bot.send_message(
            chat_id=call.message.chat.id,
            text="✏️ Введите новую комиссию по умолчанию:",
            reply_markup=static_keyboards.CLEAR_STATE_BTN()
        )
        bot.answer_callback_query(call.id)
        tg.set_state(
            result.chat.id, result.id, call.from_user.id, EDIT_DEFAULT_COMISSION_CBT, data={"category": category}
        )
    
    
    def edit_default_comission(message: Message) -> None:
        state = tg.get_state(message.chat.id, message.from_user.id)
        category = state["data"]["category"]
        tg.clear_state(message.chat.id, message.from_user.id, True)
        
        try:
            comission = float(message.text.replace(",", "."))
        except ValueError:
            bot.send_message(message.chat.id, "❗ Введите число!")
            return
        
        settings.data[category]["percent"] = comission
        settings.save()
        
        bot.send_message(message.chat.id, "✅ Комиссия обновлена!")
    
    
    tg.cbq_handler(main_menu, lambda c: c.data == MAIN_CBT)
    tg.cbq_handler(toggle_handler, lambda c: c.data == TOGGLE_CBT)
    tg.cbq_handler(update_all_lots_handler, lambda c: c.data == UPDATE_ALL_LOTS)
    tg.cbq_handler(category_menu, lambda c: c.data.startswith(f"{CATEGORY_CBT}:"))
    tg.cbq_handler(update_category_lots, lambda c: c.data.startswith(f"{UPDATE_CATEGORY_LOTS_CBT}:"))
    tg.cbq_handler(category_lots_handler, lambda c: c.data.startswith(f"{CATEGORY_LOTS_CBT}:"))
    tg.cbq_handler(select_lot, lambda c: c.data.startswith(f"{SELECT_LOT_CBT}:"))
    tg.cbq_handler(act_edit_lot_comission, lambda c: c.data.startswith(f"{EDIT_LOT_COMISSION_CBT}:"))
    tg.msg_handler(edit_lot_comission, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, EDIT_LOT_COMISSION_CBT))
    tg.cbq_handler(reset_lot_comission, lambda c: c.data.startswith(f"{RESET_LOT_COMISSION_CBT}:"))
    tg.cbq_handler(act_edit_default_comission, lambda c: c.data.startswith(f"{EDIT_DEFAULT_COMISSION_CBT}:"))
    tg.msg_handler(edit_default_comission, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, EDIT_DEFAULT_COMISSION_CBT))
    
    logger.info("Автовыполнение fragment активировано!")


BIND_TO_PRE_INIT = [main]
BIND_TO_NEW_ORDER = [order_handler]
BIND_TO_NEW_MESSAGE = [message_handler, command_handler]
BIND_TO_ORDER_STATUS_CHANGED = [order_status_changed_handler]