from __future__ import annotations
import json
import os
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from vertex import Vertex

from tg_bot import utils, keyboards, CBT, MENU_CFG
from telebot.types import InlineKeyboardMarkup as K, InlineKeyboardButton as B, Message, CallbackQuery
from tg_bot.static_keyboards import CLEAR_STATE_BTN
import datetime
import logging

from locales.localizer import Localizer


logger = logging.getLogger("TGBot")
localizer = Localizer()
_ = localizer.translate


GROUPS_LIST_CBT = "lmt.groups_list"
SELECT_GROUP_CBT = "lmt.select_group"
ADD_GROUP_CBT = "lmt.add_group"
ENABLE_LOTS_CBT = "lmt.enable_lots"
DISABLE_LOTS_CBT = "lmt.disable_lots"
DELETE_GROUP_CBT = "lmt.delete_group"
INPUT_NAME_STATE = "lmt.input_name_state"
INPUT_LOTS_STATE = "lmt.input_lots_state"


class LotsGroupsData:
    FILE_PATH = "storage/cache/lots_groups_data.json"
    groups: dict[str, list[int]] = {}
    
    @classmethod
    def groups_list(cls) -> list[str]:
        return list(cls.groups.keys())
    
    @classmethod
    def init(cls):
        os.makedirs("storage/cache", exist_ok=True)
        cls.load()
    
    @classmethod
    def load(cls):
        if os.path.isfile(cls.FILE_PATH):
            with open(cls.FILE_PATH, "r", encoding="utf-8") as f:
                cls.groups = json.load(f)
    
    @classmethod
    def save(cls):
        with open(cls.FILE_PATH, "w", encoding="utf-8") as f:
            json.dump(cls.groups, f, indent=4, ensure_ascii=False)


def groups_kb(offset: int) -> K:
    kb = K()
    kb.add(B("➕ Добавить группу", None, ADD_GROUP_CBT))
    
    groups = LotsGroupsData.groups_list()[offset: offset + 15]
    if not groups and offset != 0:
        offset = 0
        groups = LotsGroupsData.groups_list()[offset: offset + 15]

    for index, group in enumerate(groups):
        kb.add(B(group, None, f"{SELECT_GROUP_CBT}:{index}:{offset}"))

    kb = utils.add_navigation_buttons(kb, offset, 15, len(groups), len(LotsGroupsData.groups_list()), GROUPS_LIST_CBT)

    kb.add(B(_("gl_back"), None, CBT.MAIN2))
    return kb


def init(vertex: Vertex, *args):
    assert vertex.telegram
    
    tg = vertex.telegram
    bot = tg.bot
    
    LotsGroupsData.init()
    
    def groups_list(call: CallbackQuery):
        assert call.data
        offset = int(call.data.split(":")[1])
        
        kb = groups_kb(offset)
        bot.edit_message_text(
            text="📂 <b>Группы лотов</b>",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=kb
        )
    
    
    def add_group(call: CallbackQuery):
        bot.answer_callback_query(call.id)
        msg = bot.send_message(
            chat_id=call.message.chat.id,
            text="➕ <b>Добавление группы лотов</b>\n\nВведите название группы лотов:",
            reply_markup=CLEAR_STATE_BTN()
        )
        tg.set_state(
            chat_id=call.message.chat.id,
            message_id=msg.message_id,
            user_id=call.from_user.id,
            state=INPUT_NAME_STATE
        )
    
    
    def input_name_state_handler(message: Message):
        assert message.text
        assert message.from_user
        
        tg.clear_state(message.chat.id, message.from_user.id, True)
        group_name = message.text.strip()
        if group_name in LotsGroupsData.groups:
            bot.send_message(
                chat_id=message.chat.id,
                text="❗ Группа с таким названием уже существует. Попробуйте другое название.",
            )
            return
        
        msg = bot.send_message(
            chat_id=message.chat.id,
            text="➕ <b>Добавление группы лотов</b>\n\nВведите ссылки на лоты построчно:",
            reply_markup=CLEAR_STATE_BTN()
        )
        tg.set_state(
            chat_id=message.chat.id,
            message_id=msg.message_id,
            user_id=message.from_user.id,
            state=INPUT_LOTS_STATE,
            data={"group_name": group_name}
        )
    
    
    def input_lots_state_handler(message: Message):
        assert message.text
        assert message.from_user
        
        state = tg.get_state(chat_id=message.chat.id, user_id=message.from_user.id)
        state_data = state['data'] if state else None
        
        tg.clear_state(message.chat.id, message.from_user.id, True)
        if not state_data or "group_name" not in state_data:
            bot.send_message(
                chat_id=message.chat.id,
                text="❗ Произошла ошибка. Пожалуйста, попробуйте снова.",
            )
            return
        
        group_name = state_data["group_name"]
        lot_ids = [int(line.strip().split("=")[-1]) for line in message.text.splitlines() if line.strip()]
        
        LotsGroupsData.groups[group_name] = lot_ids
        LotsGroupsData.save()
        
        tg.clear_state(message.chat.id, message.from_user.id, True)
        bot.send_message(
            chat_id=message.chat.id,
            text=f"✅ Группа лотов <b>{group_name}</b> успешно добавлена с {len(lot_ids)} лотами.",
        )
    
    
    def select_group(call: CallbackQuery):
        assert call.data
        parts = call.data.split(":")
        index = int(parts[1])
        offset = int(parts[2])
        
        group_name = LotsGroupsData.groups_list()[index]
        lot_ids = LotsGroupsData.groups[group_name]
        
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"📂 <b>Группа лотов: {group_name}</b>\n\nЛоты в группе:\n" + "\n".join([str(lot_id) for lot_id in lot_ids]),
            reply_markup=K() \
                .add(B("✅ Включить все лоты", None, f"{ENABLE_LOTS_CBT}:{index}")) \
                .add(B("❌ Отключить все лоты", None, f"{DISABLE_LOTS_CBT}:{index}")) \
                .add(B("🗑️ Удалить группу", None, f"{DELETE_GROUP_CBT}:{index}")) \
                .add(B(_("gl_back"), None, GROUPS_LIST_CBT + f":{offset}"))
        )
    
    def enable_lots(call: CallbackQuery):
        assert call.data
        index = int(call.data.split(":")[1])
        
        group_name = LotsGroupsData.groups_list()[index]
        lot_ids = LotsGroupsData.groups[group_name]
        
        bot.answer_callback_query(call.id, text="⏳ Включение лотов...")
        
        for lot_id in lot_ids:
            try:
                lot_fields = vertex.account.get_lot_fields(lot_id)
                if lot_fields and lot_fields.active is False:
                    lot_fields.active = True
                    vertex.account.save_lot(lot_fields)
                    logger.info("Лот %s был включен", lot_id)
            except Exception as exc:
                logger.error("Ошибка при включении лота %s: %s", lot_id, exc)
                logger.debug("TRACEBACK:", exc_info=True)
        
        bot.send_message(
            chat_id=call.message.chat.id,
            text=f"✅ Все лоты в группе <b>{group_name}</b> были включены.",
        )
    
    
    def disable_lots(call: CallbackQuery):
        assert call.data
        index = int(call.data.split(":")[1])
        
        group_name = LotsGroupsData.groups_list()[index]
        lot_ids = LotsGroupsData.groups[group_name]
        
        bot.answer_callback_query(call.id, text="⏳ Отключение лотов...")
        
        for lot_id in lot_ids:
            try:
                lot_fields = vertex.account.get_lot_fields(lot_id)
                if lot_fields and lot_fields.active is True:
                    lot_fields.active = False
                    vertex.account.save_lot(lot_fields)
                    logger.info("Лот %s был отключен", lot_id)
            except Exception as exc:
                logger.error("Ошибка при отключении лота %s: %s", lot_id, exc)
                logger.debug("TRACEBACK:", exc_info=True)
        
        bot.send_message(
            chat_id=call.message.chat.id,
            text=f"✅ Все лоты в группе <b>{group_name}</b> были отключены.",
        )
    
    
    def delete_group(call: CallbackQuery):
        assert call.data
        index = int(call.data.split(":")[1])
        
        group_name = LotsGroupsData.groups_list()[index]
        
        del LotsGroupsData.groups[group_name]
        LotsGroupsData.save()
        
        bot.answer_callback_query(call.id, text="✅ Группа лотов была удалена.")
        groups_list(call)
    
    
    tg.cbq_handler(groups_list, lambda c: c.data.startswith(f"{GROUPS_LIST_CBT}:"))
    tg.cbq_handler(select_group, lambda c: c.data.startswith(f"{SELECT_GROUP_CBT}:"))
    
    tg.cbq_handler(add_group, lambda c: c.data == ADD_GROUP_CBT)
    tg.msg_handler(input_name_state_handler, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_NAME_STATE))
    tg.msg_handler(input_lots_state_handler, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_LOTS_STATE))
    
    tg.cbq_handler(enable_lots, lambda c: c.data.startswith(f"{ENABLE_LOTS_CBT}:"))
    tg.cbq_handler(disable_lots, lambda c: c.data.startswith(f"{DISABLE_LOTS_CBT}:"))
    
    tg.cbq_handler(delete_group, lambda c: c.data.startswith(f"{DELETE_GROUP_CBT}:"))


BIND_TO_PRE_INIT = [init]