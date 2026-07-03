"""
Функции генерации клавиатур для суб-панелей управления.
"""

from __future__ import annotations
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from vertex import Vertex

from telebot.types import InlineKeyboardMarkup as K, InlineKeyboardButton as B, Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove

from tg_bot import CBT, MENU_CFG
from tg_bot.utils import NotificationTypes, bool_to_text, add_navigation_buttons

import Utils
from locales.localizer import Localizer
from FunPayAPI.common.enums import SubCategoryTypes

import logging
import random
import os

logger = logging.getLogger("TGBot")
localizer = Localizer()
_ = localizer.translate

def power_off(instance_id: int, state: int) -> K:
    """
    Генерирует клавиатуру выключения бота (CBT.SHUT_DOWN:<state>:<instance_id>).

    :param instance_id: ID запуска бота.
    :param state: текущей этап клавиатуры.

    :return: объект клавиатуры выключения бота.
    """
    kb = K()
    if state == 0:
        kb.row(B(_("gl_yes"), None, f"{CBT.SHUT_DOWN}:1:{instance_id}"),
               B(_("gl_no"), None, CBT.CANCEL_SHUTTING_DOWN))
    elif state == 1:
        kb.row(B(_("gl_no"), None, CBT.CANCEL_SHUTTING_DOWN),
               B(_("gl_yes"), None, f"{CBT.SHUT_DOWN}:2:{instance_id}"))
    elif state == 2:
        yes_button_num = random.randint(1, 10)
        yes_button = B(_("gl_yes"), None, f"{CBT.SHUT_DOWN}:3:{instance_id}")
        no_button = B(_("gl_no"), None, CBT.CANCEL_SHUTTING_DOWN)
        buttons = [*[no_button] * (yes_button_num - 1), yes_button, *[no_button] * (10 - yes_button_num)]
        kb.add(*buttons, row_width=2)
    elif state == 3:
        yes_button_num = random.randint(1, 30)
        yes_button = B(_("gl_yes"), None, f"{CBT.SHUT_DOWN}:4:{instance_id}")
        no_button = B(_("gl_no"), None, CBT.CANCEL_SHUTTING_DOWN)
        buttons = [*[no_button] * (yes_button_num - 1), yes_button, *[no_button] * (30 - yes_button_num)]
        kb.add(*buttons, row_width=5)
    elif state == 4:
        yes_button_num = random.randint(1, 40)
        yes_button = B(_("gl_no"), None, f"{CBT.SHUT_DOWN}:5:{instance_id}")
        no_button = B(_("gl_yes"), None, CBT.CANCEL_SHUTTING_DOWN)
        buttons = [*[yes_button] * (yes_button_num - 1), no_button, *[yes_button] * (40 - yes_button_num)]
        kb.add(*buttons, row_width=7)
    elif state == 5:
        kb.add(B(_("gl_yep"), None, f"{CBT.SHUT_DOWN}:6:{instance_id}"))
    return kb


def settings_sections(c: Vertex) -> K:
    lang = c.MAIN_CFG["Other"]["language"]
    langs = {
        "ru": "🇷🇺", "eng": "🇺🇸"
    }

    kb = K()
    lang_buttons = []

    for i in langs:
        cb = f"{CBT.LANG}:{i}" if lang != i else CBT.EMPTY
        lang_buttons.append(B(langs[i], callback_data=cb))

    kb.row(*lang_buttons)\
        .add(B(_("mm_global"), callback_data=f"{CBT.CATEGORY}:main"))\
        .add(B(_("mm_notifications"), callback_data=f"{CBT.CATEGORY}:tg"))\
        .add(B(_("mm_autoresponse"), callback_data=f"{CBT.CATEGORY}:ar"))\
        .add(B(_("mm_autodelivery"), callback_data=f"{CBT.CATEGORY}:ad"))\
        .add(B(_("mm_blacklist"),  callback_data=f"{CBT.CATEGORY}:bl"))\
        .add(B(_("mm_templates"), callback_data=f"{CBT.TMPLT_LIST}:0"))\
        .add(B(_("gl_next"), callback_data=CBT.MAIN2))
    return kb


def main_settings(c: Vertex) -> K:
    """
    Генерирует клавиатуру основных переключателей (CBT.CATEGORY:main).

    :param c: объект вертекса.

    :return: объект клавиатуры основных переключателей.
    """
    p = f"{CBT.SWITCH}:FunPay"

    def l(s):
        return '🟢' if c.MAIN_CFG["FunPay"].getboolean(s) else '🔴'

    kb = K()\
        .row(B(_("gs_autoraise", l('autoRaise')), None, f"{p}:autoRaise"),
             B(_("gs_autoresponse", l('autoResponse')), None, f"{p}:autoResponse"))\
        .row(B(_("gs_autodelivery", l('autoDelivery')), None, f"{p}:autoDelivery"),
             B(_("gs_nultidelivery", l('multiDelivery')), None, f"{p}:multiDelivery"))\
        .row(B(_("gs_autorestore", l('autoRestore')), None, f"{p}:autoRestore"),
             B(_("gs_autodisable", l('autoDisable')), None, f"{p}:autoDisable"))\
        .row(B(_("gs_old_msg_mode", l('oldMsgGetMode')), None, f"{p}:oldMsgGetMode"),
             B(f"❔", None, f"{CBT.OLD_MOD_HELP}"))\
        .row(B(_("gs_auto_dumping", l("autoDumping")), None, f"{p}:autoDumping"))\
        .add(B(_("gl_back"), None, CBT.MAIN))
    return kb


def new_message_view_settings(c: Vertex) -> K:
    """
    Генерирует клавиатуру настроек вида уведомлений о новых сообщениях (CBT.CATEGORY:newMessageView).

    :param c: объект вертекса.

    :return: объект клавиатуры настроек вида уведомлений о новых сообщениях.
    """
    p = f"{CBT.SWITCH}:NewMessageView"

    def l(s):
        return '🟢' if c.MAIN_CFG["NewMessageView"].getboolean(s) else '🔴'

    kb = K()\
        .add(B(_("mv_incl_my_msg", l("includeMyMessages")), None, f"{p}:includeMyMessages"))\
        .add(B(_("mv_incl_fp_msg", l("includeFPMessages")), None, f"{p}:includeFPMessages"))\
        .add(B(_("mv_incl_bot_msg", l("includeBotMessages")), None, f"{p}:includeBotMessages"))\
        .add(B(_("mv_only_my_msg", l("notifyOnlyMyMessages")), None, f"{p}:notifyOnlyMyMessages"))\
        .add(B(_("mv_only_fp_msg", l("notifyOnlyFPMessages")), None, f"{p}:notifyOnlyFPMessages"))\
        .add(B(_("mv_only_bot_msg", l("notifyOnlyBotMessages")), None, f"{p}:notifyOnlyBotMessages"))\
        .add(B(_("gl_back"), None, CBT.MAIN2))
    return kb


def greeting_settings(c: Vertex):
    """
    Генерирует клавиатуру настроек приветственного сообщения (CBT.CATEGORY:greetings).

    :param c: объект вертекса.

    :return: объект клавиатуры настроек приветственного сообщения.
    """
    p = f"{CBT.SWITCH}:Greetings"

    def l(s):
        return '🟢' if c.MAIN_CFG["Greetings"].getboolean(s) else '🔴'

    kb = K()\
        .add(B(_("gr_greetings", l("sendGreetings")), None, f"{p}:sendGreetings"))\
        .add(B(_("gr_cache_init_chats", l("cacheInitChats")), None, f"{p}:cacheInitChats"))\
        .add(B(_("gr_ignore_sys_msgs", l("ignoreSystemMessages")), None, f"{p}:ignoreSystemMessages"))\
        .add(B(_("gr_edit_default_message"), None, f"{CBT.EDIT_GREETINGS_TEXT}:default"))\
        .add(B(_("gr_lots"), None, f"{CBT.ADVANCED_GREETINGS_LOTS}:0"))\
        .add(B(_("gr_add_lot"), None, f"{CBT.ADVANCED_GREETINGS_FUNPAY_LOTS}:0"))\
        .add(B(_("gl_back"), None, CBT.MAIN2))
    return kb


def agr_funpay_lots_list(vtx: Vertex, offset: int):
    """
    Генерирует клавиатуру со списком лотов текущего профиля (at_funpay_lots:<offset>).

    :param c: объект Вертекса.
    :param offset: смещение списка слотов.

    :return: объект клавиатуры со списком лотов текущего профиля.
    """
    keyboard = K()
    lots = vtx.tg_profile.get_lots()
    lots = lots[offset: offset + MENU_CFG.FP_LOTS_BTNS_AMOUNT]
    if not lots and offset != 0:
        offset = 0
        lots = vtx.tg_profile.get_lots()[offset: offset + MENU_CFG.FP_LOTS_BTNS_AMOUNT]

    for lot in lots:
        keyboard.add(B(lot.description, None, f"{CBT.ADVANCED_GREETINGS_SELECT_FP_LOT}:{lot.id}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.FP_LOTS_BTNS_AMOUNT, len(lots),
                                      len(vtx.tg_profile.get_lots()), CBT.ADVANCED_GREETINGS_FUNPAY_LOTS)

    keyboard.row(B(_("fl_manual"), None, CBT.ADVANCED_GREETINGS_ADD_MANUALLY),
                 B(_("gl_refresh"), None, f"{CBT.ADVANCED_GREETINGS_UPDATE_FP_LOTS}:{offset}"))\
        .add(B(_("gr_to_gr"), None, f"{CBT.CATEGORY}:gr"))\
        .add(B(_("gr_to_mm"), None, CBT.MAIN2))
    return keyboard


def agr_lots_list(vertex: Vertex, offset: int) -> K:
    """
    Создает клавиатуру со списком лотов для приветственных сообщений. (lots:<offset>).

    :param vertex: объект Вертекса.
    :param offset: смещение списка лотов.

    :return: объект клавиатуры со списком лотов для приветственных сообщений.
    """
    keyboard = K()
    lots = vertex.AGR_CFG.sections()[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]
    if not lots and offset != 0:
        offset = 0
        lots = vertex.AGR_CFG.sections()[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]

    for lot_id in lots:
        lot = vertex.tg_profile.get_lot(lot_id)
        if lot:
            lot_title = lot.title
        else:
            lot_title = vertex.account.get_lot_fields(int(lot_id)).title_ru or lot_id
        keyboard.add(B(lot_title, None, f"{CBT.ADVANCED_GREETINGS_SELECT_LOT}:{lot_id}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.AD_BTNS_AMOUNT, len(lots),
                                      len(vertex.AGR_CFG.sections()), CBT.ADVANCED_GREETINGS_LOTS)

    keyboard.add(B(_("gr_to_gr"), None, f"{CBT.CATEGORY}:gr"))\
        .add(B(_("gr_to_mm"), None, CBT.MAIN2))
    return keyboard


def agr_lot_manage(vtx: Vertex, lot_id: str) -> K:
    """
    Генерирует клавиатуру управления лотом для приветственных сообщений (CBT.ADVANCED_GREETINGS_SELECT_LOT:<lot_id>).

    :param lot_id: id лота.

    :return: объект клавиатуры управления лотом для приветственных сообщений.
    """
    status = '🟢' if vtx.AGR_CFG.getboolean(lot_id, "enabled") else '🔴'
    return K()\
        .add(B(_("gr_greetings", status), None, f"{CBT.ADVANCED_GREETINGS_TOGGLE_STATUS}:{lot_id}"))\
        .add(B(_("gr_edit_greeting"), None, f"{CBT.EDIT_GREETINGS_TEXT}:{lot_id}"))\
        .add(B(_("gl_delete"), None, f"{CBT.ADVANCED_GREETINGS_DELETE_LOT}:{lot_id}"))\
        .add(B(_("gl_back"), None, f"{CBT.ADVANCED_GREETINGS_LOTS}:0"))


def order_confirm_reply_settings(c: Vertex):
    """
    Генерирует клавиатуру настроек ответа на подтверждение заказа (CBT.CATEGORY:orderConfirm).

    :param c: объект Вертекса.

    :return: объект клавиатуры настроек ответа на подтверждение заказа.
    """
    kb = K()\
        .add(B(_("oc_send_reply", bool_to_text(int(c.MAIN_CFG['OrderConfirm']['sendReply']))),
               None, f"{CBT.SWITCH}:OrderConfirm:sendReply"))\
        .add(B(_("oc_edit_message"), None, CBT.EDIT_ORDER_CONFIRM_REPLY_TEXT))\
        .add(B(_("gl_back"), None, CBT.MAIN2))
    return kb


def review_reply_settings(c: Vertex):
    """
    Генерирует клавиатуру настроек ответа на отзыв (CBT.CATEGORY:reviewReply).

    :param c: объект Вертекса.

    :return: объект клавиатуры настроек ответа на отзыв.
    """
    kb = K()
    for i in range(1, 6):
        kb.row(B(f"{'⭐' * i}", None, f"{CBT.SEND_REVIEW_REPLY_TEXT}:{i}"),
               B(f"{bool_to_text(int(c.MAIN_CFG['ReviewReply'][f'star{i}Reply']))}",
                 None, f"{CBT.SWITCH}:ReviewReply:star{i}Reply"),
               B(f"✏️", None, f"{CBT.EDIT_REVIEW_REPLY_TEXT}:{i}"))
    kb.add(B(_("gl_back"), None, CBT.MAIN2))
    return kb


def notifications_settings(c: Vertex, chat_id: int) -> K:
    """
    Генерирует клавиатуру настроек уведомлений (CBT.CATEGORY:telegram).

    :param c: объект Вертекса.
    :param chat_id: ID чата, в котором вызвана клавиатура.

    :return: объект клавиатуры настроек уведомлений.
    """
    p = f"{CBT.SWITCH_TG_NOTIFICATIONS}:{chat_id}"
    n = NotificationTypes

    def l(nt):
        return '🔔' if c.telegram.is_notification_enabled(chat_id, nt) else '🔕'

    kb = K()\
        .row(B(_("ns_new_msg", l(n.new_message)), None, f"{p}:{n.new_message}"),
             B(_("ns_cmd", l(n.command)), None, f"{p}:{n.command}"))\
        .row(B(_("ns_new_order", l(n.new_order)), None, f"{p}:{n.new_order}"),
             B(_("ns_order_confirmed", l(n.order_confirmed)), None, f"{p}:{n.order_confirmed}"))\
        .row(B(_("ns_lot_activate", l(n.lots_restore)), None, f"{p}:{n.lots_restore}"),
             B(_("ns_lot_deactivate", l(n.lots_deactivate)), None, f"{p}:{n.lots_deactivate}"))\
        .row(B(_("ns_delivery", l(n.delivery)), None, f"{p}:{n.delivery}"),
             B(_("ns_raise", l(n.lots_raise)), None, f"{p}:{n.lots_raise}"))\
        .add(B(_("ns_new_review", l(n.review)), None, f"{p}:{n.review}"))\
        .add(B(_("ns_bot_start", l(n.bot_start)), None, f"{p}:{n.bot_start}"))\
        .add(B(f"{l(n.pubg)} PUBG", None, f"{p}:{n.pubg}"))\
        .add(B(f"{l(n.products_alert)} Out of Stock", None, f"{p}:{n.products_alert}"))\
        .add(B(_("ns_other", l(n.other)), None, f"{p}:{n.other}"))\
        .add(B(_("gl_back"), None, CBT.MAIN))

    return kb


def announcements_settings(c: Vertex, chat_id: int):
    """
    Генерирует клавиатуру настроек уведомлений объявлений.

    :param c: объект Вертекса.
    :param chat_id: ID чата, в котором вызвана клавиатура.

    :return: объект клавиатуры настроек уведомлений объявлений.
    """
    p = f"{CBT.SWITCH_TG_NOTIFICATIONS}:{chat_id}"
    n = NotificationTypes

    def l(nt):
        return '🔔' if c.telegram.is_notification_enabled(chat_id, nt) else '🔕'

    kb = K()\
        .add(B(_("an_an", l(n.announcement)), None, f"{p}:{n.announcement}"))\
        .add(B(_("an_ad", l(n.ad)), None, f"{p}:{n.ad}"))
    return kb


def blacklist_settings(c: Vertex) -> K:
    """
    Генерирует клавиатуру настроек черного списка (CBT.CATEGORY:blockList).

    :param c: объект Вертекса.

    :return: объект клавиатуры настроек черного списка.
    """
    p = f"{CBT.SWITCH}:BlockList"

    def l(s):
        return '🟢' if c.MAIN_CFG["BlockList"].getboolean(s) else '🔴'

    kb = K()\
        .add(B(_("bl_autodelivery", l("blockDelivery")), None, f"{p}:blockDelivery"))\
        .add(B(_("bl_autoresponse", l("blockResponse")), None, f"{p}:blockResponse"))\
        .add(B(_("bl_new_msg_notifications", l("blockNewMessageNotification")), None, f"{p}:blockNewMessageNotification"))\
        .add(B(_("bl_new_order_notifications", l("blockNewOrderNotification")), None, f"{p}:blockNewOrderNotification"))\
        .add(B(_("bl_command_notifications", l("blockCommandNotification")), None, f"{p}:blockCommandNotification"))\
        .add(B(_("gl_back"), None, CBT.MAIN))
    return kb


def commands_list(c: Vertex, offset: int) -> K:
    """
    Генерирует клавиатуру со списком команд (CBT.CMD_LIST:<offset>).

    :param c: объект Вертекса.
    :param offset: смещение списка команд.

    :return: объект клавиатуры со списком команд.
    """
    kb = K()
    commands = c.RAW_AR_CFG.sections()[offset: offset + MENU_CFG.AR_BTNS_AMOUNT]
    if not commands and offset != 0:
        offset = 0
        commands = c.RAW_AR_CFG.sections()[offset: offset + MENU_CFG.AR_BTNS_AMOUNT]

    for index, cmd in enumerate(commands):
        #  CBT.EDIT_CMD:номер команды:смещение (для кнопки назад)
        kb.add(B(cmd, None, f"{CBT.EDIT_CMD}:{offset + index}:{offset}"))

    kb = add_navigation_buttons(kb, offset, MENU_CFG.AR_BTNS_AMOUNT, len(commands), len(c.RAW_AR_CFG.sections()), CBT.CMD_LIST)

    kb.add(B(_("ar_to_ar"), None, f"{CBT.CATEGORY}:ar"))\
        .add(B(_("ar_to_mm"), None, CBT.MAIN))
    return kb


def edit_command(c: Vertex, command_index: int, offset: int) -> K:
    """
    Генерирует клавиатуру изменения параметров команды (CBT.EDIT_CMD:<command_num>:<offset>).

    :param c: объект Вертекса.
    :param command_index: номер команды.
    :param offset: смещение списка команд.

    :return объект клавиатуры изменения параметров команды.
    """
    command = c.RAW_AR_CFG.sections()[command_index]
    command_obj = c.RAW_AR_CFG[command]
    kb = K()\
        .add(B(_("ar_edit_response"), None, f"{CBT.EDIT_CMD_RESPONSE_TEXT}:{command_index}:{offset}"))\
        .add(B(_("ar_edit_notification"), None, f"{CBT.EDIT_CMD_NOTIFICATION_TEXT}:{command_index}:{offset}"))\
        .add(B(_("ar_notification", bool_to_text(command_obj.get('telegramNotification'), '🔔', '🔕')),
               None, f"{CBT.SWITCH_CMD_NOTIFICATION}:{command_index}:{offset}"))\
        .add(B(_("gl_delete"), None, f"{CBT.DEL_CMD}:{command_index}:{offset}"))\
        .row(B(_("gl_back"), None, f"{CBT.CMD_LIST}:{offset}"),
             B(_("gl_refresh"), None, f"{CBT.EDIT_CMD}:{command_index}:{offset}"))
    return kb


def products_files_list(offset: int) -> K:
    """
    Генерирует клавиатуру со списком товарных файлов (CBT.PRODUCTS_FILES_LIST:<offset>).

    :param offset: смещение списка товарных файлов.

    :return: объект клавиатуры со списком товарных файлов.
    """
    keyboard = K()
    files = os.listdir("storage/products")[offset:offset + MENU_CFG.PF_BTNS_AMOUNT]
    if not files and offset != 0:
        offset = 0
        files = os.listdir("storage/products")[offset:offset + 5]

    for index, name in enumerate(files):
        amount = Utils.vertex_tools.count_products(f"storage/products/{name}")
        keyboard.add(B(f"{amount} {_('gl_pcs')}, {name}", None, f"{CBT.EDIT_PRODUCTS_FILE}:{offset + index}:{offset}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.PF_BTNS_AMOUNT, len(files),
                                      len(os.listdir("storage/products")), CBT.PRODUCTS_FILES_LIST)

    keyboard.add(B(_("ad_to_ad"), None, f"{CBT.CATEGORY}:ad"))\
        .add(B(_("ad_to_mm"), None, CBT.MAIN))
    return keyboard


def products_file_edit(file_number: int, offset: int, confirmation: bool = False)\
        -> K:
    """
    Генерирует клавиатуру изменения товарного файла (CBT.EDIT_PRODUCTS_FILE:<file_index>:<offset>).

    :param file_number: номер файла.
    :param offset: смещение списка товарных файлов.
    :param confirmation: включить ли в клавиатуру подтверждение удаления файла.

    :return: объект клавиатуры изменения товарного файла.
    """
    keyboard = K()\
        .add(B(_("gf_add_goods"), None, f"{CBT.ADD_PRODUCTS_TO_FILE}:{file_number}:{file_number}:{offset}:0"))\
        .add(B(_("gf_download"), None, f"download_products_file:{file_number}:{offset}"))
    if not confirmation:
        keyboard.add(B(_("gl_delete"), None, f"del_products_file:{file_number}:{offset}"))
    else:
        keyboard.row(B(_("gl_yes"), None, f"confirm_del_products_file:{file_number}:{offset}"),
                     B(_("gl_no"), None, f"{CBT.EDIT_PRODUCTS_FILE}:{file_number}:{offset}"))
    keyboard.row(B(_("gl_back"), None, f"{CBT.PRODUCTS_FILES_LIST}:{offset}"),
                 B(_("gl_refresh"), None, f"{CBT.EDIT_PRODUCTS_FILE}:{file_number}:{offset}"))
    return keyboard


def lots_list(vertex: Vertex, offset: int) -> K:
    """
    Создает клавиатуру со списком лотов с автовыдачей. (lots:<offset>).

    :param vertex: объект Вертекса.
    :param offset: смещение списка лотов.

    :return: объект клавиатуры со списком лотов с автовыдачей.
    """
    keyboard = K()
    lots = vertex.AD_CFG.sections()[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]
    if not lots and offset != 0:
        offset = 0
        lots = vertex.AD_CFG.sections()[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]

    for index, lot in enumerate(lots):
        keyboard.add(B(lot, None, f"{CBT.EDIT_AD_LOT}:{offset + index}:{offset}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.AD_BTNS_AMOUNT, len(lots),
                                      len(vertex.AD_CFG.sections()), CBT.AD_LOTS_LIST)

    keyboard.add(B(_("ad_to_ad"), None, f"{CBT.CATEGORY}:ad"))\
        .add(B(_("ad_to_mm"), None, CBT.MAIN))
    return keyboard


def funpay_lots_list(c: Vertex, offset: int):
    """
    Генерирует клавиатуру со списком лотов текущего профиля (funpay_lots:<offset>).

    :param c: объект Вертекса.
    :param offset: смещение списка слотов.

    :return: объект клавиатуры со списком лотов текущего профиля.
    """
    keyboard = K()
    lots = c.tg_profile.get_common_lots()
    lots = lots[offset: offset + MENU_CFG.FP_LOTS_BTNS_AMOUNT]
    if not lots and offset != 0:
        offset = 0
        lots = c.tg_profile.get_common_lots()[offset: offset + MENU_CFG.FP_LOTS_BTNS_AMOUNT]

    for index, lot in enumerate(lots):
        keyboard.add(B(lot.description, None, f"{CBT.ADD_AD_TO_LOT}:{offset + index}:{offset}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.FP_LOTS_BTNS_AMOUNT, len(lots),
                                      len(c.tg_profile.get_common_lots()), CBT.FP_LOTS_LIST)

    keyboard.row(B(_("fl_manual"), None, f"{CBT.ADD_AD_TO_LOT_MANUALLY}:{offset}"),
                 B(_("gl_refresh"), None, f"update_funpay_lots:{offset}"))\
        .add(B(_("ad_to_ad"), None, f"{CBT.CATEGORY}:ad"))\
        .add(B(_("ad_to_mm"), None, CBT.MAIN))
    return keyboard


def edit_lot(c: Vertex, lot_number: int, offset: int) -> K:
    """
    Генерирует клавиатуру изменения лота (CBT.EDIT_AD_LOT:<lot_num>:<offset>).

    :param c: экземпляр Вертекса.
    :param lot_number: номер лота.
    :param offset: смещение списка слотов.

    :return: объект клавиатуры изменения лота.
    """
    lot = c.AD_CFG.sections()[lot_number]
    lot_obj = c.AD_CFG[lot]
    file_name = lot_obj.get("productsFileName")
    kb = K()\
        .add(B(_("ea_edit_delivery_text"),  None, f"{CBT.EDIT_LOT_DELIVERY_TEXT}:{lot_number}:{offset}"))
    if not file_name:
        kb.add(B(_("ea_link_goods_file"), None, f"{CBT.BIND_PRODUCTS_FILE}:{lot_number}:{offset}"))
    else:
        if file_name not in os.listdir("storage/products"):
            with open(f"storage/products/{file_name}", "w", encoding="utf-8"):
                pass
        file_number = os.listdir("storage/products").index(file_name)

        kb.row(B(_("ea_link_goods_file"), None, f"{CBT.BIND_PRODUCTS_FILE}:{lot_number}:{offset}"),
               B(_("gf_add_goods"), None, f"{CBT.ADD_PRODUCTS_TO_FILE}:{file_number}:{lot_number}:{offset}:1"))

    p = {
        "ad": (c.MAIN_CFG["FunPay"].getboolean("autoDelivery"), "disable"),
        "md": (c.MAIN_CFG["FunPay"].getboolean("multiDelivery"), "disableMultiDelivery"),
        "ares": (c.MAIN_CFG["FunPay"].getboolean("autoRestore"), "disableAutoRestore"),
        "adis": (c.MAIN_CFG["FunPay"].getboolean("autoDisable"), "disableAutoDisable"),
    }
    info, sl, dis = f"{lot_number}:{offset}", "switch_lot", CBT.PARAM_DISABLED

    def l(s):
        return '⚪' if not p[s][0] else '🔴' if lot_obj.getboolean(p[s][1]) else '🟢'

    kb.row(B(_("ea_delivery", l("ad")), None, f"{f'{sl}:disable:{info}' if p['ad'][0] else dis}"),
           B(_("ea_multidelivery", l("md")), None, f"{f'{sl}:disableMultiDelivery:{info}' if p['md'][0] else dis}"))\
        .row(B(_("ea_restore", l("ares")), None, f"{f'{sl}:disableAutoRestore:{info}' if p['ares'][0] else dis}"),
             B(_("ea_deactivate", l("adis")), None, f"{f'{sl}:disableAutoDisable:{info}' if p['adis'][0] else dis}"))\
        .row(B(_("ea_test"), None, f"test_auto_delivery:{info}"),
             B(_("gl_delete"), None, f"{CBT.DEL_AD_LOT}:{info}"))\
        .row(B(_("gl_back"), None, f"{CBT.AD_LOTS_LIST}:{offset}"),
             B(_("gl_refresh"), None, f"{CBT.EDIT_AD_LOT}:{info}"))
    return kb


# Прочее
def new_order(order_id: str, username: str, node_id: int,
              confirmation: bool = False, no_refund: bool = False) -> K:
    """
    Генерирует клавиатуру для сообщения о новом заказе.

    :param order_id: ID заказа (без #).
    :param username: никнейм покупателя.
    :param node_id: ID чата с покупателем.
    :param confirmation: заменить ли кнопку "Вернуть деньги" на подтверждение "Да" / "Нет"?
    :param no_refund: убрать ли кнопки, связанные с возвратом денег?

    :return: объект клавиатуры для сообщения о новом заказе.
    """
    kb = K()
    if not no_refund:
        if confirmation:
            kb.row(B(_("gl_yes"), None, f"{CBT.REFUND_CONFIRMED}:{order_id}:{node_id}:{username}"),
                   B(_("gl_no"), None, f"{CBT.REFUND_CANCELLED}:{order_id}:{node_id}:{username}"))
        else:
            kb.add(B(_("ord_refund"), None, f"{CBT.REQUEST_REFUND}:{order_id}:{node_id}:{username}"))

    kb.add(B(_("ord_open"), url=f"https://funpay.com/orders/{order_id}/"))\
        .row(B(_("ord_answer"), None, f"{CBT.SEND_FP_MESSAGE}:{node_id}:{username}"),
             B(_("ord_templates"), None, f"{CBT.TMPLT_LIST_ANS_MODE}:0:{node_id}:{username}:2:{order_id}:{1 if no_refund else 0}"))
    return kb


def reply(node_id: int, username: str, again: bool = False, extend: bool = False) -> K:
    """
    Генерирует клавиатуру для отправки сообщения в чат FunPay.

    :param node_id: ID переписки, в которую нужно отправить сообщение.
    :param username: никнейм пользователя, с которым ведется переписка.
    :param again: заменить текст "Отправить" на "Отправить еще"?
    :param extend: добавить ли кнопку "Расширить"?

    :return: объект клавиатуры для отправки сообщения в чат FunPay.
    """
    bts = [B(_("msg_reply2") if again else _("msg_reply"), None, f"{CBT.SEND_FP_MESSAGE}:{node_id}:{username}"),
           B(_("msg_templates"), None, f"{CBT.TMPLT_LIST_ANS_MODE}:0:{node_id}:{username}:{int(again)}:{int(extend)}")]
    if extend:
        bts.append(B(_("msg_more"), None, f"{CBT.EXTEND_CHAT}:{node_id}:{username}"))
    bts.append(B(f"🌐 {username}", url=f"https://funpay.com/chat/?node={node_id}"))
    kb = K()\
        .row(*bts)
    return kb


def templates_list(c: Vertex, offset: int) -> K:
    """
    Генерирует клавиатуру со списком шаблонов ответов. (CBT.TMPLT_LIST:<offset>).

    :param c: экземпляр Вертекса.
    :param offset: смещение списка шаблонов.

    :return: объект клавиатуры со списком шаблонов ответов.
    """
    kb = K()
    templates = c.telegram.answer_templates[offset: offset + MENU_CFG.TMPLT_BTNS_AMOUNT]
    if not templates and offset != 0:
        offset = 0
        templates = c.telegram.answer_templates[offset: offset + MENU_CFG.TMPLT_BTNS_AMOUNT]

    for index, tmplt in enumerate(templates):
        kb.add(B(tmplt, None, f"{CBT.EDIT_TMPLT}:{offset + index}:{offset}"))

    kb = add_navigation_buttons(kb, offset, MENU_CFG.TMPLT_BTNS_AMOUNT, len(templates),
                                len(c.telegram.answer_templates), CBT.TMPLT_LIST)
    kb.add(B(_("tmplt_add"), None, f"{CBT.ADD_TMPLT}:{offset}"))\
        .add(B(_("gl_back"), None, CBT.MAIN))
    return kb


def edit_template(c: Vertex, template_index: int, offset: int) -> K:
    """
    Генерирует клавиатуру изменения шаблона ответа (CBT.EDIT_TMPLT:<template_index>:<offset>).

    :param c: экземпляр Вертекса.
    :param template_index: числовой индекс шаблона ответа.
    :param offset: смещение списка шаблонов ответа.

    :return: объект клавиатуры изменения шаблона ответа.
    """
    kb = K() \
        .add(B(_("gl_delete"), None, f"{CBT.DEL_TMPLT}:{template_index}:{offset}"))\
        .add(B(_("gl_back"), None, f"{CBT.TMPLT_LIST}:{offset}"))
    return kb


def templates_list_ans_mode(c: Vertex, offset: int, node_id: int, username: str, prev_page: int,
                            extra: list | None = None):
    """
    Генерирует клавиатуру со списком шаблонов ответов.
    (CBT.TMPLT_LIST_ANS_MODE:{offset}:{node_id}:{username}:{prev_page}:{extra}).


    :param c: объект Вертекса.
    :param offset: смещение списка шаблонов ответа.
    :param node_id: ID чата, в который нужно отправить шаблон.
    :param username: никнейм пользователя, с которым ведется переписка.
    :param prev_page: предыдущая страница.
    :param extra: доп данные для пред. страницы.

    :return: объект клавиатуры со списком шаблонов ответов.
    """

    kb = K()
    templates = c.telegram.answer_templates[offset: offset + MENU_CFG.TMPLT_BTNS_AMOUNT]
    extra_str = ":" + ":".join(str(i) for i in extra) if extra else ""

    if not templates and offset != 0:
        offset = 0
        templates = c.telegram.answer_templates[offset: offset + MENU_CFG.TMPLT_BTNS_AMOUNT]

    for index, tmplt in enumerate(templates):
        kb.add(B(tmplt.replace("$username", username),
                 None, f"{CBT.SEND_TMPLT}:{offset + index}:{node_id}:{username}:{prev_page}{extra_str}"))

    extra_list = [node_id, username, prev_page]
    extra_list.extend(extra)
    kb = add_navigation_buttons(kb, offset, MENU_CFG.TMPLT_BTNS_AMOUNT, len(templates),
                                len(c.telegram.answer_templates), CBT.TMPLT_LIST_ANS_MODE,
                                extra_list)

    if prev_page == 0:
        kb.add(B(_("gl_back"), None, f"{CBT.BACK_TO_REPLY_KB}:{node_id}:{username}:0{extra_str}"))
    elif prev_page == 1:
        kb.add(B(_("gl_back"), None, f"{CBT.BACK_TO_REPLY_KB}:{node_id}:{username}:1{extra_str}"))
    elif prev_page == 2:
        kb.add(B(_("gl_back"), None, f"{CBT.BACK_TO_ORDER_KB}:{node_id}:{username}{extra_str}"))
    return kb


def dumping_lot_panel(vtx: Vertex, lot_id: str, subcat_id: int) -> K:
    """
    Генерирует клавиатуру панели управления демпингом лота.
    """
    def l(s):
        return ('🟢' if vtx.ADUMP_CFG.getboolean(lot_id, s) else '🔴') if s in vtx.ADUMP_CFG[lot_id] else '🔴'
    
    return K()\
        .row(
            B(_("gs_auto_dumping", l("enabled")), None, f"{CBT.EDIT_AUTO_DUMPING_LOT_STATUS}:{lot_id}"),
            B(_("gs_toggle_fake_price", l("fakePrice")), None, f"{CBT.ADUMP_TOGGLE_FAKE_PRICE}:{lot_id}")
        )\
        .add(B(l("static") + " Статичная цена", None, f"{CBT.ADUMP_TOGGLE_STATIC}:{lot_id}"))\
        .row(
            B(_("btn_toggle_only_online", l("only_online")), None, f"{CBT.EDIT_AUTO_DUMPING_ONLY_ONLINE}:{lot_id}"),
            B(_("btn_toggle_only_autodelivery", l("only_autodelivery")), None, f"{CBT.EDIT_AUTO_DUMPING_ONLY_AUTODELIVERY}:{lot_id}")
        )\
        .row(
            B(_("btn_edit_adump_percent"), None, f"{CBT.EDIT_AUTO_DUMPING_PERCENT}:{lot_id}"),
            B(_("btn_edit_adump_filter"), None, f"{CBT.EDIT_AUTO_DUMPING_RE}:{lot_id}")
        )\
        .row(
            B(_("btn_edit_adump_max_limit"), None, f"{CBT.EDIT_AUTO_DUMPING_MAX_LIMIT}:{lot_id}"),
            B(_("btn_edit_adump_min_limit"), None, f"{CBT.EDIT_AUTO_DUMPING_MIN_LIMIT}:{lot_id}")
        )\
        .row(
            B("✏️ Закупочная цена", None, f"{CBT.ADUMP_EDIT_LOT_PRODUCT_PRICE}:{lot_id}"),
            B("✏️ Наценка", None, f"{CBT.ADUMP_EDIT_LOT_MARKUP}:{lot_id}")
        )\
        .row(
            B("✏️ Реальная цена", None, f"{CBT.ADUMP_EDIT_LOT_REAL_PRICE}:{lot_id}"),
        )\
        .add(B(_("gl_delete"), None, f"{CBT.DELETE_AUTO_DUMPING_LOT}:{lot_id}"))\
        .add(B(_("gl_back"), None, f"{CBT.ADUMP_LOTS_LIST}:0:{subcat_id}"))
        


def adump_lots_categories(vtx: Vertex, offset) -> K:
    keyboard = K()
    
    all_subcats = []
    adump_lots = vtx.ADUMP_CFG.sections()
    funpay_categories = vtx.tg_profile.get_sorted_lots(2)
    for subcat, lots in funpay_categories.items():
        if any(str(lot) in adump_lots for lot in lots):
            all_subcats.append(subcat)
    
    subcats = all_subcats[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]
    if not subcats and offset != 0:
        offset = 0
        subcats = all_subcats[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]
    
    for subcat in subcats:
        keyboard.add(B(subcat.fullname, None, f"{CBT.ADUMP_LOTS_LIST}:0:{subcat.id}"))
    
    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.AD_BTNS_AMOUNT, len(subcats),
                                      len(all_subcats), CBT.ADUMP_CATEGORIES_LIST)
    
    keyboard.add(B(_("adump_to_adump"), None, f"{CBT.CATEGORY}:adp"))\
        .add(B(_("adump_to_mm"), None, CBT.MAIN2))
    
    return keyboard


def adump_lots_list(vertex: Vertex, offset: int, subcat_id: int) -> K:
    """
    Создает клавиатуру со списком лотов с авто-демпингом. (lots:<offset>).

    :param vertex: объект Вертекса.
    :param offset: смещение списка лотов.
    :param subcat_id: ID подкатегории.

    :return: объект клавиатуры со списком лотов с авто-демпингом.
    """
    keyboard = K()
    keyboard.add(B("✏️ Изменить наценку для категории", None, f"{CBT.ADUMP_EDIT_CATEGORY_MARKUP}:{subcat_id}"))
    category_page = vertex.account.get_trade_page_lots(SubCategoryTypes.COMMON, subcat_id)
    category_lots = [str(lot.id) for lot in category_page]
    adump_lots = [lot for lot in vertex.ADUMP_CFG.sections() if lot in category_lots]
    
    lots = adump_lots[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]
    if not lots and offset != 0:
        offset = 0
        lots = adump_lots[offset: offset + MENU_CFG.AD_BTNS_AMOUNT]

    for lot_id in lots:
        lot = vertex.profile.get_lot(lot_id)
        if lot:
            lot_title = lot.title
        else:
            lot_title = (vertex.account.get_lot_fields(int(lot_id))).title_ru or lot_id
        keyboard.add(B(lot_title, None, f"{CBT.EDIT_ADUMP_LOT}:{lot_id}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.AD_BTNS_AMOUNT, len(lots),
                                      len(adump_lots), CBT.ADUMP_LOTS_LIST, extra=[subcat_id])

    keyboard.add(B(_("gl_back"), None, f"{CBT.ADUMP_CATEGORIES_LIST}:0"))\
        .add(B(_("adump_to_adump"), None, f"{CBT.CATEGORY}:adp"))\
        .add(B(_("adump_to_mm"), None, CBT.MAIN2))
    return keyboard


def back_to_adump_lot(lot_id: str) -> K:
    """
    Генерирует клавиатуру для возврата к управлению демпингом лота.
    """
    return K().add(B(_("gl_back"), None, f"{CBT.EDIT_ADUMP_LOT}:{lot_id}"))


def adump_funpay_lots_list(vtx: Vertex, offset: int):
    """
    Генерирует клавиатуру со списком лотов текущего профиля (adump_funpay_lots:<offset>).

    :param c: объект Вертекса.
    :param offset: смещение списка слотов.

    :return: объект клавиатуры со списком лотов текущего профиля.
    """
    keyboard = K()
    vtx.profile
    lots = vtx.tg_profile.get_lots()
    adump_lots = vtx.ADUMP_CFG.sections()
    lots = [lot for lot in lots if str(lot.id) not in adump_lots]
    
    lots = lots[offset: offset + MENU_CFG.FP_LOTS_BTNS_AMOUNT]
    if not lots and offset != 0:
        offset = 0
        lots = vtx.tg_profile.get_lots()[offset: offset + MENU_CFG.FP_LOTS_BTNS_AMOUNT]

    for lot in lots:
        keyboard.add(B(lot.description, None, f"{CBT.SELECT_FUNPAY_LOT_TO_ADMUMP}:{lot.id}"))

    keyboard = add_navigation_buttons(keyboard, offset, MENU_CFG.FP_LOTS_BTNS_AMOUNT, len(lots),
                                      len(vtx.tg_profile.get_lots()), CBT.ADD_ADUMP_LOT)

    keyboard.row(B(_("fl_manual"), None, f"{CBT.ADD_ADUMP_LOT_MANUALLY}"),
                 B(_("gl_refresh"), None, f"{CBT.UPDATE_ADUMP_FUNPAY_LOTS}:{offset}"))\
        .add(B(_("adump_to_adump"), None, f"{CBT.CATEGORY}:adp"))\
        .add(B(_("adump_to_mm"), None, CBT.MAIN2))
    return keyboard