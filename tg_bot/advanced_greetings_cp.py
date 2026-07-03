"""
В данном модуле описаны функции для ПУ конфига продаинутых приветсвеных сообщений.
Модуль реализован в виде плагина.
"""

from __future__ import annotations
import logging
from typing import TYPE_CHECKING

from telebot.types import Message, CallbackQuery

if TYPE_CHECKING:
    from vertex import Vertex
from tg_bot import keyboards as kb, static_keyboards as skb, CBT
from tg_bot.utils import escape
from locales.localizer import Localizer


logger = logging.getLogger("TGBot")
localizer = Localizer()
_ = localizer.translate


def init_advanced_greetings_cp(vtx: Vertex, *args):
    tg = vtx.telegram
    bot = tg.bot


    def lot_panel(lot_id: str) -> dict:
        """
        Возвращает панель управления лотом.
        """
        enabled = "✅" if vtx.AGR_CFG.getboolean(lot_id, "enabled") else "❌"
        text = escape(vtx.AGR_CFG.get(lot_id, "greetingsText"))

        lot = vtx.tg_profile.get_lot(lot_id)
        lot_titile = lot.description if lot else (vtx.account.get_lot_fields(int(lot_id)))

        return {
            "text": _("agr_lot_text", lot_id, lot_titile, enabled, text),
            "reply_markup": kb.agr_lot_manage(vtx, lot_id)
        }


    def add_lot(lot_id: str) -> bool:
        """
        Добавляет лот в конфиг приветствий.
        """
        sections = vtx.AGR_CFG.sections()
        if lot_id in sections:
            return False

        vtx.AGR_CFG.add_section(lot_id)
        vtx.AGR_CFG.set(lot_id, "enabled", "1")
        vtx.AGR_CFG.set(lot_id, "greetingsText", "Привет!")

        vtx.save_config(vtx.AGR_CFG, "configs/advanced_greetings.cfg")
        logger.info(_("agr_linked", lot_id))
        return True


    def add_lot_act(c: CallbackQuery):
        """
        Открывает меню добавления лота с приветствием.
        """
        offset = int(c.data.split(":")[1])
        bot.edit_message_text(_("desc_agr_fp_lot_list", vtx.last_telegram_lots_update.strftime("%d.%m.%Y %H:%M:%S")),
                              c.message.chat.id, c.message.id, reply_markup=kb.agr_funpay_lots_list(vtx, offset))


    def update_fp_lots_list(c: CallbackQuery):
        """
        Обновляет список лотов FunPay.
        """
        offset = int(c.data.split(":")[1])
        new_msg = bot.send_message(c.message.chat.id, _("ad_updating_lots_list"))
        bot.answer_callback_query(c.id)
        result = vtx.update_lots_and_categories()
        if not result:
            bot.edit_message_text(_("ad_lots_list_updating_err"), new_msg.chat.id, new_msg.id)
            return
        bot.delete_message(new_msg.chat.id, new_msg.id)
        c.data = f"{CBT.ADVANCED_GREETINGS_FUNPAY_LOTS}:{offset}"
        add_lot_act(c)


    def select_funpay_lot(c: CallbackQuery):
        """
        Обрабатывает выбор лота с FunPay.
        """
        lot_id = c.data.split(":")[1]
        success = add_lot(lot_id)
        if not success:
            bot.send_message(c.message.chat.id, _("agr_lot_exists", lot_id))
            return bot.answer_callback_query(c.id)
        
        message_data = lot_panel(lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)


    def act_add_lot_manually(c: CallbackQuery):
        """
        Открывает меню ввода ссылки или id лота.
        """
        bot.send_message(c.message.chat.id, _("agr_input_lot_url_or_id"), reply_markup=skb.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, c.message.id, c.from_user.id, "agr_input_lot", {"mid": c.message.id})


    def input_lot(m: Message):
        """
        Обрабатывает ввод ссылки или id лота.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        query = m.text
        if query.startswith("https://funpay.com/lots/offer?id="):
            lot_id = query.split("=")[1]
        elif query.isdigit():
            lot_id = query
        else:
            bot_m = bot.send_message(m.chat.id, _("agr_invalid_lot_id"), reply_markup=skb.CLEAR_STATE_BTN())
            tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, "agr_input_lot", {"mid": bot_m.message_id})
            return

        try:
            vtx.account.get_lot_fields(int(lot_id))
        except AttributeError:
            bot_m = bot.send_message(m.chat.id, _("agr_lot_not_found", lot_id), reply_markup=skb.CANCEL_ADUMP())
            tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, "agr_input_lot", {"mid": bot_m.message_id})
            return

        success = add_lot(lot_id)
        if not success:
            bot_m = bot.send_message(m.chat.id, _("agr_lot_exists", lot_id), reply_markup=skb.CANCEL_ADUMP())
            tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, "agr_input_lot", {"mid": bot_m.message_id})
            return

        tg.clear_state(m.chat.id, m.from_user.id)
        message_data = lot_panel(lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)


    def open_agr_lots_list(c: CallbackQuery):
        """
        Открывает список лотов с приветствием.
        """
        offset = int(c.data.split(":")[1])
        bot.edit_message_text(_("agr_list_desc"), c.message.chat.id, c.message.id,
                              reply_markup=kb.agr_lots_list(vtx, offset))


    def agr_open_edit_lot(c: CallbackQuery):
        """
        Открывает панель редактирования приветствия лота.
        """
        tg.clear_state(c.message.chat.id, c.from_user.id)
        lot_id = c.data.split(":")[1]
        if lot_id not in vtx.AGR_CFG.sections():
            return bot.answer_callback_query(c.id)

        message_data = lot_panel(lot_id)
        message_data.update({"chat_id": c.message.chat.id, "message_id": c.message.id})

        bot.edit_message_text(**message_data)


    def toggle_gr_state(c: CallbackQuery):
        """
        Переключает состояние приветствия лота.
        """
        lot_id = c.data.split(":")[1]
        enabled = not vtx.AGR_CFG.getboolean(lot_id, "enabled")
        vtx.AGR_CFG.set(lot_id, "enabled", str(int(enabled)))
        vtx.save_config(vtx.AGR_CFG, "configs/advanced_greetings.cfg")

        message_data = lot_panel(lot_id)
        message_data.update({"chat_id": c.message.chat.id, "message_id": c.message.id})
        bot.edit_message_text(**message_data)
        logger.info(_("log_state_changed", c.from_user.username, c.from_user.id, lot_id, enabled))


    def delete_agr_lot(c: CallbackQuery):
        """
        Удаляет лот из конфига приветствий.
        """
        lot_id = c.data.split(":")[1]
        vtx.AGR_CFG.remove_section(lot_id)
        vtx.save_config(vtx.AGR_CFG, "configs/advanced_greetings.cfg")
        bot.edit_message_text(_("agr_list_desc"), c.message.chat.id, c.message.id,
                              reply_markup=kb.agr_lots_list(vtx, 0))
        logger.info(_("log_lot_deleted", c.from_user.username, c.from_user.id, lot_id))


    def act_edit_greetings_text(c: CallbackQuery):
        lot_id = c.data.split(":")[1]

        variables = ["v_date", "v_date_text", "v_full_date_text", "v_time", "v_full_time", "v_username",
                     "v_message_text", "v_chat_id", "v_photo"]
        text = f"{_('v_edit_greeting_text')}\n\n{_('v_list')}:\n" + "\n".join(_(i) for i in variables)
        result = bot.send_message(c.message.chat.id, text, reply_markup=skb.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, result.id, c.from_user.id, CBT.EDIT_GREETINGS_TEXT, {"lot_id": lot_id})
        bot.answer_callback_query(c.id)


    def edit_greetings_text(m: Message):
        state = tg.get_state(m.chat.id, m.from_user.id)
        tg.clear_state(m.chat.id, m.from_user.id, True)

        lot = state['data']['lot_id']
        if lot == "default":
            vtx.MAIN_CFG["Greetings"]["greetingsText"] = m.text
            vtx.save_config(vtx.MAIN_CFG, "configs/_main.cfg")
            logger.info(_("log_default_greeting_changed", m.from_user.username, m.from_user.id, m.text))
            bot.send_message(m.chat.id, _("desc_gr", escape(m.text)), reply_markup=kb.greeting_settings(vtx))
        elif lot in vtx.AGR_CFG.sections():
            vtx.AGR_CFG.set(lot, "greetingsText", m.text)
            vtx.save_config(vtx.AGR_CFG, "configs/advanced_greetings.cfg")
            logger.info(_("log_greeting_changed", m.from_user.username, m.from_user.id, lot, m.text))
            message_data = lot_panel(lot)
            message_data["chat_id"] = m.chat.id
            bot.send_message(**message_data)
        else:
            return


    tg.cbq_handler(add_lot_act, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_FUNPAY_LOTS}:"))
    tg.cbq_handler(update_fp_lots_list, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_UPDATE_FP_LOTS}:"))
    tg.cbq_handler(select_funpay_lot, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_SELECT_FP_LOT}:"))
    tg.cbq_handler(act_add_lot_manually, lambda c: c.data == CBT.ADVANCED_GREETINGS_ADD_MANUALLY)
    tg.msg_handler(input_lot, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, "agr_input_lot"))

    tg.cbq_handler(open_agr_lots_list, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_LOTS}:"))
    tg.cbq_handler(agr_open_edit_lot, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_SELECT_LOT}:"))

    tg.cbq_handler(toggle_gr_state, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_TOGGLE_STATUS}:"))
    tg.cbq_handler(delete_agr_lot, lambda c: c.data.startswith(f"{CBT.ADVANCED_GREETINGS_DELETE_LOT}:"))

    tg.cbq_handler(act_edit_greetings_text, lambda c: c.data.startswith(f"{CBT.EDIT_GREETINGS_TEXT}:"))
    tg.msg_handler(edit_greetings_text,
                        func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.EDIT_GREETINGS_TEXT))
    

BIND_TO_PRE_INIT = [init_advanced_greetings_cp]