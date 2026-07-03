"""
В данном модуле описаны функции для ПУ конфига авто-демпинга.
Модуль реализован в виде плагина.
"""

from __future__ import annotations
import logging
from typing import TYPE_CHECKING
import re

from telebot.types import Message, CallbackQuery

if TYPE_CHECKING:
    from vertex import Vertex
from tg_bot import keyboards as kb, static_keyboards as skb, CBT
from locales.localizer import Localizer
from FunPayAPI.common.enums import SubCategoryTypes


logger = logging.getLogger("TGBot")
localizer = Localizer()
_ = localizer.translate


def init_auto_dumping_cp(vtx: Vertex, *args):
    tg = vtx.telegram
    bot = tg.bot


    def lot_panel(vtx: Vertex, lot_id: str) -> dict:
        """
        Возвращает панель управления лотом с авто-демпингом.
        """
        enabled = "✅" if vtx.ADUMP_CFG.getboolean(lot_id, "enabled") else "❌"
        only_online = "✅" if vtx.ADUMP_CFG.getboolean(lot_id, "only_online") else "❌"
        only_autodelivery = "✅" if vtx.ADUMP_CFG.getboolean(lot_id, "only_autodelivery") else "❌"
        dunping_percent = vtx.ADUMP_CFG.get(lot_id, "dumping_percent")
        max_limit = vtx.ADUMP_CFG.get(lot_id, "max_limit") or "❌"
        lots_filter = vtx.ADUMP_CFG.get(lot_id, "lots_filter") or "Не установлено"
        static = "✅" if vtx.ADUMP_CFG.getboolean(lot_id, "static") else "❌"

        lot_fields = vtx.account.get_lot_fields(int(lot_id))
        lot = vtx.profile.get_lot(lot_id)
        lot_title = lot_fields.title_ru or (lot.title if lot else lot_id)
            
        try:
            rate = vtx.MAIN_CFG['FunPay'].getfloat("rate") if vtx.account.currency == "RUB" else 1
        except:
            rate = None if vtx.account.currency == "RUB" else 1
            
        withdraw_comission = 97 if vtx.account.currency == "RUB" else 94
        product_price_raw = vtx.ADUMP_CFG.get(lot_id, "product_price")
        markup_raw = vtx.ADUMP_CFG.get(lot_id, "markup")
        min_raw = vtx.ADUMP_CFG.get(lot_id, "min_limit")
        if not min_raw and all([product_price_raw, markup_raw, rate]):
            comission_percent = 100 - ((lot_fields.price / lot_fields.table_price) * 100)
            markup = 1 + (float(markup_raw) / 100)
            min_limit = round(float(product_price_raw) * rate * markup / withdraw_comission * 100 / (100 - comission_percent) * 100, 2)
        else:
            min_limit = min_raw or "❌"

        product_price = product_price_raw or "❌"
        markup = markup_raw or "❌"
        fake_price = ("✅" if vtx.ADUMP_CFG.getboolean(lot_id, "fakePrice") else "❌") if ("fakePrice" in vtx.ADUMP_CFG[lot_id]) else "❌"
        real_price = vtx.ADUMP_CFG.get(lot_id, "realPrice") if ("realPrice" in vtx.ADUMP_CFG[lot_id]) else "❌"
        
        return {
            "text": _(
                "adump_panel_text",
                lot_id,
                lot_title,
                enabled,
                only_online,
                only_autodelivery,
                lot_id,
                dunping_percent,
                max_limit,
                min_limit,
                lots_filter,
                product_price,
                markup,
                static,
                fake_price,
                real_price,
            ),
            "reply_markup": kb.dumping_lot_panel(vtx, lot_id, int(lot_fields.fields['node_id'])),
        }


    def add_lot(vtx: Vertex, lot_id: str, lot_name: str) -> bool:
        """
        Добавляет лот с авто-выполнением.
        """
        sections = vtx.ADUMP_CFG.sections()
        if lot_id in sections:
            return False

        vtx.ADUMP_CFG.add_section(lot_id)
        vtx.ADUMP_CFG.set(lot_id, "name", lot_name)
        vtx.ADUMP_CFG.set(lot_id, "enabled", "1")
        vtx.ADUMP_CFG.set(lot_id, "only_online", "0")
        vtx.ADUMP_CFG.set(lot_id, "only_autodelivery", "0")
        vtx.ADUMP_CFG.set(lot_id, "dumping_percent", "1.0")
        vtx.ADUMP_CFG.set(lot_id, "max_limit", "")
        vtx.ADUMP_CFG.set(lot_id, "min_limit", "")
        vtx.ADUMP_CFG.set(lot_id, "lots_filter", "")
        vtx.ADUMP_CFG.set(lot_id, "product_price", "")
        vtx.ADUMP_CFG.set(lot_id, "markup", "")
        vtx.ADUMP_CFG.set(lot_id, "static", "0")
        vtx.ADUMP_CFG.set(lot_id, "fakePrice", "0")
        vtx.ADUMP_CFG.set(lot_id, "realPrice", "")

        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        logger.info(_("adump_linked", lot_id))
        return True


    def add_lot_act(c: CallbackQuery):
        """
        Открывает меню добавления лота с авто-демпингом.
        """
        offset = int(c.data.split(":")[1])
        bot.edit_message_text(_("desc_adump_fp_lot_list", vtx.last_telegram_lots_update.strftime("%d.%m.%Y %H:%M:%S")),
                              c.message.chat.id, c.message.id, reply_markup=kb.adump_funpay_lots_list(vtx, offset))


    def update_fp_lots_list(c: CallbackQuery):
        offset = int(c.data.split(":")[1])
        new_msg = bot.send_message(c.message.chat.id, _("ad_updating_lots_list"))
        bot.answer_callback_query(c.id)
        result = vtx.update_lots_and_categories()
        if not result:
            bot.edit_message_text(_("ad_lots_list_updating_err"), new_msg.chat.id, new_msg.id)
            return
        bot.delete_message(new_msg.chat.id, new_msg.id)
        c.data = f"{CBT.ADUMP_FUNPAY_LOTS_LIST}:{offset}"
        add_lot_act(c)


    def select_funpay_lot(c: CallbackQuery):
        """
        Обрабатывает выбор лота с FunPay.
        """
        lot_id = c.data.split(":")[1]
        lot = vtx.profile.get_lot(lot_id)
        success = add_lot(vtx, lot_id, lot.description)
        if not success:
            bot.send_message(c.message.chat.id, _("adump_lot_exists", lot_id))
            return bot.answer_callback_query(c.id)
        
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)


    def act_add_lot_manually(c: CallbackQuery):
        """
        Открывает меню ввода ссылки или id лота.
        """
        bot.send_message(c.message.chat.id, _("adump_input_lot_url_or_id"), reply_markup=skb.CLEAR_STATE_BTN())
        tg.set_state(c.message.chat.id, c.message.id, c.from_user.id, "adump_input_lot", {"mid": c.message.id})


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
            bot_m = bot.send_message(m.chat.id, _("adump_invalid_lot_id"), reply_markup=skb.CLEAR_STATE_BTN())
            tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, "adump_input_lot", {"mid": bot_m.message_id})
            return

        try:
            vtx.account.get_lot_fields(int(lot_id))
        except AttributeError:
            bot_m = bot.send_message(m.chat.id, _("adump_lot_not_found", lot_id), reply_markup=skb.CLEAR_STATE_BTN())
            tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, "adump_input_lot", {"mid": bot_m.message_id})
            return

        lot = vtx.profile.get_lot(lot_id)
        success = add_lot(vtx, lot_id, lot.description)
        if not success:
            bot_m = bot.send_message(m.chat.id, _("adump_lot_exists", lot_id), reply_markup=skb.CLEAR_STATE_BTN())
            tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, "adump_input_lot", {"mid": bot_m.message_id})
            return

        tg.clear_state(m.chat.id, m.from_user.id)
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        
        
    def adump_categories_list(c: CallbackQuery):
        offset = int(c.data.split(":")[1])
        bot.edit_message_text(_("adump_list_desc"), c.message.chat.id, c.message.id,
                              reply_markup=kb.adump_lots_categories(vtx, offset))


    def open_adump_lots_list(c: CallbackQuery):
        """
        Открывает список лотов с авто-демпингом.
        """
        offset, subcat_id = map(int, c.data.split(":")[1:])
        bot.edit_message_text(_("adump_list_desc"), c.message.chat.id, c.message.id, reply_markup=kb.adump_lots_list(vtx, offset, subcat_id))


    def adump_open_edit_lot(c: CallbackQuery):
        """
        Открывает панель редактирования авто-демпинга лота.
        """
        tg.clear_state(c.message.chat.id, c.from_user.id)
        lot_id = c.data.split(":")[1]
        if lot_id not in vtx.ADUMP_CFG.sections():
            return bot.answer_callback_query(c.id)

        message_data = lot_panel(vtx, lot_id)
        message_data.update({"chat_id": c.message.chat.id, "message_id": c.message.id})

        bot.edit_message_text(**message_data)

    
    def toggle_adump_lot_state(c: CallbackQuery):
        """
        Включает/выключает авто-демпинг лота.
        """
        lot_id = c.data.split(":")[1]
        enabled = vtx.ADUMP_CFG.getint(lot_id, "enabled")
        enabled = "0" if enabled else "1"
        vtx.ADUMP_CFG.set(lot_id, "enabled", enabled)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)
        logger.info(_("adump_lot_state_changed", lot_id, enabled))


    def toggle_adump_only_online(c: CallbackQuery):
        """
        Включает/выключает фильтр "Только онлайн".
        """
        lot_id = c.data.split(":")[1]
        only_online = vtx.ADUMP_CFG.getint(lot_id, "only_online")
        only_online = "0" if only_online else "1"
        vtx.ADUMP_CFG.set(lot_id, "only_online", only_online)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)
        logger.info(_("adump_only_online_changed", lot_id, only_online))


    def toggle_adump_only_autodelivery(c: CallbackQuery):
        """
        Включает/выключает фильтр "Только автодоставка".
        """
        lot_id = c.data.split(":")[1]
        only_autodelivery = vtx.ADUMP_CFG.getint(lot_id, "only_autodelivery")
        only_autodelivery = "0" if only_autodelivery else "1"
        vtx.ADUMP_CFG.set(lot_id, "only_autodelivery", only_autodelivery)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)
        logger.info(_("adump_only_autodelivery_changed", lot_id, only_autodelivery))


    def delete_lot(c: CallbackQuery):
        """
        Удаляет лот с авто-демпингом.
        """
        lot_id = c.data.split(":")[1]
        lot_fields = vtx.account.get_lot_fields(int(lot_id))
        vtx.ADUMP_CFG.remove_section(lot_id)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        bot.edit_message_text(_("adump_list_desc"), c.message.chat.id, c.message.id,
                              reply_markup=kb.adump_lots_list(vtx, 0, int(lot_fields.fields['node_id'])))


    def act_edit_dumping_percent(c: CallbackQuery):
        """
        Открывает меню изменения процента демпинга.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, _("adump_input_percent"), reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.EDIT_AUTO_DUMPING_PERCENT, {"lot_id": lot_id, "mid": bot_m.id})
        

    def edit_dumping_percent(m: Message):
        """
        Изменяет процент демпинга.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        percent = m.text.replace(",", ".")
        try:
            percent = float(percent)
        except ValueError:
            bot_m = bot.send_message(m.chat.id, _("adump_invalid_percent"), reply_markup=skb.CLEAR_STATE_BTN())
            return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_PERCENT, {"lot_id": lot_id, "mid": bot_m.message_id})
            
        if 0 >= percent:
            bot_m = bot.send_message(m.chat.id, _("adump_invalid_percent"), reply_markup=skb.CLEAR_STATE_BTN())
            return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_PERCENT, {"lot_id": lot_id, "mid": bot_m.message_id})

        vtx.ADUMP_CFG.set(lot_id, "dumping_percent", str(percent))
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
        logger.info(_("adump_percent_changed", lot_id, percent))


    def act_edit_filter(c: CallbackQuery):
        """
        Открывает меню изменения фильтра лотов.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, _("adump_input_filter"), reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.EDIT_AUTO_DUMPING_RE, {"lot_id": lot_id, "mid": bot_m.id})


    def edit_filter(m: Message):
        """
        Изменяет фильтр лотов.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        filter = m.text

        if filter == "-":
            filter = ""
        else:
            try:
                re.compile(filter)
            except re.error:
                bot_m = bot.send_message(m.chat.id, _("adump_invalid_filter"), reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_RE, {"lot_id": lot_id, "mid": bot_m.message_id})
        
        vtx.ADUMP_CFG.set(lot_id, "lots_filter", filter)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
        logger.info(_("adump_filter_changed", lot_id, filter))


    def act_edit_max_limit(c: CallbackQuery):
        """
        Открывает меню изменения максимального лимита.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, _("adump_input_max_limit"), reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.EDIT_AUTO_DUMPING_MAX_LIMIT, {"lot_id": lot_id, "mid": bot_m.id})


    def edit_max_limit(m: Message):
        """
        Изменяет максимальный лимит.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        max_limit = m.text.replace(",", ".")

        if max_limit == "-":
            max_limit = ""
        else:
            try:
                max_limit = float(max_limit)
            except ValueError:
                bot_m = bot.send_message(m.chat.id, _("adump_invalid_max_limit"), reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_MAX_LIMIT, {"lot_id": lot_id, "mid": bot_m.message_id})

            if max_limit <= 0:
                bot_m = bot.send_message(m.chat.id, _("adump_invalid_max_limit"), reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_MAX_LIMIT, {"lot_id": lot_id, "mid": bot_m.message_id})
            max_limit = str(max_limit)

        vtx.ADUMP_CFG.set(lot_id, "max_limit", max_limit)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
        logger.info(_("adump_max_limit_changed", lot_id, max_limit))


    def act_edit_min_limit(c: CallbackQuery):
        """
        Открывает меню изменения минимального лимита.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, _("adump_input_min_limit"), reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.EDIT_AUTO_DUMPING_MIN_LIMIT, {"lot_id": lot_id, "mid": bot_m.id})


    def edit_min_limit(m: Message):
        """
        Изменяет минимальный лимит.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        min_limit = m.text.replace(",", ".")

        if min_limit == "-":
            min_limit = ""
        else:
            try:
                min_limit = float(min_limit)
            except ValueError:
                bot_m = bot.send_message(m.chat.id, _("adump_invalid_min_limit"), reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_MIN_LIMIT, {"lot_id": lot_id, "mid": bot_m.message_id})

            if min_limit <= 0:
                bot_m = bot.send_message(m.chat.id, _("adump_invalid_min_limit"), reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_MIN_LIMIT, {"lot_id": lot_id, "mid": bot_m.message_id})
            min_limit = str(min_limit)

        vtx.ADUMP_CFG.set(lot_id, "min_limit", min_limit)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
        logger.info(_("adump_min_limit_changed", lot_id, min_limit))
    
    
    def rate_settings(c: CallbackQuery):
        try:
            rate = vtx.MAIN_CFG['FunPay'].getfloat("rate")
        except:
            rate = None
        
        bot.edit_message_text(
            text=f"<b>💵 Текущий курс:</b> <code>{rate or 'не установлен'}</code>",
            reply_markup=skb.ADUMP_RATE_SETTINGS(),
            chat_id=c.message.chat.id,
            message_id=c.message.id,
        )
    
    
    def act_edit_rate(c: CallbackQuery):
        bot.edit_message_text(
            text="<b>📝 Введи новый курс:</b>",
            chat_id=c.message.chat.id,
            message_id=c.message.id,
        )
        tg.set_state(c.message.chat.id, c.message.id, c.from_user.id, "adump_edit_rate")
    
    
    def edit_rate(m: Message):
        tg.clear_state(m.chat.id, m.from_user.id)
        try:
            rate = float(m.text.replace(",", "."))
        except ValueError:
            bot.send_message(m.chat.id, "Неверный формат")
            return
        
        vtx.MAIN_CFG['FunPay']['rate'] = str(rate)
        vtx.save_config(vtx.MAIN_CFG, "configs/_main.cfg")
        bot.send_message(m.chat.id, "Курс изменен")
        
        withdraw_comission = 1.03 if vtx.account.currency == "RUB" else 1.06
        rate = rate if vtx.account.currency == "RUB" else 1
        
        for lot_id in vtx.ADUMP_CFG.sections():
            enabled = vtx.ADUMP_CFG.getint(lot_id, "enabled")
            static = vtx.ADUMP_CFG.getint(lot_id, "static")
            if not enabled or not static:
                continue
            
            product_price_raw = vtx.ADUMP_CFG.get(lot_id, "product_price")
            markup_raw = vtx.ADUMP_CFG.get(lot_id, "markup")
            if not product_price_raw or not markup_raw:
                continue
            
            try:
                lot_fields = vtx.account.get_lot_fields(int(lot_id))
                markup = 1 + (float(markup_raw) / 100)
                new_price = round(float(product_price_raw) * markup * rate * withdraw_comission, 3)
                if lot_fields.price != new_price:
                    lot_fields.price = new_price
                    vtx.account.save_lot(lot_fields)
                
            except Exception as e:
                print(e)
                continue
    
    
    def act_edit_lot_price(c: CallbackQuery):
        """
        Открывает меню изменения закупочной цены лота.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, f"<b>📝 Введи новую закупочную цену в USD:</b>\nДля сброса введи <code>-</code>", reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.ADUMP_EDIT_LOT_PRODUCT_PRICE, {"lot_id": lot_id, "mid": bot_m.id})
    
    
    def edit_lot_price(m: Message):
        """
        Изменяет закупочную цену лота.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        price = m.text.replace(",", ".")
        
        if price == "-":
            price = ""
        else:
            try:
                price = float(price)
            except ValueError:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Цена должна быть числом, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_LOT_PRODUCT_PRICE, {"lot_id": lot_id, "mid": bot_m.message_id})
            
            if price <= 0:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Цена должна больше нуля, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_LOT_PRODUCT_PRICE, {"lot_id": lot_id, "mid": bot_m.message_id})
            price = str(price)
        
        vtx.ADUMP_CFG.set(lot_id, "product_price", price)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
    
    
    def act_edit_lot_markup(c: CallbackQuery):
        """
        Открывает меню изменения маржи лота.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, f"<b>📝 Введи новую маржу в %:</b>\nДля сброса введи <code>-</code>", reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.ADUMP_EDIT_LOT_MARKUP, {"lot_id": lot_id, "mid": bot_m.id})


    def edit_lot_markup(m: Message):
        """
        Изменяет маржу лота.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        markup = m.text.replace(",", ".")
        
        if markup == "-":
            markup = ""
        else:
            try:
                markup = float(markup)
            except ValueError:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Маржа должна быть числом, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_LOT_MARKUP, {"lot_id": lot_id, "mid": bot_m.message_id})
            
            if markup < 0:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Маржа не может быть отрицательной, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_LOT_MARKUP, {"lot_id": lot_id, "mid": bot_m.message_id})
            markup = str(markup)
        
        vtx.ADUMP_CFG.set(lot_id, "markup", markup)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
    
    
    def toggle_static(c: CallbackQuery):
        """
        Включает/выключает статичность лота.
        """
        lot_id = c.data.split(":")[1]
        static = vtx.ADUMP_CFG.getint(lot_id, "static")
        static = "0" if static else "1"
        vtx.ADUMP_CFG.set(lot_id, "static", static)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)
    
    
    def act_edit_category_markup(c: CallbackQuery):
        """
        Открывает меню изменения маржи категории.
        """
        cat_id = int(c.data.split(":")[1])
        bot_m = bot.send_message(c.message.chat.id, f"<b>📝 Введи новую маржу в % для всех лотов категории:</b>\nДля сброса введи <code>-</code>", reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.ADUMP_EDIT_CATEGORY_MARKUP, {"cat_id": cat_id, "mid": bot_m.id})
    
    
    def edit_category_markup(m: Message):
        """
        Изменяет маржу категории.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        cat_id = state["data"]["cat_id"]
        markup = m.text.replace(",", ".")
        
        if markup == "-":
            markup = ""
        else:
            try:
                markup = float(markup)
            except ValueError:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Маржа должна быть числом, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_CATEGORY_MARKUP, {"cat_id": cat_id, "mid": bot_m.message_id})
            
            if markup < 0:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Маржа не может быть отрицательной, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_CATEGORY_MARKUP, {"cat_id": cat_id, "mid": bot_m.message_id})
            markup = str(markup)
        
        category_lots = vtx.account.get_trade_page_lots(SubCategoryTypes.COMMON, cat_id)
        adump_lots = [str(lot.id) for lot in category_lots if str(lot.id) in vtx.ADUMP_CFG.sections()]
        for lot_id in adump_lots:
            vtx.ADUMP_CFG.set(lot_id, "markup", markup)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        bot.send_message(m.chat.id, "Маржа изменена")
        tg.clear_state(m.chat.id, m.from_user.id, True)
        
        
    def toggle_fake_price(c: CallbackQuery):
        """
        Включает/выключает фейковую цену.
        """
        lot_id = c.data.split(":")[1]
        fake_price = vtx.ADUMP_CFG.getint(lot_id, "fakePrice") if ("fakePrice" in vtx.ADUMP_CFG[lot_id]) else 0
        fake_price = "0" if fake_price else "1"
        vtx.ADUMP_CFG.set(lot_id, "fakePrice", fake_price)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = c.message.chat.id
        message_data["message_id"] = c.message.id
        bot.edit_message_text(**message_data)
        logger.info(_("adump_fake_price_changed", lot_id, fake_price))
        
    
    def act_edit_real_price(c: CallbackQuery):
        """
        Открывает меню изменения реальной цены.
        """
        lot_id = c.data.split(":")[1]
        bot_m = bot.send_message(c.message.chat.id, f"<b>📝 Введи новую реальную цену в USD:</b>\nДля сброса введи <code>-</code>", reply_markup=skb.CLEAR_STATE_BTN())
        bot.answer_callback_query(c.id)
        tg.set_state(c.message.chat.id, bot_m.id, c.from_user.id, CBT.ADUMP_EDIT_LOT_REAL_PRICE, {"lot_id": lot_id, "mid": bot_m.id})
    
    
    def edit_real_price(m: Message):
        """
        Изменяет реальную цену лота.
        """
        state = tg.get_state(m.chat.id, m.from_user.id)
        bot.edit_message_reply_markup(m.chat.id, state['data']['mid'])
        lot_id = state["data"]["lot_id"]
        price = m.text.replace(",", ".")
        
        if price == "-":
            price = ""
        else:
            try:
                price = float(price)
            except ValueError:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Цена должна быть числом, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_LOT_REAL_PRICE, {"lot_id": lot_id, "mid": bot_m.message_id})
            
            if price <= 0:
                bot_m = bot.send_message(m.chat.id, f"<b>❌ Цена должна больше нуля, попробуй ещё раз:</b>", reply_markup=skb.CLEAR_STATE_BTN())
                return tg.set_state(m.chat.id, bot_m.message_id, m.from_user.id, CBT.ADUMP_EDIT_LOT_REAL_PRICE, {"lot_id": lot_id, "mid": bot_m.message_id})
            price = str(price)
        
        vtx.ADUMP_CFG.set(lot_id, "realPrice", price)
        vtx.save_config(vtx.ADUMP_CFG, "configs/auto_dumping.cfg")
        message_data = lot_panel(vtx, lot_id)
        message_data["chat_id"] = m.chat.id
        bot.send_message(**message_data)
        tg.clear_state(m.chat.id, m.from_user.id)
    

    tg.cbq_handler(add_lot_act, lambda c: c.data.startswith(f"{CBT.ADD_ADUMP_LOT}:"))
    tg.cbq_handler(update_fp_lots_list, lambda c: c.data.startswith(f"{CBT.UPDATE_ADUMP_FUNPAY_LOTS}:"))
    tg.cbq_handler(select_funpay_lot, lambda c: c.data.startswith(f"{CBT.SELECT_FUNPAY_LOT_TO_ADMUMP}:"))
    tg.cbq_handler(act_add_lot_manually, lambda c: c.data == CBT.ADD_ADUMP_LOT_MANUALLY)
    tg.msg_handler(input_lot, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, "adump_input_lot"))

    tg.cbq_handler(adump_categories_list, lambda c: c.data.startswith(f"{CBT.ADUMP_CATEGORIES_LIST}:"))
    tg.cbq_handler(open_adump_lots_list, lambda c: c.data.startswith(f"{CBT.ADUMP_LOTS_LIST}:"))
    tg.cbq_handler(adump_open_edit_lot, lambda c: c.data.startswith(f"{CBT.EDIT_ADUMP_LOT}:"))

    tg.cbq_handler(toggle_adump_lot_state, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_LOT_STATUS}:"))
    tg.cbq_handler(toggle_adump_only_online, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_ONLY_ONLINE}:"))
    tg.cbq_handler(toggle_adump_only_autodelivery, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_ONLY_AUTODELIVERY}:"))
    tg.cbq_handler(delete_lot, lambda c: c.data.startswith(f"{CBT.DELETE_AUTO_DUMPING_LOT}:"))

    tg.cbq_handler(act_edit_dumping_percent, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_PERCENT}:"))
    tg.msg_handler(edit_dumping_percent, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_PERCENT))

    tg.cbq_handler(act_edit_filter, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_RE}:"))
    tg.msg_handler(edit_filter, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_RE))

    tg.cbq_handler(act_edit_max_limit, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_MAX_LIMIT}:"))
    tg.msg_handler(edit_max_limit, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_MAX_LIMIT))

    tg.cbq_handler(act_edit_min_limit, lambda c: c.data.startswith(f"{CBT.EDIT_AUTO_DUMPING_MIN_LIMIT}:"))
    tg.msg_handler(edit_min_limit, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.EDIT_AUTO_DUMPING_MIN_LIMIT))
    
    tg.cbq_handler(rate_settings, lambda c: c.data == CBT.ADUMP_RATE_SETTINGS)
    tg.cbq_handler(act_edit_rate, lambda c: c.data == CBT.ADUMP_EDIT_RATE)
    tg.msg_handler(edit_rate, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, "adump_edit_rate"))
    
    tg.cbq_handler(act_edit_lot_price, lambda c: c.data.startswith(f"{CBT.ADUMP_EDIT_LOT_PRODUCT_PRICE}:"))
    tg.msg_handler(edit_lot_price, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.ADUMP_EDIT_LOT_PRODUCT_PRICE))
    
    tg.cbq_handler(act_edit_lot_markup, lambda c: c.data.startswith(f"{CBT.ADUMP_EDIT_LOT_MARKUP}:"))
    tg.msg_handler(edit_lot_markup, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.ADUMP_EDIT_LOT_MARKUP))
    
    tg.cbq_handler(toggle_static, lambda c: c.data.startswith(f"{CBT.ADUMP_TOGGLE_STATIC}:"))
    
    tg.cbq_handler(act_edit_category_markup, lambda c: c.data.startswith(f"{CBT.ADUMP_EDIT_CATEGORY_MARKUP}:"))
    tg.msg_handler(edit_category_markup, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.ADUMP_EDIT_CATEGORY_MARKUP))
    
    tg.cbq_handler(toggle_fake_price, lambda c: c.data.startswith(f"{CBT.ADUMP_TOGGLE_FAKE_PRICE}:"))
    tg.cbq_handler(act_edit_real_price, lambda c: c.data.startswith(f"{CBT.ADUMP_EDIT_LOT_REAL_PRICE}:"))
    tg.msg_handler(edit_real_price, func=lambda m: tg.check_state(m.chat.id, m.from_user.id, CBT.ADUMP_EDIT_LOT_REAL_PRICE))


BIND_TO_PRE_INIT = [init_auto_dumping_cp]