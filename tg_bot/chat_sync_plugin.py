from __future__ import annotations
from typing import TYPE_CHECKING

from telebot.apihelper import ApiTelegramException

import FunPayAPI.types
import tg_bot.bot
from FunPayAPI.common.exceptions import ImageUploadError, MessageNotDeliveredError
from FunPayAPI.common.enums import MessageTypes, OrderStatuses, SubCategoryTypes

if TYPE_CHECKING:
    from vertex import Vertex
from telebot.types import InlineKeyboardMarkup as K, InlineKeyboardButton as B, CallbackQuery, \
    ReplyKeyboardMarkup as RKM, KeyboardButton
from tg_bot import CBT, static_keyboards as skb, utils, keyboards
from locales.localizer import Localizer
from FunPayAPI.updater import events
from logging import getLogger
from threading import Thread, Lock
import telebot
import time
import json
import os
from urllib.parse import urlparse, parse_qs
from PIL import Image
import io

PLUGIN_FOLDER = f"storage/plugins/chat_sync/"

SPECIAL_SYMBOL = "⁢"
MIN_BOTS = 4
BOT_DELAY = 4
LOGGER_PREFIX = "[CHAT SYNC PLUGIN]"
logger = getLogger("FPV.chat_sync")

localizer = Localizer()
_ = localizer.translate

# CALLBACKS
MENU_CBT = "chat_sync"
ADD_SYNC_BOT = "sync_plugin.add_bot"
CBT_SWITCH = "sync_plugin.switch"
CBT_SWITCHERS = "sync_plugin.switchers"
DELETE_SYNC_BOT = "sync_plugin.delete_bot"
SETUP_SYNC_CHAT = "sync_plugin.setup_chat"
DELETE_SYNC_CHAT = "sync_plugin.delete_chat"
PLUGIN_NO_BUTTON = "sunc_plugin.no"
CBT_LOT_LABELS = "sync_plugin.lot_labels"
CBT_ADD_LABEL = "sync_plugin.add_label"
CBT_LABEL_INFO = "sync_plugin.label_info"
CBT_ADD_LOT = "sync_plugin.add_lot"
CBT_DEL_LOT = "sync_plugin.del_lot"
CBT_DEL_LABEL = "sync_plugin.del_label"
ADD_LABEL_STATE = "sync_plugin.state.add_label"
ADD_LOT_STATE = "sync_plugin.state.add_lot"


# KEYBOARDS
def plugin_settings_kb(cs: ChatSync, offset: int) -> K:
    kb = K()
    if cs.ready:
        kb.add(B("🔧 Настройки", callback_data=f"{CBT_SWITCHERS}:{offset}"))
    for index, bot in enumerate(cs.bots):
        try:
            if not (name := getattr(bot, "bot_username", None)):
                name = bot.get_me().username
                setattr(bot, "bot_username", name)
            name = f"@{name}"
        except:
            name = f"⚠️ {bot.token}"
        kb.row(B(name, url=f"https://t.me/{name.lstrip('@')}"),
               B("🗑️", callback_data=f"{DELETE_SYNC_BOT}:{index}:{offset}"))
    kb.add(B("➕ Добавить Telegram бота", callback_data=f"{ADD_SYNC_BOT}:{offset}"))
    kb.add(B("🏷️ Метки лотов", callback_data=f"{CBT_LOT_LABELS}:{offset}"))
    kb.add(B(_("gl_back"), callback_data=CBT.MAIN2))
    return kb


def switchers_kb(cs: ChatSync, offset: int) -> K:
    kb = K()
    kb.add(B(("🟢" if cs.settings["watermark_is_hidden"] else "🔴") + " Скрывать вотермарку",
             callback_data=f"{CBT_SWITCH}:watermark_is_hidden:{offset}"))
    kb.add(B(("🟢" if cs.settings["image_name"] else "🔴") + " Показывать имя изображения",
             callback_data=f"{CBT_SWITCH}:image_name:{offset}"))
    kb.add(B(("🟢" if cs.settings["mono"] else "🔴") + " Моно шрифт",
             callback_data=f"{CBT_SWITCH}:mono:{offset}"))
    kb.add(B(("🟢" if cs.settings["edit_topic"] else "🔴") + " Изменять название и иконку темы",
             callback_data=f"{CBT_SWITCH}:edit_topic:{offset}"))
    kb.add(B(("🟢" if cs.settings["buyer_viewing"] else "🔴") + " Покупатель смотрит",
             callback_data=f"{CBT_SWITCH}:buyer_viewing:{offset}"))
    kb.add(B(("🟢" if cs.settings["templates"] else "🔴") + " Заготовки ответов",
             callback_data=f"{CBT_SWITCH}:templates:{offset}"))
    kb.add(B(_("gl_back"), callback_data=f"{MENU_CBT}:{offset}"))
    return kb


def templates_kb(cs: ChatSync) -> RKM | telebot.types.ReplyKeyboardRemove:
    if not cs.settings["templates"]:
        return telebot.types.ReplyKeyboardRemove()
    btns = [KeyboardButton(f"{SPECIAL_SYMBOL}{i}){SPECIAL_SYMBOL} {tpl}") for i, tpl
            in enumerate(cs.vertex.telegram.answer_templates, start=1)]
    markup = RKM(resize_keyboard=True, row_width=1)
    markup.add(*btns)
    return markup


def lot_labels_kb(cs: ChatSync, offset: int) -> K:
    kb = K()
    for label_id, label_data in (cs.settings or {}).get("lot_labels", {}).items():
        emoji = label_data["emoji"]
        lot_count = len(label_data["lots"])
        kb.add(B(f"{emoji} ({lot_count} лот(ов))", callback_data=f"{CBT_LABEL_INFO}:{label_id}:{offset}"))
    kb.add(B("➕ Добавить метку", callback_data=f"{CBT_ADD_LABEL}:{offset}"))
    kb.add(B(_("gl_back"), callback_data=f"{MENU_CBT}:{offset}"))
    return kb


def label_info_kb(label_id: str, label_data: dict, offset: int) -> K:
    kb = K()
    for lot_id in label_data["lots"]:
        kb.add(B(f"🗑️ {lot_id}", callback_data=f"{CBT_DEL_LOT}:{label_id}:{lot_id}:{offset}"))
    kb.add(B("➕ Добавить лот", callback_data=f"{CBT_ADD_LOT}:{label_id}:{offset}"))
    kb.add(B("🗑️ Удалить метку", callback_data=f"{CBT_DEL_LABEL}:{label_id}:{offset}"))
    kb.add(B(_("gl_back"), callback_data=f"{CBT_LOT_LABELS}:{offset}"))
    return kb


def back_keyboard(offset: int) -> K:
    return K().add(B(_("gl_back"), callback_data=f"{MENU_CBT}:{offset}"))


def setup_chat_keyboard(category_id: str) -> K:
    return K().row(B(_("gl_yes"), callback_data=SETUP_SYNC_CHAT + f":{category_id or 0}"),
                   B(_("gl_no"), callback_data=PLUGIN_NO_BUTTON))


def delete_chat_keyboard() -> K:
    return K().row(B(_("gl_yes"), callback_data=DELETE_SYNC_CHAT),
                   B(_("gl_no"), callback_data=PLUGIN_NO_BUTTON))


class ChatSync:
    def __init__(self, vtx: Vertex):
        assert vtx.telegram is not None, "Telegram module is not enabled in Vertex."
        assert vtx.telegram.bot is not None, "Telegram module is not enabled in Vertex."
        
        self.vertex = vtx
        self.settings: dict | None = None
        self.threads: dict | None = None
        self.chats: dict | None = None
        """str(фп айди чата): айди темы"""
        self.__reversed_threads: dict | None = None
        """айди темы: str(фп айди чата)"""
        self.photos_mess: dict[int | str, list[telebot.types.Message]] = {}
        self.bots: list[telebot.TeleBot] = []
        self.current_bot: telebot.TeleBot | None = None
        self.initialized = False  # Боты, настройки и топики загружены без ошибок.
        self.ready = False  # Все условия для начала работы соблюдены (привязан чат, ботов 4 или больше).
        self.tg = vtx.telegram
        self.tgbot = vtx.telegram.bot
        self.notification_last_stack_id = ""
        self.attributation_last_stack_id = ""
        self.sync_chats_running = False
        self.full_history_running = False
        self.init_chat_synced = False
        # id чата - время последнего сообщения
        self.chats_time = {}

        # {ID темы: (id эмодзи топика, заголовок топика)}
        self.threads_info = {}

        # Сценарий C: блокировка для предотвращения гонки при создании топиков
        self._topics_lock = Lock()
        self._creating_topics: set = set()

    def threads_pop(self, fp_chat_id: int | str):
        thread_id = self.threads.pop(str(fp_chat_id), None)
        self.__reversed_threads.pop(thread_id, None)

    def new_thread(self, fp_chat_id: int | str, thread_id: int | str):
        self.threads[str(fp_chat_id)] = int(thread_id)
        self.__reversed_threads[int(thread_id)] = str(fp_chat_id)

    def load_settings(self):
        """
        Загружает настройки плагина.
        """
        self.settings = {"watermark_is_hidden": False,
                         "image_name": True,
                         "mono": False,
                         "buyer_viewing": True,
                         "edit_topic": True,
                         "templates": False,
                         "chat_categories": {},
                         "lot_labels": {}}
        if not os.path.exists(os.path.join(PLUGIN_FOLDER, "settings.json")):
            logger.warning(f"{LOGGER_PREFIX} Файл с настройками не найден.")
        else:
            with open(os.path.join(PLUGIN_FOLDER, "settings.json"), "r", encoding="utf-8") as f:
                self.settings.update(json.loads(f.read()))
            logger.info(f"{LOGGER_PREFIX} Загрузил настройки.")

    def load_threads(self):
        """
        Загружает список Telegram-топиков.
        """
        if not os.path.exists(os.path.join(PLUGIN_FOLDER, "threads.json")):
            logger.warning(f"{LOGGER_PREFIX} Файл с данными о Telegram топиках не найден.")
            self.threads = {}
            self.__reversed_threads = {}
        else:
            with open(os.path.join(PLUGIN_FOLDER, "threads.json"), "r", encoding="utf-8") as f:
                self.threads = json.loads(f.read())
                self.__reversed_threads = {v: k for k, v in self.threads.items()}
            logger.info(f"{LOGGER_PREFIX} Загрузил данные о Telegram топиках.")

    def load_bots(self):
        """
        Загружает и инициализирует Telegram ботов.
        """
        if not os.path.exists(os.path.join(PLUGIN_FOLDER, "bots.json")):
            logger.warning(f"{LOGGER_PREFIX} Файл с токенами Telegram-ботов не найден.")
            self.bots = []
            return

        with open(os.path.join(PLUGIN_FOLDER, "bots.json"), "r", encoding="utf-8") as f:
            tokens = json.loads(f.read())

        bots = []
        for num, i in enumerate(tokens):
            bot = telebot.TeleBot(i, parse_mode="HTML", allow_sending_without_reply=True)
            try:
                data = bot.get_me()
                setattr(bot, "bot_username", data.username)
                logger.info(f"{LOGGER_PREFIX} Бот @{data.username} инициализирован.")
                bots.append(bot)
            except:
                logger.error(
                    f"{LOGGER_PREFIX} Произошла ошибка при инициализации Telegram бота с токеном $YELLOW{i}$RESET.")
                logger.debug("TRACEBACK", exc_info=True)
                continue
            try:
                # set_my_name есть только в pyTelegramBotAPI >= 4.12 (у нас 4.8.0 — метода нет).
                # Это лишь косметика (единое имя ботов-мостиков) и на синхронизацию чатов не влияет,
                # поэтому просто пропускаем, если метод недоступен — без спама ошибками в логе.
                if hasattr(bot, "set_my_name") and data.full_name != SPECIAL_SYMBOL:
                    bot.set_my_name(SPECIAL_SYMBOL)
                    time.sleep(0.5)
            except:
                logger.warning(
                    f"{LOGGER_PREFIX} Произошла ошибка при изменении Telegram бота $YELLOW{data.username}$RESET.")
                logger.debug("TRACEBACK", exc_info=True)

        logger.info(f"{LOGGER_PREFIX} Инициализация ботов завершена. Ботов инициализировано: $YELLOW{len(bots)}$RESET.")
        self.bots = bots
        self.current_bot = self.bots[0] if self.bots else None

    def load_chats(self):
        """
        Загружает список чатов с последним временем сообщения.
        """
        if not os.path.exists(os.path.join(PLUGIN_FOLDER, "chats.json")):
            logger.warning(f"{LOGGER_PREFIX} Файл с данными о чатах не найден.")
            self.chats = {}
        else:
            with open(os.path.join(PLUGIN_FOLDER, "chats.json"), "r", encoding="utf-8") as f:
                self.chats = json.loads(f.read())
            logger.info(f"{LOGGER_PREFIX} Загрузил данные о чатах.")

    def save_threads(self):
        """
        Сохраняет Telegram-топики.
        """
        if not os.path.exists(PLUGIN_FOLDER):
            os.makedirs(PLUGIN_FOLDER)
        with open(os.path.join(PLUGIN_FOLDER, "threads.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(self.threads))

    def save_settings(self):
        """
        Сохраняет настройки.
        """
        if not os.path.exists(PLUGIN_FOLDER):
            os.makedirs(PLUGIN_FOLDER)
        with open(os.path.join(PLUGIN_FOLDER, "settings.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(self.settings))

    def save_bots(self):
        """
        Сохраняет токены ботов.
        """
        if not os.path.exists(PLUGIN_FOLDER):
            os.makedirs(PLUGIN_FOLDER)
        with open(os.path.join(PLUGIN_FOLDER, "bots.json"), "w", encoding="utf-8") as f:
            data = [i.token for i in self.bots]
            f.write(json.dumps(data, ensure_ascii=False))

    def save_chats(self):
        """
        Сохраняет список чатов с последним временем сообщения.
        """
        if not os.path.exists(PLUGIN_FOLDER):
            os.makedirs(PLUGIN_FOLDER)
        with open(os.path.join(PLUGIN_FOLDER, "chats.json"), "w", encoding="utf-8") as f:
            f.write(json.dumps(self.chats))

    def get_lot_emoji(self, lot_id: str | None) -> str:
        """Возвращает эмодзи-метку для лота или 🟠 если лот не привязан ни к одной метке."""
        if lot_id:
            for label_data in (self.settings or {}).get("lot_labels", {}).values():
                if lot_id in label_data["lots"]:
                    return label_data["emoji"]
        return "🟠"

    @staticmethod
    def parse_lot_id_from_url(url: str) -> str | None:
        """Извлекает ID лота из ссылки FunPay."""
        try:
            params = parse_qs(urlparse(url).query)
            result = params.get("offer") or params.get("id")
            return result[0] if result else None
        except Exception:
            return None

    def swap_curr_bot(self):
        """
        Переключает текущего бота на следующего.
        """
        if not self.current_bot and not self.bots:
            return
        try:
            self.current_bot = self.bots[self.bots.index(self.current_bot) + 1]
        except IndexError:
            self.current_bot = self.bots[0]

    def is_outgoing_message(self, m: telebot.types.Message) -> bool:
        if m.chat.id in self.settings["chat_categories"].values() and \
                m.reply_to_message and m.reply_to_message.forum_topic_created:
            if m.entities:
                for i in m.entities:
                    if i.type == "bot_command" and i.offset == 0:
                        return False
            return True
        return False

    def is_template_message(self, m: telebot.types.Message) -> bool:
        if m.chat.id in self.settings["chat_categories"].values() \
                and m.reply_to_message and m.reply_to_message.is_topic_message \
                and m.reply_to_message.from_user.is_bot \
                and m.reply_to_message.from_user.first_name == SPECIAL_SYMBOL \
                and m.text \
                and m.text.startswith(SPECIAL_SYMBOL):
            # todo проверка, что автор в self.bots?
            # todo проверка, что сообщение начинается с f"{SPECIAL_SYMBOL}ЧИСЛО){SPECIAL_SYMBOL} "
            return True
        return False

    def is_error_message(self, m: telebot.types.Message):
        if m.chat.id in self.settings["chat_categories"].values() \
                and m.reply_to_message and m.message_thread_id in self.__reversed_threads \
                and not m.reply_to_message.forum_topic_created:
            return True
        return False

    def new_synced_chat(self, chat_id: int, chat_name: str, category_id: int | None = None,
                        lot_id: str | None = None) -> bool:
        try:
            tg_chat_id = self.settings["chat_categories"].get(str(category_id)) or self.settings["chat_categories"]["default"]

            print(category_id, tg_chat_id)
            assert tg_chat_id, "Группа для синхронизации не привязана."

            emoji_prefix = self.get_lot_emoji(lot_id)
            topic = self.current_bot.create_forum_topic(tg_chat_id, f"{emoji_prefix} {chat_name} ({chat_id})",
                                                        icon_custom_emoji_id="5417915203100613993")
            self.swap_curr_bot()
            self.new_thread(chat_id, topic.message_thread_id)
            self.save_threads()
            self.chats[str(chat_id)] = tg_chat_id
            self.save_chats()
            logger.info(
                f"{LOGGER_PREFIX} FunPay чат $YELLOW{chat_name} (CID: {chat_id})$RESET связан с Telegram темой $YELLOW{topic.message_thread_id}$RESET.")
            try:
                text = f"<a href='https://funpay.com/chat/?node={chat_id}'>{chat_name}</a>\n\n" \
                       f"<a href='https://funpay.com/orders/trade?buyer={chat_name}'>Продажи</a> | " \
                       f"<a href='https://funpay.com/orders/?seller={chat_name}'>Покупки</a>"
                self.current_bot.send_message(tg_chat_id, text, message_thread_id=topic.message_thread_id,
                                              reply_markup=templates_kb(self))
                self.swap_curr_bot()
            except:
                logger.error(f"{LOGGER_PREFIX} Произошла ошибка при отправке первого сообщения при создании топика.")
                logger.debug("TRACEBACK", exc_info=True)

            return True
        except:
            logger.error(f"{LOGGER_PREFIX} Произошла ошибка при связывании FunPay чата с Telegram темой.")
            logger.debug("TRACEBACK", exc_info=True)
            return False

    # HANDLERS
    # pre init
    def load(self):
        try:
            d = {"ru": "\n\nБот плагина #chat_sync №{}",
                 "eng": "\n\nBot of plugin #chat_sync №{}"}
            for k, v in localizer.languages.items():
                setattr(v, "chat_sync_bot_num", d[k])
            self.load_settings()
            self.load_threads()
            self.load_bots()
            self.load_chats()
        except:
            logger.error(f"{LOGGER_PREFIX} Произошла ошибка при инициализации плагина.")
            logger.debug("TRACEBACK", exc_info=True)
            return
        logger.info(f"{LOGGER_PREFIX} Плагин инициализирован.")
        self.initialized = True

        if "default" in self.settings["chat_categories"] and len(self.bots) >= MIN_BOTS and not self.vertex.old_mode_enabled:
            self.ready = True

    def setup_event_attributes(self, v: Vertex, e: events.NewMessageEvent):
        if e.stack.id() == self.attributation_last_stack_id:
            return
        self.attributation_last_stack_id = e.stack.id()
        for event in e.stack.get_stack():
            if event.message.text and event.message.text.startswith(SPECIAL_SYMBOL):
                event.message.text = event.message.text.replace(SPECIAL_SYMBOL, "")
                if event.message.author_id == v.account.id:
                    setattr(event, "sync_ignore", True)

    def replace_handler(self):
        if not self.initialized:
            return
        for index, handler in enumerate(self.vertex.new_message_handlers):
            if handler.__name__ == "send_new_msg_notification_handler":
                break
        self.vertex.new_message_handlers.insert(index, self.ingoing_message_handler)
        self.vertex.new_message_handlers.insert(0, self.setup_event_attributes)
        self.vertex.new_order_handlers.insert(0, self.new_order_handler)
        # self.vertex.init_message_handlers.append(self.sync_chat_on_start_handler)

    def bind_tg_handlers(self):
        if not self.initialized:
            return
        self.tg.cbq_handler(self.open_switchers_menu, lambda c: c.data.startswith(CBT_SWITCHERS))
        self.tg.cbq_handler(self.switch, lambda c: c.data.startswith(CBT_SWITCH))
        self.tg.cbq_handler(self.open_settings_menu, lambda c: c.data.startswith(f"{MENU_CBT}:"))
        self.tg.cbq_handler(self.act_add_sync_bot, lambda c: c.data.startswith(ADD_SYNC_BOT))
        self.tg.cbq_handler(self.delete_sync_bot, lambda c: c.data.startswith(DELETE_SYNC_BOT))
        self.tg.cbq_handler(self.confirm_setup_sync_chat, lambda c: c.data.startswith(f"{SETUP_SYNC_CHAT}:"))
        self.tg.cbq_handler(self.confirm_delete_sync_chat, lambda c: c.data == DELETE_SYNC_CHAT)
        self.tg.cbq_handler(self.no, lambda c: c.data == PLUGIN_NO_BUTTON)
        self.tg.msg_handler(self.add_sync_bot,
                            func=lambda m: self.tg.check_state(m.chat.id, m.from_user.id, ADD_SYNC_BOT))
        self.tg.cbq_handler(self.open_lot_labels_menu, lambda c: c.data.startswith(f"{CBT_LOT_LABELS}:"))
        self.tg.cbq_handler(self.act_add_label, lambda c: c.data.startswith(f"{CBT_ADD_LABEL}:"))
        self.tg.cbq_handler(self.open_label_info, lambda c: c.data.startswith(f"{CBT_LABEL_INFO}:"))
        self.tg.cbq_handler(self.act_add_lot, lambda c: c.data.startswith(f"{CBT_ADD_LOT}:"))
        self.tg.cbq_handler(self.del_lot, lambda c: c.data.startswith(f"{CBT_DEL_LOT}:"))
        self.tg.cbq_handler(self.del_label, lambda c: c.data.startswith(f"{CBT_DEL_LABEL}:"))
        self.tg.msg_handler(self.add_label,
                            func=lambda m: self.tg.check_state(m.chat.id, m.from_user.id, ADD_LABEL_STATE))
        self.tg.msg_handler(self.add_lot,
                            func=lambda m: self.tg.check_state(m.chat.id, m.from_user.id, ADD_LOT_STATE))
        self.tg.msg_handler(self.send_funpay_image, content_types=["photo", "document"],
                            func=lambda m: self.is_outgoing_message(m))
        self.tg.msg_handler(self.send_funpay_sticker, content_types=["sticker"],
                            func=lambda m: self.is_outgoing_message(m))
        self.tg.msg_handler(self.send_message, func=lambda m: self.is_outgoing_message(m))
        self.tg.msg_handler(self.send_template, func=lambda m: self.is_template_message(m))
        self.tg.msg_handler(self.send_message_error, content_types=["photo", "document", "sticker", "text"],
                            func=lambda m: self.is_error_message(m))
        self.tg.msg_handler(self.setup_sync_chat, commands=["setup_sync_chat"])
        self.tg.msg_handler(self.delete_sync_chat, commands=["delete_sync_chat"])
        self.tg.msg_handler(self.sync_chats, commands=["sync_chats"])
        self.tg.msg_handler(self.watch_handler, commands=["watch"])
        self.tg.msg_handler(self.w_handler, commands=["w"])
        self.tg.msg_handler(self.history_handler, commands=["history"])
        self.tg.msg_handler(self.full_history_handler, commands=["full_history"])
        self.tg.msg_handler(self.templates_handler, commands=["templates"])

        self.vertex.add_telegram_commands("chat_sync", [
            ("setup_sync_chat", "Активировать группу для синхронизации", True),
            ("delete_sync_chat", "Деактивировать группу для синхронизации", True),
            ("sync_chats", "Ручная синхронизация чатов", True),
            ("watch", "Что сейчас смотрит пользователь?", True),
            ("w", "Что сейчас смотрит покупатель?", True),
            ("history", "Последние 25 сообщений чата", True),
            ("full_history", "Полная история чата", True),
            ("templates", "Заготовки ответов", True)
        ])

    def edit_icon_and_topic_name(self, v: Vertex, e: events.NewMessageEvent, chat_id, chat_name, thread_id):
        try:
            str4topic = ""
            if not e.message.badge and not \
                    (e.message.type in (MessageTypes.REFUND, MessageTypes.ORDER_PURCHASED, MessageTypes.ORDER_CONFIRMED,
                                        MessageTypes.ORDER_REOPENED, MessageTypes.REFUND_BY_ADMIN,
                                        MessageTypes.ORDER_CONFIRMED_BY_ADMIN, MessageTypes.PARTIAL_REFUND) and
                     not e.message.author_id == v.account.id):
                return
            if e.message.author_id == 500 and e.message.chat_name != e.message.author:
                return
            
            tg_chat_id = self.chats.get(str(chat_id)) or self.settings["chat_categories"].get("default")
            sales = []
            start_from = None
            while True:
                start_from, sales_temp = v.account.get_sells(buyer=chat_name, start_from=start_from)
                sales.extend(sales_temp)
                if start_from is None:
                    break
                time.sleep(1)
            paid = 0
            refunded = 0
            closed = 0
            paid_sum = {}
            refunded_sum = {}
            closed_sum = {}
            for sale in sales:
                if sale.status == OrderStatuses.REFUNDED:
                    refunded += 1
                    refunded_sum[sale.currency] = refunded_sum.get(sale.currency, 0) + sale.price
                elif sale.status == OrderStatuses.PAID:
                    paid += 1
                    paid_sum[sale.currency] = paid_sum.get(sale.currency, 0) + sale.price
                elif sale.status == OrderStatuses.CLOSED:
                    closed += 1
                    closed_sum[sale.currency] = closed_sum.get(sale.currency, 0) + sale.price
            paid_sum = ", ".join(sorted([f"{round(v, 2)}{k}" for k, v in paid_sum.items()], key=lambda x: x[-1]))
            refunded_sum = ", ".join(
                sorted([f"{round(v, 2)}{k}" for k, v in refunded_sum.items()], key=lambda x: x[-1]))
            closed_sum = ", ".join(sorted([f"{round(v, 2)}{k}" for k, v in closed_sum.items()], key=lambda x: x[-1]))

            if e.message.badge and e.message.chat_name == e.message.author:
                icon_custom_emoji_id = "5377494501373780436"
            elif (
                    e.message.type == MessageTypes.ORDER_REOPENED or (
                    e.message.badge and any(
                [arb in e.message.text.lower() for arb in ("арбитраж", "арбітраж", "arbitration")]))) and paid:
                icon_custom_emoji_id = "5377438129928020693"
            elif chat_name in v.blacklist:
                icon_custom_emoji_id = "5238234236955148254"
            elif e.message.badge:
                return
            elif paid:
                icon_custom_emoji_id = "5431492767249342908"
            elif closed >= 50:
                icon_custom_emoji_id = "5357107601584693888"
            elif closed >= 10:
                icon_custom_emoji_id = "5309958691854754293"
            elif closed:
                icon_custom_emoji_id = "5350452584119279096"
            elif refunded:
                icon_custom_emoji_id = "5312424913615723286"
            else:
                icon_custom_emoji_id = "5417915203100613993"
            if paid or closed or refunded:
                str4topic = f"{paid}|{closed}|{refunded}👤{chat_name} ({chat_id})"
            elif e.message.badge is not None:
                str4topic = f"{chat_name} ({chat_id})"
            else:
                return
            if self.threads_info.get(thread_id) == (icon_custom_emoji_id, str4topic):
                return
            self.current_bot.edit_forum_topic(name=str4topic,
                                              chat_id=tg_chat_id, message_thread_id=thread_id,
                                              icon_custom_emoji_id=icon_custom_emoji_id)
            logger.debug(f"{LOGGER_PREFIX} Изменение иконки/названия чата {thread_id} на {str4topic} успешно.")
            self.threads_info[thread_id] = (icon_custom_emoji_id, str4topic)
            self.swap_curr_bot()
            if e.message.author_id == 0:
                txt4tg = f"Статистика по пользователю <b>{chat_name}</b>\n\n" \
                         f"<b>🛒 Оплачен:</b> <code>{paid}</code> {'(<code>' + paid_sum + '</code>)' if paid_sum else ''}\n" \
                         f"<b>🏁 Закрыт:</b> <code>{closed}</code> {'(<code>' + closed_sum + '</code>)' if closed_sum else ''}\n" \
                         f"<b>🔙 Возврат:</b> <code>{refunded}</code> {'(<code>' + refunded_sum + '</code>)' if refunded_sum else ''}"
                self.current_bot.send_message(tg_chat_id, txt4tg, message_thread_id=thread_id,
                                              reply_markup=templates_kb(self))
                self.swap_curr_bot()
        except Exception as exc:
            logger.error(
                f"{LOGGER_PREFIX} Произошла ошибка при изменении иконки/названия чата {thread_id} на {str4topic}")
            logger.debug("TRACEBACK", exc_info=True)
            if isinstance(exc, telebot.apihelper.ApiTelegramException) and exc.result.status_code == 400 and \
                    "message thread not found" in str(exc):
                self.threads_pop(chat_id)
                self.save_threads()

    def _send_chat_history(self, v: Vertex, chat_id: int | str, chat_info, chat_name: str,
                           exclude_id: int | None = None, limit: int = 5):
        """Отправляет последние `limit` сообщений из истории чата в топик при его создании."""
        if not chat_info or not chat_info.messages:
            return
        thread_id = self.threads.get(str(chat_id))
        tg_chat_id = self.chats.get(str(chat_id)) or self.settings["chat_categories"].get("default")
        if not thread_id or not tg_chat_id:
            return

        history = [m for m in chat_info.messages if m.id != exclude_id][-limit:]
        if not history:
            return

        text = ""
        last_author_id = -1
        last_by_bot = False
        last_badge = None

        for msg in history:
            message_text = str(msg)
            if msg.author_id == last_author_id and msg.by_bot == last_by_bot \
                    and msg.badge == last_badge and text:
                author = ""
            elif msg.author_id == v.account.id:
                author = f"<i><b>🤖 FPV:</b></i> " if msg.by_bot else f"<i><b>🫵 {_('you')}:</b></i> "
                if msg.badge == "автоответ":
                    author = f"<i><b>🗳️ {_('you')} ({msg.badge}):</b></i> "
            elif msg.author_id == 0:
                author = f"<i><b>🔵 {msg.author}: </b></i>"
            elif msg.badge:
                author = f"<i><b>🆘 {msg.author} ({msg.badge}): </b></i>"
            elif msg.author == chat_name:
                author = f"<i><b>👤 {msg.author}: </b></i>"
                if msg.author in self.vertex.blacklist:
                    author = f"<i><b>🚷 {msg.author}: </b></i>"
                elif msg.by_bot:
                    author = f"<i><b>🐺 {msg.author}: </b></i>"
            else:
                author = f"<i><b>🆘 {msg.author} {_('support')}: </b></i>"

            if not msg.text:
                msg_text = f"<a href=\"{message_text}\">{_('photo')}</a>"
            elif msg.author_id == 0:
                msg_text = f"<b><i>{utils.escape(message_text)}</i></b>"
            else:
                hidden_wm = False
                if msg.author_id == v.account.id and msg.by_bot and \
                        (wm := v.MAIN_CFG["Other"].get("watermark", "")) and \
                        self.settings.get("watermark_is_hidden") and \
                        message_text.startswith(f"{wm}\n"):
                    msg_text = message_text.replace(wm, "", 1)
                    hidden_wm = True
                else:
                    msg_text = message_text
                msg_text = utils.escape(msg_text)
                msg_text = f"<code>{msg_text}</code>" if self.settings["mono"] else msg_text
                msg_text = f"<tg-spoiler>{wm}</tg-spoiler>{msg_text}" if hidden_wm else msg_text
                if msg.author_id == v.account.id and msg.badge == "автоответ":
                    msg_text = "*Скрытое сообщение*"

            text += f"{author}{msg_text}\n\n"
            last_author_id = msg.author_id
            last_by_bot = msg.by_bot
            last_badge = msg.badge

            if not msg.text:
                try:
                    text = f"<a href=\"{message_text}\">{SPECIAL_SYMBOL}</a>" + text
                    self.current_bot.send_message(tg_chat_id, text.rstrip(), message_thread_id=thread_id,
                                                  reply_markup=templates_kb(self))
                    self.swap_curr_bot()
                    text = ""
                except Exception:
                    logger.error(f"{LOGGER_PREFIX} Ошибка при отправке истории чата в новый топик.")
                    logger.debug("TRACEBACK", exc_info=True)

        if text:
            try:
                self.current_bot.send_message(tg_chat_id, text.rstrip(), message_thread_id=thread_id,
                                              reply_markup=templates_kb(self))
                self.swap_curr_bot()
            except Exception:
                logger.error(f"{LOGGER_PREFIX} Ошибка при отправке истории чата в новый топик.")
                logger.debug("TRACEBACK", exc_info=True)

    # new message
    def ingoing_message(self, v: Vertex, e: events.NewMessageEvent):
        chat_id, chat_name = e.message.chat_id, e.message.chat_name

        if str(chat_id) not in self.threads or str(chat_id) not in self.chats:
            # Сценарий C: атомарно проверяем и помечаем чат как "создаётся"
            already_handled = True
            with self._topics_lock:
                already_handled = str(chat_id) in self._creating_topics or \
                                  (str(chat_id) in self.threads and str(chat_id) in self.chats)
                if not already_handled:
                    self._creating_topics.add(str(chat_id))

            if not already_handled:
                try:
                    category_id = None
                    lot_id = None
                    chat_info = v.account.get_chat(chat_id)
                    if chat_info and chat_info.looking_link:
                        lot_id = chat_info.looking_link.split("=")[-1]
                        # Полный профиль (тяжёлый запрос) тянем, только если TG-профиль старше
                        # 10 минут: новый чат приходит ровно в моменты всплеска активности
                        # (заказ + сообщения + поднятия), и лишний запрос ловил 429. Для выбора
                        # категории темы слегка устаревший список лотов безвреден.
                        import datetime as _dt
                        last = getattr(v, "last_telegram_lots_update", None)
                        if not last or (_dt.datetime.now() - last).total_seconds() > 600:
                            v.update_lots_and_categories()
                        for subcat, lots in v.tg_profile.get_sorted_lots(2).items():
                            if lot_id in [str(lot) for lot in lots]:
                                category_id = subcat.category.id
                                break

                    if not self.new_synced_chat(chat_id, chat_name, category_id, lot_id):
                        return
                    # Отправляем 5 последних сообщений истории; само триггерное сообщение
                    # придёт через events_list ниже, поэтому исключаем его по id.
                    self._send_chat_history(v, chat_id, chat_info, chat_name, exclude_id=e.message.id)
                finally:
                    with self._topics_lock:
                        self._creating_topics.discard(str(chat_id))

        events_list = [e for e in e.stack.get_stack() if not hasattr(e, "sync_ignore")]
        if not events_list:
            return
        tags = " " + " ".join([f"<a href='tg://user?id={i}'>{SPECIAL_SYMBOL}</a>" for i in self.tg.authorized_users])
        # Тему мог создавать ПАРАЛЛЕЛЬНЫЙ поток (два сообщения нового чата почти одновременно):
        # дожидаемся результата, иначе KeyError ронял поток и сообщение терялось для топика.
        if str(chat_id) not in self.threads:
            waited = 0.0
            while waited < 30:
                with self._topics_lock:
                    creating = str(chat_id) in self._creating_topics
                if str(chat_id) in self.threads or not creating:
                    break
                time.sleep(0.5)
                waited += 0.5
        thread_id = self.threads.get(str(chat_id))
        if thread_id is None:
            logger.warning(f"{LOGGER_PREFIX} Тема для чата {chat_id} ({chat_name}) не создалась — "
                           "сообщение не ушло в топик (история чата доедет при создании темы).")
            return
        text = ""
        last_message_author_id = -1
        last_by_bot = False
        last_badge = None
        to_tag = False
        tg_chat_id = self.chats.get(str(chat_id)) or self.settings["chat_categories"].get("default")
        for i in events_list:
            if self.settings["edit_topic"]:
                Thread(target=self.edit_icon_and_topic_name, args=(v, i, chat_id, chat_name, thread_id),
                       daemon=True).start()
            if self.settings["buyer_viewing"] and (
                    time.time() - self.chats_time.get(i.message.chat_id, 0)) > 24 * 3600:
                looking_text = ""
                looking_link = ""
                try:
                    chat = self.vertex.account.get_chat(chat_id)
                    looking_text = chat.looking_text
                    looking_link = chat.looking_link
                except Exception as exc:
                    logger.error(
                        f"{LOGGER_PREFIX} Произошла ошибка при получении данных чата $YELLOW{e.message.chat_name} (CID: {chat_id})$RESET.")
                    logger.debug("TRACEBACK", exc_info=True)
                if looking_text and looking_link:
                    text += f"<b><i>Смотрит: </i></b> <a href=\"{looking_link}\">{utils.escape(looking_text)}</a>\n\n"
            self.chats_time[i.message.chat_id] = time.time()
            message_text = str(i.message)
            if not any([v.bl_cmd_notification_enabled and i.message.author in v.blacklist,
                        (command := message_text.strip().lower()) not in v.AR_CFG]):
                if v.AR_CFG[command].getboolean("telegramNotification"):
                    to_tag = True
            if i.message.author_id == last_message_author_id and i.message.by_bot == last_by_bot \
                    and i.message.badge == last_badge and text != "":
                author = ""
            elif i.message.author_id == v.account.id:
                author = f"<i><b>🤖 FPV:</b></i> " if i.message.by_bot else f"<i><b>🫵 {_('you')}:</b></i> "
                if i.message.badge == "автоответ":
                    author = f"<i><b>🗳️ {_('you')} ({i.message.badge}):</b></i> "
            elif i.message.author_id == 0:
                author = f"<i><b>🔵 {i.message.author}: </b></i>"
            elif i.message.badge:
                author = f"<i><b>🆘 {i.message.author} ({i.message.badge}): </b></i>"
            elif i.message.author == i.message.chat_name:
                author = f"<i><b>👤 {i.message.author}: </b></i>"
                if i.message.author in self.vertex.blacklist:
                    author = f"<i><b>🚷 {i.message.author}: </b></i>"
                elif i.message.by_bot:
                    author = f"<i><b>🐺 {i.message.author}: </b></i>"
            else:
                author = f"<i><b>🆘 {i.message.author} {_('support')}: </b></i>"

            if not i.message.text:
                # img_name = self.settings.get('image_name') and \
                #            not (i.message.author_id == v.account.id and i.message.by_bot) and \
                #            i.message.image_link
                img_name = None
                msg_text = f"<a href=\"{message_text}\">{img_name or _('photo')}</a>"
            elif i.message.author_id == 0:
                msg_text = f"<b><i>{utils.escape(message_text)}</i></b>"
            else:
                hidden_wm = False
                if i.message.author_id == v.account.id and i.message.by_bot and \
                        (wm := v.MAIN_CFG["Other"].get("watermark", "")) and \
                        self.settings.get("watermark_is_hidden") and \
                        message_text.startswith(f"{wm}\n"):
                    msg_text = message_text.replace(wm, "", 1)
                    hidden_wm = True
                else:
                    msg_text = message_text
                msg_text = utils.escape(msg_text)
                msg_text = f"<code>{msg_text}</code>" if self.settings["mono"] else msg_text
                msg_text = f"<tg-spoiler>{wm}</tg-spoiler>{msg_text}" if hidden_wm else msg_text
                
                if i.message.author_id == v.account.id and i.message.badge == "автоответ":
                    msg_text = f"*Скрытое сообщение*"

            text += f"{author}{msg_text}\n\n"
            last_message_author_id = i.message.author_id
            last_by_bot = i.message.by_bot
            last_badge = i.message.badge
            if not i.message.text:
                try:
                    tag_text = tags if to_tag else ""
                    to_tag = False
                    text = f"<a href=\"{message_text}\">{SPECIAL_SYMBOL}</a>" + text + tag_text
                    self.current_bot.send_message(tg_chat_id, text.rstrip(), message_thread_id=thread_id,
                                                  reply_markup=templates_kb(self))
                    self.swap_curr_bot()
                    text = ""
                except Exception as exc:
                    logger.error(f"{LOGGER_PREFIX} Произошла ошибка при отправке сообщения в Telegram чат.")
                    logger.debug("TRACEBACK", exc_info=True)
                    if isinstance(exc, telebot.apihelper.ApiTelegramException) and exc.result.status_code == 400 and \
                            "message thread not found" in str(exc):
                        self.threads_pop(chat_id)
                        self.save_threads()
        if text:
            try:
                tag_text = tags if to_tag else ""
                self.current_bot.send_message(tg_chat_id, text.rstrip() + tag_text,
                                              message_thread_id=thread_id, reply_markup=templates_kb(self))
                self.swap_curr_bot()
            except Exception as e:
                logger.error(f"{LOGGER_PREFIX} Произошла ошибка при отправке сообщения в Telegram чат.")
                logger.debug("TRACEBACK", exc_info=True)
                if isinstance(e, telebot.apihelper.ApiTelegramException) and e.result.status_code == 400 and \
                        "message thread not found" in str(e):
                    self.threads_pop(chat_id)
                    self.save_threads()

    def ingoing_message_handler(self, v: Vertex, e: events.NewMessageEvent):
        if not self.ready:
            return
        if e.stack.id() == self.notification_last_stack_id:
            return
        self.notification_last_stack_id = e.stack.id()
        Thread(target=self.ingoing_message, args=(v, e), daemon=True).start()

    def new_order_handler(self, v: Vertex, e: events.NewOrderEvent):
        if not self.ready:
            return
        chat_id = v.account.get_chat_by_name(e.order.buyer_username, True).id

        # Сценарий C: атомарно проверяем и помечаем чат как "создаётся"
        with self._topics_lock:
            if str(chat_id) in self._creating_topics or \
               (str(chat_id) in self.threads and str(chat_id) in self.chats):
                return
            self._creating_topics.add(str(chat_id))

        try:
            category_id = None
            lot_id = None
            chat_info = v.account.get_chat(chat_id)
            if chat_info and chat_info.looking_link:
                lot_id = chat_info.looking_link.split("=")[-1]
                v.update_lots_and_categories()
                for subcat, lots in v.tg_profile.get_sorted_lots(2).items():
                    if lot_id in [str(lot) for lot in lots]:
                        category_id = subcat.category.id
                        break

            if self.new_synced_chat(chat_id, e.order.buyer_username, category_id, lot_id):
                self._send_chat_history(v, chat_id, chat_info, e.order.buyer_username)
        finally:
            with self._topics_lock:
                self._creating_topics.discard(str(chat_id))

    # init message
    def sync_chat_on_start(self, v: Vertex):
        chats = v.account.get_chats()
        self.sync_chats_running = True
        for i in chats:
            chat = chats[i]
            if str(i) in self.threads:
                print("Chat already synced:", i, self.threads.keys())
                continue
            
            category_id = None
            lot_id = None
            chat_info = v.account.get_chat(i)
            if chat_info and chat_info.looking_link:
                lot_id = chat_info.looking_link.split("=")[-1]
                v.update_lots_and_categories()
                for subcat, lots in v.tg_profile.get_sorted_lots(2).items():
                    if lot_id in [str(lot) for lot in lots]:
                        category_id = subcat.category.id
                        print("Found category:", category_id, lot_id, subcat.name)
                        break

            self.new_synced_chat(chat.id, chat.name, category_id, lot_id)
            time.sleep(BOT_DELAY / len(self.bots))
        self.sync_chats_running = False

    def sync_chat_on_start_handler(self, v: Vertex, e: events.InitialChatEvent):
        if self.init_chat_synced or not self.ready:
            return
        self.init_chat_synced = True
        Thread(target=self.sync_chat_on_start, args=(v,), daemon=True).start()

    # TELEGRAM
    def no(self, c: telebot.types.CallbackQuery):
        self.tgbot.delete_message(c.message.chat.id, c.message.id)

    # LOT LABELS
    def open_lot_labels_menu(self, c: telebot.types.CallbackQuery):
        offset = int(c.data.split(":")[-1])
        text = (
            "🏷️ <b>Метки лотов</b>\n\n"
            "Настройте эмодзи-метки для лотов. Бот будет ставить метку в начало названия топика "
            "в зависимости от того, какой лот смотрит покупатель.\n\n"
            "Если покупатель не смотрит ни один лот или для него нет метки — ставится 🔴."
        )
        self.tgbot.edit_message_text(text, c.message.chat.id, c.message.id,
                                     reply_markup=lot_labels_kb(self, offset))
        self.tgbot.answer_callback_query(c.id)

    def act_add_label(self, c: telebot.types.CallbackQuery):
        offset = int(c.data.split(":")[-1])
        result = self.tgbot.send_message(c.message.chat.id, "Отправь эмодзи для новой метки.",
                                         reply_markup=skb.CLEAR_STATE_BTN())
        self.tg.set_state(c.message.chat.id, result.id, c.from_user.id, ADD_LABEL_STATE, {"offset": offset})
        self.tgbot.answer_callback_query(c.id)

    def add_label(self, m: telebot.types.Message):
        state_data = self.tg.get_state(m.chat.id, m.from_user.id)["data"]
        offset = state_data["offset"]
        self.tg.clear_state(m.chat.id, m.from_user.id, True)
        emoji = (m.text or "").strip()
        if not emoji:
            self.tgbot.reply_to(m, "❌ Пустое сообщение.", reply_markup=back_keyboard(offset))
            return
        for ldata in self.settings.get("lot_labels", {}).values():
            if ldata["emoji"] == emoji:
                self.tgbot.reply_to(m, "❌ Метка с таким эмодзи уже существует.", reply_markup=back_keyboard(offset))
                return
        label_id = os.urandom(4).hex()
        self.settings["lot_labels"][label_id] = {"emoji": emoji, "lots": []}
        self.save_settings()
        self.tgbot.reply_to(m, f"✅ Метка {emoji} создана! Теперь добавь лоты.",
                             reply_markup=label_info_kb(label_id, self.settings["lot_labels"][label_id], offset))

    def open_label_info(self, c: telebot.types.CallbackQuery):
        parts = c.data.split(":")
        label_id, offset = parts[1], int(parts[2])
        label_data = self.settings.get("lot_labels", {}).get(label_id)
        if not label_data:
            self.tgbot.answer_callback_query(c.id, "❌ Метка не найдена.", show_alert=True)
            return
        emoji = label_data["emoji"]
        lots = label_data["lots"]
        text = f"🏷️ Метка <b>{emoji}</b>\n\nЛоты: {', '.join(f'<code>{l}</code>' for l in lots) if lots else '<i>не добавлено</i>'}"
        self.tgbot.edit_message_text(text, c.message.chat.id, c.message.id,
                                     reply_markup=label_info_kb(label_id, label_data, offset))
        self.tgbot.answer_callback_query(c.id)

    def act_add_lot(self, c: telebot.types.CallbackQuery):
        parts = c.data.split(":")
        label_id, offset = parts[1], int(parts[2])
        if not self.settings.get("lot_labels", {}).get(label_id):
            self.tgbot.answer_callback_query(c.id, "❌ Метка не найдена.", show_alert=True)
            return
        result = self.tgbot.send_message(
            c.message.chat.id,
            "Отправь ссылку на лот FunPay.\n\nПримеры:\n"
            "<code>https://funpay.com/lots/offer?id=66402724</code>\n"
            "<code>https://funpay.com/lots/offerEdit?node=3126&amp;offer=66402724&amp;location=offer</code>",
            reply_markup=skb.CLEAR_STATE_BTN()
        )
        self.tg.set_state(c.message.chat.id, result.id, c.from_user.id, ADD_LOT_STATE,
                          {"label_id": label_id, "offset": offset})
        self.tgbot.answer_callback_query(c.id)

    def add_lot(self, m: telebot.types.Message):
        state_data = self.tg.get_state(m.chat.id, m.from_user.id)["data"]
        label_id, offset = state_data["label_id"], state_data["offset"]
        self.tg.clear_state(m.chat.id, m.from_user.id, True)
        label_data = self.settings.get("lot_labels", {}).get(label_id)
        if not label_data:
            self.tgbot.reply_to(m, "❌ Метка не найдена.", reply_markup=back_keyboard(offset))
            return
        url = (m.text or "").strip()
        lot_id = self.parse_lot_id_from_url(url)
        if not lot_id:
            self.tgbot.reply_to(m, "❌ Не удалось распознать ID лота из ссылки.",
                                 reply_markup=label_info_kb(label_id, label_data, offset))
            return
        if lot_id in label_data["lots"]:
            self.tgbot.reply_to(m, f"❌ Лот <code>{lot_id}</code> уже добавлен к этой метке.",
                                 reply_markup=label_info_kb(label_id, label_data, offset))
            return
        label_data["lots"].append(lot_id)
        self.save_settings()
        self.tgbot.reply_to(m, f"✅ Лот <code>{lot_id}</code> добавлен к метке {label_data['emoji']}!",
                             reply_markup=label_info_kb(label_id, label_data, offset))

    def del_lot(self, c: telebot.types.CallbackQuery):
        parts = c.data.split(":")
        label_id, lot_id, offset = parts[1], parts[2], int(parts[3])
        label_data = self.settings.get("lot_labels", {}).get(label_id)
        if not label_data or lot_id not in label_data["lots"]:
            self.tgbot.answer_callback_query(c.id, "❌ Лот не найден.", show_alert=True)
            return
        label_data["lots"].remove(lot_id)
        self.save_settings()
        emoji = label_data["emoji"]
        lots = label_data["lots"]
        text = f"🏷️ Метка <b>{emoji}</b>\n\nЛоты: {', '.join(f'<code>{l}</code>' for l in lots) if lots else '<i>не добавлено</i>'}"
        self.tgbot.edit_message_text(text, c.message.chat.id, c.message.id,
                                     reply_markup=label_info_kb(label_id, label_data, offset))
        self.tgbot.answer_callback_query(c.id, f"✅ Лот {lot_id} удалён.")

    def del_label(self, c: telebot.types.CallbackQuery):
        parts = c.data.split(":")
        label_id, offset = parts[1], int(parts[2])
        self.settings.get("lot_labels", {}).pop(label_id, None)
        self.save_settings()
        c.data = f"{CBT_LOT_LABELS}:{offset}"
        self.open_lot_labels_menu(c)

    def open_settings_menu(self, c: telebot.types.CallbackQuery):
        """
        Основное меню настроек плагина.
        """
        split = c.data.split(":")
        offset = int(split[1])
        try:
            chat_name = self.tgbot.get_chat(self.settings["chat_categories"]["default"])
            if not chat_name:
                chat_name = None
            elif chat_name.username:
                chat_name = f"@{chat_name.username}"
            elif chat_name.invite_link:
                chat_name = chat_name.invite_link
            else:
                chat_name = f"<code>{self.settings['chat_categories']['default']}</code>"
        except:
            chat_name = None

        instructions = "Все готово! Плагин работает, больше делать ничего не нужно :)"
        if self.vertex.old_mode_enabled:
            instructions = "Плагин не работает со старым режимом получения сообщений. Выключи его в /menu - Глобальные переключатели."
        elif len(self.bots) < MIN_BOTS:
            instructions = f"Сейчас тебе нужно создать {MIN_BOTS - len(self.bots)} бота(-ов) в @BotFather и добавить их токены в настройки плагина, нажав на кнопку \"<code>➕ Добавить Telegram бота</code>\".\n\n" \
                           f'Для удобства аватарки ботов сделай одинаковыми.'
        elif "default" not in self.settings["chat_categories"]:
            instructions = f"Сейчас тебе нужно создать группу, перевести группу в режим тем. Для этого открой настройки группы и включи переключатель <code>Темы</code>.\n\n" \
                           f"Далее тебе нужно добавить в нее всех созданных ботов и основного (этого) бота.\n\n" \
                           f"Всех ботов ({len(self.bots) + 1} шт.) нужно назначить администраторами со всеми правами в этой группе.\n\n" \
                           f"После всего введи команду /setup_sync_chat в созданной группе и используй /sync_chats"
        elif not self.ready:
            instructions = f"Странно, вроде все правильно, но что-то не так... Попробуй перезапустить бота командой /restart :)"

        stats = f"""<b><i>Группа для FunPay чатов:</i></b> {chat_name or '<code>Не установлен.</code>'}\n
<b><i>Готов к работе:</i></b> <code>{"✅ Да." if self.ready else "❌ Нет."}</code>\n\n
<b><u>Что сейчас делать?</u></b>
{instructions}"""
        self.tgbot.edit_message_text(stats, c.message.chat.id, c.message.id,
                                     reply_markup=plugin_settings_kb(self, offset), disable_web_page_preview=True)

    def open_switchers_menu(self, c: telebot.types.CallbackQuery):
        offset = int(c.data.split(":")[-1])
        self.tgbot.edit_message_text("🔧 Настройки", c.message.chat.id, c.message.id,
                                     reply_markup=switchers_kb(self, offset), disable_web_page_preview=True)

    def switch(self, c: telebot.types.CallbackQuery):
        __, setting, offset = c.data.split(":")
        self.settings[setting] = not self.settings[setting]
        self.save_settings()

        c.data = f"{CBT_SWITCHERS}:{offset}"
        self.open_switchers_menu(c)

    def act_add_sync_bot(self, c: telebot.types.CallbackQuery):
        split = c.data.split(":")
        offset = int(split[1])
        if len(self.bots) >= 10:
            self.tgbot.answer_callback_query(c.id, "❌ Достигнуто максимальное кол-во ботов.", show_alert=True)
            return
        result = self.tgbot.send_message(c.message.chat.id, "Отправь мне токен Telegram бота.",
                                         reply_markup=skb.CLEAR_STATE_BTN())
        self.tg.set_state(c.message.chat.id, result.id, c.from_user.id, ADD_SYNC_BOT, {"offset": offset})
        self.tgbot.answer_callback_query(c.id)

    def add_sync_bot(self, m: telebot.types.Message):
        offset = self.tg.get_state(m.chat.id, m.from_user.id)["data"]["offset"]
        self.tg.clear_state(m.chat.id, m.from_user.id, True)
        token = m.text
        if token in [i.token for i in self.bots]:
            self.tgbot.reply_to(m, "❌ Бот с таким токеном уже добавлен.", reply_markup=back_keyboard(offset))
            return
        if token == self.tgbot.token:
            self.tgbot.reply_to(m, "❌ Основного бота сюда добавлять не нужно.", reply_markup=back_keyboard(offset))
            return
        bot = telebot.TeleBot(token, parse_mode="HTML", allow_sending_without_reply=True)
        try:
            data = bot.get_me()
            username, bot_id = data.username, data.id
            setattr(bot, "bot_username", username)
        except:
            logger.error(
                f"{LOGGER_PREFIX} Произошла ошибка при получении данных Telegram бота с токеном $YELLOW{token}$RESET.")
            logger.debug("TRACEBACK", exc_info=True)
            self.tgbot.reply_to(m, "❌ Произошла ошибка при получении данных о боте.",
                                reply_markup=back_keyboard(offset))
            return

        self.bots.append(bot)
        self.save_bots()
        if not self.current_bot:
            self.current_bot = self.bots[0]
        if not self.ready and len(self.bots) >= MIN_BOTS and "default" in self.settings["chat_categories"] and not self.vertex.old_mode_enabled:
            self.ready = True
        self.tgbot.reply_to(m, f"✅ Telegram бот @{username} добавлен!", reply_markup=back_keyboard(offset))
        return

    def delete_sync_bot(self, c: telebot.types.CallbackQuery):
        split = c.data.split(":")
        index, offset = int(split[1]), int(split[2])
        if len(self.bots) < index + 1:
            self.tgbot.edit_message_text(f"❌ Бот с индексом {index} не найден.", c.message.chat.id, c.message.id,
                                         reply_markup=back_keyboard(offset))
            self.tgbot.answer_callback_query(c.id)
            return

        self.bots.pop(index)
        self.current_bot = self.bots[0] if self.bots else None
        if not self.current_bot or len(self.bots) < MIN_BOTS or self.vertex.old_mode_enabled:
            self.ready = False
        self.save_bots()
        c.data = f"{MENU_CBT}:{offset}"
        self.open_settings_menu(c)

    def setup_sync_chat(self, m: telebot.types.Message):
        new_chat_id = m.chat.id
        chat_linked = self.settings and new_chat_id in self.settings["chat_categories"].values()
        
        category_id = None
        if m.text and len(m.text.split()) == 2:
            subcategory_url = m.text.split()[1]
            subcategory_id = int(subcategory_url.split("/")[-1])
            subcategory_type = SubCategoryTypes.COMMON if subcategory_url.split("/")[-2] == "lots" else SubCategoryTypes.CURRENCY
            subcat = self.vertex.account.get_subcategory(subcategory_type, subcategory_id)
            if subcat:
                category_id = str(subcat.category.id)
        
        if chat_linked:
            self.tgbot.reply_to(m, "Ты уверен, что хочешь изменить группу для синхронизации Funpay чатов?\n\n"
                                   "Пары <code>Telegram топик - FunPay чат</code> сбросятся!",
                                reply_markup=setup_chat_keyboard(category_id))
            return
        if not m.chat.is_forum:
            self.tgbot.reply_to(m,
                                "❌ Чат должен быть перевед в режим тем! Полный гайд по установке находится в настройках данного плагина.")
            return

        self.settings["chat_categories"][category_id or "default"] = m.chat.id
        self.save_settings()
        self.threads = {}
        self.__reversed_threads = {}
        self.save_threads()
        if not self.ready and self.current_bot and len(self.bots) >= MIN_BOTS and not self.vertex.old_mode_enabled and category_id is None:
            self.ready = True
        
        if category_id:
            self.tgbot.reply_to(m, f"✅ Группа для синхронизации FunPay чатов установлена для категории {category_id}!")
        else:
            self.tgbot.send_message(m.chat.id, "✅ Группа для синхронизации FunPay чатов установлена!")

    def confirm_setup_sync_chat(self, c: telebot.types.CallbackQuery):
        if not c.message.chat.is_forum:
            self.tgbot.edit_message_text("❌ Чат должен быть переведен в режим тем!",
                                         c.message.chat.id, c.message.id)
            self.tgbot.answer_callback_query(c.id)
            return
        
        category_id = c.data.split(":")[-1]
        if category_id == "0":
            category_id = "default"
        
        self.settings["chat_categories"][category_id] = c.message.chat.id
        self.save_settings()
        self.threads = {}
        self.__reversed_threads = {}
        self.save_threads()
        if not self.ready and self.current_bot and len(self.bots) >= MIN_BOTS and not self.vertex.old_mode_enabled:
            self.ready = True
        self.tgbot.edit_message_text("✅ Группа для синхронизации FunPay чатов установлена!",
                                     c.message.chat.id, c.message.id)

    def delete_sync_chat(self, m: telebot.types.Message):
        if not m.chat.id in self.settings["chat_categories"].values():
            self.tgbot.reply_to(m, "❌ Группа для синхронизации FunPay чатов итак не привязана!")
            return
        self.tgbot.reply_to(m, "Ты уверен, что хочешь отвязать группу для синхронизации FunPay чатов?\n\n"
                               "Пары <code>Telegram топик - FunPay чат</code> сбросятся!",
                            reply_markup=delete_chat_keyboard())

    def confirm_delete_sync_chat(self, c: telebot.types.CallbackQuery):
        if c.message.chat.id in self.settings["chat_categories"].values():
            for k, v in self.settings["chat_categories"].items():
                if v == c.message.chat.id:
                    del self.settings["chat_categories"][k]
                    break
            
        self.save_settings()
        self.threads = {}
        self.__reversed_threads = {}
        self.save_threads()
        self.ready = "default" in self.settings["chat_categories"]
        self.tgbot.edit_message_text("✅ Группа для синхронизации FunPay чатов отвязана.",
                                     c.message.chat.id, c.message.id)

    def sync_chats(self, m: telebot.types.Message):
        if not self.current_bot:
            return
        if self.sync_chats_running:
            self.tgbot.reply_to(m,
                                "❌ Синхронизация чатов уже запущена! Дождитесь окончания процесса или перезапустите <i>FPV</i>.")
            return

        self.sync_chats_running = True
        chats = self.vertex.account.get_chats(update=True)
        for chat in chats:
            obj = chats[chat]
            if str(chat) not in self.threads:
                self.new_synced_chat(obj.id, obj.name)
            time.sleep(BOT_DELAY / len(self.bots))
        self.sync_chats_running = False

    def send_message(self, m: telebot.types.Message):
        if m.reply_to_message and m.reply_to_message.forum_topic_created:
            _parts = m.reply_to_message.forum_topic_created.name.split()
            username = _parts[-2].split("👤")[-1]
            chat_id = int(_parts[-1].replace("(", "").replace(")", ""))
        else:
            chat_id = self.__reversed_threads.get(m.message_thread_id)
            chat = self.vertex.account.get_chat_by_id(int(chat_id), True)
            if chat:
                username = chat.name
            else:
                username = None

        result = self.vertex.send_message(chat_id, f"{SPECIAL_SYMBOL}{m.text}", username, watermark=False)
        if not result:
            self.current_bot.reply_to(m, _("msg_sending_error", chat_id, username),
                                      message_thread_id=m.message_thread_id)
            self.swap_curr_bot()

    def send_template(self, m: telebot.types.Message):
        n, result = m.text.lstrip(SPECIAL_SYMBOL).split(f"){SPECIAL_SYMBOL} ", maxsplit=1)
        n = int(n) - 1
        if len(self.vertex.telegram.answer_templates) > n \
                and self.vertex.telegram.answer_templates[n].startswith(result.rstrip("…")):
            m.text = self.vertex.telegram.answer_templates[n]
        elif not result.endswith("…"):
            m.text = result
        else:
            self.current_bot.reply_to(m, f"❌ Шаблон {n + 1} не найден.", message_thread_id=m.message_thread_id,
                                      reply_markup=templates_kb(self))
            self.swap_curr_bot()
            return

        self.send_message(m)

    def send_message_error(self, m: telebot.types.Message):
        self.current_bot.reply_to(m, "❌ Не используй реплай!", message_thread_id=m.message_thread_id)
        self.swap_curr_bot()

    def watch(self, m: telebot.types.Message):
        if not m.chat.id in self.settings["chat_categories"].values() or not m.reply_to_message or not m.reply_to_message.forum_topic_created:
            self.tgbot.reply_to(m, "❌ Данную команду необходимо вводить в одном из синк-чатов!")
            return
        tg_chat_name = m.reply_to_message.forum_topic_created.name
        _parts = tg_chat_name.split()
        username = _parts[-2].split("👤")[-1]
        chat_id = int(_parts[-1].replace("(", "").replace(")", ""))
        try:
            chat = self.vertex.account.get_chat(chat_id)
            looking_text = chat.looking_text
            looking_link = chat.looking_link
        except:
            logger.error(
                f"{LOGGER_PREFIX} Произошла ошибка при получении данных чата $YELLOW{username} (CID: {chat_id})$RESET.")
            logger.debug("TRACEBACK", exc_info=True)
            self.current_bot.reply_to(m,
                                      f"❌ Произошла ошибка при получении данных чата с <a href=\"https://funpay.com/chat/?node={chat_id}\">{username}</a>")
            self.swap_curr_bot()
            return

        if looking_text and looking_link:
            text = f"<b><i>Смотрит: </i></b> <a href=\"{looking_link}\">{utils.escape(looking_text)}</a>"
        else:
            text = f"<b>Пользователь <code>{username}</code> ничего не смотрит.</b>"
        self.current_bot.reply_to(m, text)
        self.swap_curr_bot()

    def watch_handler(self, m: telebot.types.Message):
        Thread(target=self.watch, args=(m,)).start()

    def w(self, m: telebot.types.Message):
        if not self.settings or m.chat.id not in self.settings["chat_categories"].values():
            return

        chat_id = None
        username = None

        if m.message_thread_id and self.__reversed_threads:
            fp_chat_id = self.__reversed_threads.get(m.message_thread_id)
            if fp_chat_id:
                chat_id = int(fp_chat_id)
                chat_obj = self.vertex.account.get_chat_by_id(chat_id, True)
                username = chat_obj.name if chat_obj else str(chat_id)

        if chat_id is None and m.reply_to_message and m.reply_to_message.forum_topic_created:
            tg_chat_name = m.reply_to_message.forum_topic_created.name
            _parts = tg_chat_name.split()
            username = _parts[-2].split("👤")[-1]
            chat_id = int(_parts[-1].replace("(", "").replace(")", ""))

        if chat_id is None:
            self.tgbot.reply_to(m, "❌ Введи команду в топике синк-чата.")
            return

        try:
            chat = self.vertex.account.get_chat(chat_id)
            looking_text = chat.looking_text
            looking_link = chat.looking_link
        except:
            logger.error(f"{LOGGER_PREFIX} Произошла ошибка при получении данных чата (CID: {chat_id}).")
            logger.debug("TRACEBACK", exc_info=True)
            self.tgbot.reply_to(m, "❌ Произошла ошибка при получении данных чата.")
            return

        if looking_text and looking_link:
            text = f"<b><i>Смотрит: </i></b> <a href=\"{looking_link}\">{utils.escape(looking_text)}</a>"
        else:
            text = f"<b>Пользователь <code>{username or chat_id}</code> ничего не смотрит.</b>"
        self.tgbot.reply_to(m, text)

    def w_handler(self, m: telebot.types.Message):
        Thread(target=self.w, args=(m,), daemon=True).start()

    def history(self, m: telebot.types.Message):
        if not m.chat.id in self.settings["chat_categories"].values() or not m.reply_to_message or not m.reply_to_message.forum_topic_created:
            self.tgbot.reply_to(m, "❌ Данную команду необходимо вводить в одном из синк-чатов!")
            return
        tg_chat_name = m.reply_to_message.forum_topic_created.name
        _parts = tg_chat_name.split()
        username = _parts[-2].split("👤")[-1]
        chat_id = int(_parts[-1].replace("(", "").replace(")", ""))
        try:
            history = self.vertex.account.get_chat_history(chat_id, interlocutor_username=username)
            if not history:
                self.tgbot.reply_to(m,
                                    f"❌ История чата с <a href=\"https://funpay.com/chat/?node={chat_id}\">{username}</a> пуста.")
                return
            history = history[-25:]
            messages = self.create_chat_history_messages(history)
        except:
            logger.error(
                f"{LOGGER_PREFIX} Произошла ошибка при получении истории чата $YELLOW{username} (CID: {chat_id})$RESET.")
            logger.debug("TRACEBACK", exc_info=True)
            self.tgbot.reply_to(m,
                                f"❌ Произошла ошибка при получении истории чата с <a href=\"https://funpay.com/chat/?node={chat_id}\">{username}</a>")
            self.swap_curr_bot()
            return

        for i in messages:
            try:
                self.current_bot.send_message(m.chat.id, i, message_thread_id=m.message_thread_id)
                self.swap_curr_bot()
            except:
                logger.error(f"{LOGGER_PREFIX} Произошла ошибка при отправки сообщения в Telegram топик.")
                logger.debug("TRACEBACK", exc_info=True)

    def history_handler(self, m: telebot.types.Message):
        Thread(target=self.history, args=(m,)).start()

    def send_funpay_image(self, m: telebot.types.Message):

        if not m.chat.id in self.settings["chat_categories"].values() or \
                not m.reply_to_message or not m.reply_to_message.forum_topic_created:
            return

        tg_chat_name = m.reply_to_message.forum_topic_created.name
        _parts = tg_chat_name.split()
        username = _parts[-2].split("👤")[-1]
        chat_id = int(_parts[-1].replace("(", "").replace(")", ""))
        if chat_id not in self.photos_mess:
            self.photos_mess[chat_id] = [m, ]
        else:
            self.photos_mess[chat_id].append(m)
            return
        while self.photos_mess[chat_id]:
            self.photos_mess[chat_id].sort(key=lambda x: x.id)
            m = self.photos_mess[chat_id].pop(0)
            try:
                if m.caption is not None:
                    m.text = m.caption
                    self.send_message(m)
                photo = m.photo[-1] if m.photo else m.document
                if photo.file_size >= 20971520:
                    self.tgbot.reply_to(m, "❌ Размер файла не должен превышать 20МБ.")
                    return
                file_info = self.tgbot.get_file(photo.file_id)
                logger.debug(f"{LOGGER_PREFIX} Файл: {file_info}")
                file = self.tgbot.download_file(file_info.file_path)
                if file_info.file_path.endswith(".webp"):
                    webp_image = Image.open(io.BytesIO(file))
                    rgb_image = Image.new("RGB", webp_image.size, (255, 255, 255))
                    rgb_image.paste(webp_image, (0, 0), mask=webp_image.convert("RGBA").split()[3])
                    output_buffer = io.BytesIO()
                    rgb_image.save(output_buffer, format='JPEG')
                    file = output_buffer.getvalue()
                result = self.vertex.account.send_image(chat_id, file, username, True,
                                                          update_last_saved_message=self.vertex.old_mode_enabled)
                if not result:
                    self.current_bot.reply_to(m, _("msg_sending_error", chat_id, username),
                                              message_thread_id=m.message_thread_id)
                    self.swap_curr_bot()
            except (ImageUploadError, MessageNotDeliveredError) as ex:
                logger.error(f"{LOGGER_PREFIX} {ex.short_str()}")
                logger.debug("TRACEBACK", exc_info=True)
                msg = ex.error_message if ex.error_message else ""
                self.current_bot.reply_to(m, f'{_("msg_sending_error", chat_id, username)} {msg}',
                                          message_thread_id=m.message_thread_id)
                self.swap_curr_bot()
            except Exception as ex:
                logger.error(f"{LOGGER_PREFIX} Произошла ошибка при отправке изображения.")
                logger.debug("TRACEBACK", exc_info=True)
                self.current_bot.reply_to(m, _("msg_sending_error", chat_id, username),
                                          message_thread_id=m.message_thread_id)
                self.swap_curr_bot()
        del self.photos_mess[chat_id]

    def send_funpay_sticker(self, m: telebot.types.Message):
        sticker = m.sticker
        logger.debug(f"{LOGGER_PREFIX} Стикер: {sticker}")
        # Добавляем реальные данные стикера в поле photo
        m.photo = [sticker]
        m.caption = None
        self.send_funpay_image(m)

    # full history
    def get_full_chat_history(self, chat_id: int, interlocutor_username: str) -> list[FunPayAPI.types.Message]:
        total_history = []
        last_message_id = 999999999999999999999999999999999999999999999999999999999

        while True:
            history = self.vertex.account.get_chat_history(chat_id, last_message_id, interlocutor_username)
            if not history:
                break
            temp_last_message_id = history[0].id
            if temp_last_message_id == last_message_id:
                break
            last_message_id = temp_last_message_id
            total_history = history + total_history
            time.sleep(0.2)
        return total_history

    def create_chat_history_messages(self, messages: list[FunPayAPI.types.Message]) -> list[str]:
        result = []
        while messages:
            text = ""
            last_message_author_id = -1
            last_by_bot = False
            last_badge = None
            while messages:
                i = messages[0]
                message_text = str(i)
                if i.author_id == last_message_author_id and i.by_bot == last_by_bot and i.badge == last_badge:
                    author = ""
                elif i.author_id == self.vertex.account.id:
                    author = f"<i><b>🤖 {_('you')} (<i>FPV</i>):</b></i> " if i.by_bot else f"<i><b>🫵 {_('you')}:</b></i> "
                elif i.author_id == 0:
                    author = f"<i><b>🔵 {i.author}: </b></i>"
                elif i.badge:
                    author = f"<i><b>🆘 {i.author} ({i.badge}): </b></i>"
                elif i.author == i.chat_name:
                    author = f"<i><b>👤 {i.author}: </b></i>"
                    if i.author in self.vertex.blacklist:
                        author = f"<i><b>🚷 {i.author}: </b></i>"
                    elif i.by_bot:
                        author = f"<i><b>🐺 {i.author}: </b></i>"
                else:
                    author = f"<i><b>🆘 {i.author} {_('support')}: </b></i>"

                if not i.text:
                    msg_text = f"<a href=\"{message_text}\">" \
                               f"{self.settings.get('image_name') and not (i.author_id == self.vertex.account.id and i.by_bot) and _('photo')}</a>"

                elif i.author_id == 0:
                    msg_text = f"<b><i>{utils.escape(message_text)}</i></b>"
                else:
                    msg_text = utils.escape(message_text)

                last_message_author_id = i.author_id
                last_by_bot = i.by_bot
                last_badge = i.badge
                res_str = f"{author}{msg_text}\n\n"
                if len(text) + len(res_str) <= 4096:
                    text += res_str
                    del messages[0]
                else:
                    break
            result.append(text.strip())

        return result

    def full_history(self, m: telebot.types.Message):
        if not m.chat.id in self.settings["chat_categories"].values() or not m.reply_to_message or not m.reply_to_message.forum_topic_created:
            self.tgbot.reply_to(m, "❌ Данную команду необходимо вводить в одном из синк-чатов!")
            return

        if self.full_history_running:
            self.tgbot.reply_to(m,
                                "❌ Получение истории чата уже запущено! Дождитесь окончания процесса или перезапустите <i>FPV</i>.")
            return

        self.full_history_running = True
        tg_chat_name = m.reply_to_message.forum_topic_created.name
        _parts = tg_chat_name.split()
        username = _parts[-2].split("👤")[-1]
        chat_id = int(_parts[-1].replace("(", "").replace(")", ""))

        self.tgbot.reply_to(m,
                            f"Начинаю изучение истории чата <a href=\"https://funpay.com/chat/?node={chat_id}\">{username}</a>...\nЭто может занять некоторое время.")
        try:
            history = self.get_full_chat_history(chat_id, username)
            messages = self.create_chat_history_messages(history)
        except:
            self.full_history_running = False
            self.tgbot.reply_to(m,
                                f"❌ Произошла ошибка при получении истории чата <a href=\"https://funpay.com/chat/?node={chat_id}\">{username}</a>.")
            logger.debug("TRACEBACK", exc_info=True)
            return

        for i in messages:
            try:
                self.current_bot.send_message(m.chat.id, i, message_thread_id=m.message_thread_id)
                self.swap_curr_bot()
            except:
                logger.error(f"{LOGGER_PREFIX} Произошла ошибка при отправки сообщения в Telegram топик.")
                logger.debug("TRACEBACK", exc_info=True)
            time.sleep(BOT_DELAY / len(self.bots))

        self.full_history_running = False
        self.tgbot.reply_to(m, f"✅ Готово!")

    def full_history_handler(self, m: telebot.types.Message):
        Thread(target=self.full_history, args=(m,)).start()

    def templates_handler(self, m: telebot.types.Message):
        if not m.chat.id in self.settings["chat_categories"].values() or not m.reply_to_message or not m.reply_to_message.forum_topic_created:
            self.tgbot.reply_to(m, "❌ Данную команду необходимо вводить в одном из синк-чатов!")
            return
        tg_chat_name = m.reply_to_message.forum_topic_created.name
        _parts = tg_chat_name.split()
        username = _parts[-2].split("👤")[-1]
        chat_id = int(_parts[-1].replace("(", "").replace(")", ""))
        self.tgbot.send_message(m.chat.id, _("msg_templates"),
                                reply_markup=keyboards.templates_list_ans_mode(self.vertex, 0, chat_id, username, 3),
                                message_thread_id=m.message_thread_id)


cs_obj = None


def main(v: Vertex):
    cs = ChatSync(v)
    global cs_obj
    cs_obj = cs
    cs.load()
    cs.replace_handler()
    cs.bind_tg_handlers()

    def new_send_notification(self, text: str | None, keyboard: K | None = None,
                              notification_type: str = utils.NotificationTypes.other, photo: bytes | None = None,
                              pin: bool = False):
        """
        Отправляет сообщение во все чаты для уведомлений из self.notification_settings.

        :param text: текст уведомления.
        :param keyboard: экземпляр клавиатуры.
        :param notification_type: тип уведомления.
        :param photo: фотография (если нужна).
        :param pin: закреплять ли сообщение.
        """
        kwargs = {}
        if keyboard is not None:
            kwargs["reply_markup"] = keyboard
        to_delete = []
        for chat_id in self.notification_settings:
            if notification_type != utils.NotificationTypes.critical and \
                    not self.is_notification_enabled(chat_id, notification_type):
                continue

            def get_fp_chat_id(keyboard: K):
                for row in keyboard.to_dict()["inline_keyboard"]:
                    for button in row:
                        if button["text"] == _("ord_answer"):
                            return button["callback_data"].split(":")[1]
                return 0

            message_thread_id = None
            if cs.settings and int(chat_id) in cs.settings["chat_categories"].values() and keyboard is not None:
                if fp_chat_id := get_fp_chat_id(keyboard):
                    message_thread_id = cs.threads.get(fp_chat_id)
            try:
                if photo:
                    msg = self.bot.send_photo(chat_id, photo, text, **kwargs, message_thread_id=message_thread_id)
                else:
                    msg = self.bot.send_message(chat_id, text, **kwargs, message_thread_id=message_thread_id)

                if notification_type == utils.NotificationTypes.bot_start:
                    self.init_messages.append((msg.chat.id, msg.id))

                if pin:
                    self.bot.pin_chat_message(msg.chat.id, msg.id)
            except Exception as e:
                logger.error(_("log_tg_notification_error", chat_id))
                logger.debug("TRACEBACK", exc_info=True)
                if isinstance(e, ApiTelegramException) and (
                        e.result.status_code == 403 or e.result.status_code == 400 and
                        (e.result_json.get('description') in \
                         ("Bad Request: group chat was upgraded to a supergroup chat", "Bad Request: chat not found"))):
                    to_delete.append(chat_id)
                continue
        for chat_id in to_delete:
            if chat_id in self.notification_settings:
                del self.notification_settings[chat_id]
                utils.save_notification_settings(self.notification_settings)

    global tg_bot
    tg_bot.bot.TGBot.send_notification = new_send_notification


def new_act_send_funpay_message(self, c: CallbackQuery):
    """
    Активирует режим ввода сообщения для отправки его в чат FunPay.
    """
    logger.debug(f"{LOGGER_PREFIX} Поведение функции act_send_funpay_message подменено плагином.")
    split = c.data.split(":")
    node_id = int(split[1])
    try:
        username = split[2]
    except IndexError:
        username = None
    if cs_obj is not None and (cs_obj.is_outgoing_message(c.message) or cs_obj.is_error_message(c.message)):
        self.bot.answer_callback_query(c.id, text=_("gl_no"), show_alert=True)
        return
    result = self.bot.send_message(c.message.chat.id, _("enter_msg_text"), reply_markup=skb.CLEAR_STATE_BTN())
    self.set_state(c.message.chat.id, result.id, c.from_user.id,
                   CBT.SEND_FP_MESSAGE, {"node_id": node_id, "username": username})
    self.bot.answer_callback_query(c.id)


tg_bot.bot.TGBot.act_send_funpay_message = new_act_send_funpay_message

BIND_TO_PRE_INIT = [main]
BIND_TO_DELETE = None
