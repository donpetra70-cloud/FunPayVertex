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
ADD_LOTS_CBT = "lmt.add_lots"          # добавить лоты в существующую группу
REMOVE_LOTS_CBT = "lmt.remove_lots"    # меню удаления лотов из группы
REMOVE_ONE_LOT_CBT = "lmt.remove_one"  # убрать один лот из группы
INPUT_NAME_STATE = "lmt.input_name_state"
INPUT_LOTS_STATE = "lmt.input_lots_state"
INPUT_ADD_LOTS_STATE = "lmt.input_add_lots_state"

LOTS_PER_PAGE = 15


def parse_lot_ids(text: str) -> list[int]:
    """Парсит ID лотов из текста построчно: принимает и ссылки (…offer?id=53408453), и голые ID.
    Нераспознанные строки пропускает (не роняет обработчик)."""
    ids = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ids.append(int(line.split("=")[-1].strip()))
        except ValueError:
            continue
    return ids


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


def remove_lots_kb(index: int, lot_offset: int, groups_offset: int) -> K:
    """Клавиатура удаления лотов из группы: кнопка на каждый лот (тап убирает) + пагинация."""
    kb = K()
    group_name = LotsGroupsData.groups_list()[index]
    lots = LotsGroupsData.groups.get(group_name, [])
    page = lots[lot_offset: lot_offset + LOTS_PER_PAGE]
    if not page and lot_offset != 0:
        lot_offset = 0
        page = lots[lot_offset: lot_offset + LOTS_PER_PAGE]

    for lot_id in page:
        kb.add(B(f"🗑 {lot_id}", None,
                 f"{REMOVE_ONE_LOT_CBT}:{lot_id}:{lot_offset}:{index}:{groups_offset}"))

    kb = utils.add_navigation_buttons(kb, lot_offset, LOTS_PER_PAGE, len(page), len(lots),
                                      REMOVE_LOTS_CBT, extra=[index, groups_offset])
    kb.add(B(_("gl_back"), None, f"{SELECT_GROUP_CBT}:{index}:{groups_offset}"))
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
        lot_ids = parse_lot_ids(message.text)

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
        shown = "\n".join(str(l) for l in lot_ids[:50])
        if len(lot_ids) > 50:
            shown += f"\n… и ещё {len(lot_ids) - 50}"

        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"📂 <b>Группа лотов: {group_name}</b>\n\nЛотов: {len(lot_ids)}\n{shown}",
            reply_markup=K() \
                .add(B("✅ Включить все лоты", None, f"{ENABLE_LOTS_CBT}:{index}")) \
                .add(B("❌ Отключить все лоты", None, f"{DISABLE_LOTS_CBT}:{index}")) \
                .row(
                    B("➕ Добавить лоты", None, f"{ADD_LOTS_CBT}:{index}:{offset}"),
                    B("➖ Убрать лоты", None, f"{REMOVE_LOTS_CBT}:0:{index}:{offset}")
                ) \
                .add(B("🗑️ Удалить группу", None, f"{DELETE_GROUP_CBT}:{index}")) \
                .add(B(_("gl_back"), None, GROUPS_LIST_CBT + f":{offset}"))
        )
    
    def _toggle_lot(lot_id, active: bool) -> None:
        """Включает/выключает один лот ПОД межпроцессным замком: save_lot постит ВСЕ поля лота,
        без замка масс-тумблер мог сохранить старый слепок поверх записи демпера (цена) или
        рестока (свежекупленные ключи в secrets)."""
        import threading
        import time as _time
        db = getattr(vertex, "db", None)
        owner = f"masstoggle-{threading.get_ident()}"
        locked = False
        if db:
            for _ in range(3):
                locked = db.acquire_lot_lock(lot_id, owner, ttl=60)
                if locked:
                    break
                _time.sleep(2)
            if not locked:
                logger.warning("Лот %s занят (демпер/ресток) — пропущен в масс-тумблере", lot_id)
                return
        try:
            lot_fields = vertex.account.get_lot_fields(lot_id)
            if lot_fields and lot_fields.active is not active:
                lot_fields.active = active
                vertex.account.save_lot(lot_fields)
                logger.info("Лот %s был %s", lot_id, "включен" if active else "отключен")
        finally:
            if locked:
                try:
                    db.release_lot_lock(lot_id, owner)
                except Exception:
                    logger.debug("TRACEBACK:", exc_info=True)

    def enable_lots(call: CallbackQuery):
        assert call.data
        index = int(call.data.split(":")[1])

        group_name = LotsGroupsData.groups_list()[index]
        lot_ids = LotsGroupsData.groups[group_name]

        bot.answer_callback_query(call.id, text="⏳ Включение лотов...")

        for lot_id in lot_ids:
            try:
                _toggle_lot(lot_id, True)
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
                _toggle_lot(lot_id, False)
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


    def add_lots_start(call: CallbackQuery):
        assert call.data
        parts = call.data.split(":")
        index, offset = int(parts[1]), int(parts[2])
        group_name = LotsGroupsData.groups_list()[index]

        bot.answer_callback_query(call.id)
        msg = bot.send_message(
            chat_id=call.message.chat.id,
            text=f"➕ <b>Добавление лотов в группу «{group_name}»</b>\n\n"
                 f"Введите ссылки на лоты (или их ID) построчно — они добавятся к группе:",
            reply_markup=CLEAR_STATE_BTN()
        )
        tg.set_state(
            chat_id=call.message.chat.id, message_id=msg.message_id, user_id=call.from_user.id,
            state=INPUT_ADD_LOTS_STATE, data={"group_name": group_name, "offset": offset}
        )


    def input_add_lots_handler(message: Message):
        assert message.text and message.from_user
        state = tg.get_state(chat_id=message.chat.id, user_id=message.from_user.id)
        state_data = state["data"] if state else None
        tg.clear_state(message.chat.id, message.from_user.id, True)

        group_name = (state_data or {}).get("group_name")
        if not group_name or group_name not in LotsGroupsData.groups:
            bot.send_message(message.chat.id, "❗ Группа не найдена. Попробуйте снова.")
            return

        new_ids = parse_lot_ids(message.text)
        if not new_ids:
            bot.send_message(message.chat.id, "❗ Не удалось распознать ни одного ID лота. Проверьте ввод.")
            return

        existing = LotsGroupsData.groups.get(group_name, [])
        added = [i for i in new_ids if i not in existing]
        LotsGroupsData.groups[group_name] = existing + added
        LotsGroupsData.save()

        dup = len(new_ids) - len(added)
        bot.send_message(
            chat_id=message.chat.id,
            text=(f"✅ В группу <b>{group_name}</b> добавлено лотов: {len(added)}"
                  f"{f' (пропущено дублей: {dup})' if dup else ''}.\n"
                  f"Всего в группе: {len(LotsGroupsData.groups[group_name])}."),
        )


    def remove_lots_menu(call: CallbackQuery):
        assert call.data
        parts = call.data.split(":")
        lot_offset, index, groups_offset = int(parts[1]), int(parts[2]), int(parts[3])
        group_name = LotsGroupsData.groups_list()[index]
        lots = LotsGroupsData.groups.get(group_name, [])

        bot.answer_callback_query(call.id)
        text = (f"➖ <b>Убрать лоты из группы «{group_name}»</b>\n\n"
                f"Нажмите на лот, чтобы убрать его из группы. Всего лотов: {len(lots)}."
                if lots else f"➖ <b>Группа «{group_name}» пуста.</b>")
        bot.edit_message_text(
            chat_id=call.message.chat.id, message_id=call.message.message_id,
            text=text, reply_markup=remove_lots_kb(index, lot_offset, groups_offset)
        )


    def remove_one_lot(call: CallbackQuery):
        assert call.data
        parts = call.data.split(":")
        lot_id, lot_offset, index, groups_offset = int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
        group_name = LotsGroupsData.groups_list()[index]
        lots = LotsGroupsData.groups.get(group_name, [])

        if lot_id in lots:
            lots.remove(lot_id)
            LotsGroupsData.groups[group_name] = lots
            LotsGroupsData.save()
            bot.answer_callback_query(call.id, text=f"✅ Лот {lot_id} убран из группы.")
        else:
            bot.answer_callback_query(call.id, text="Лот уже не в группе.")

        if lot_offset >= len(lots) and lot_offset > 0:   # страница опустела — на предыдущую
            lot_offset = max(0, lot_offset - LOTS_PER_PAGE)
        text = (f"➖ <b>Убрать лоты из группы «{group_name}»</b>\n\n"
                f"Нажмите на лот, чтобы убрать его из группы. Всего лотов: {len(lots)}."
                if lots else f"➖ <b>Группа «{group_name}» теперь пуста.</b>")
        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id, message_id=call.message.message_id,
                text=text, reply_markup=remove_lots_kb(index, lot_offset, groups_offset)
            )
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)   # напр. «message is not modified» при быстром двойном тапе


    tg.cbq_handler(groups_list, lambda c: c.data.startswith(f"{GROUPS_LIST_CBT}:"))
    tg.cbq_handler(select_group, lambda c: c.data.startswith(f"{SELECT_GROUP_CBT}:"))
    
    tg.cbq_handler(add_group, lambda c: c.data == ADD_GROUP_CBT)
    tg.msg_handler(input_name_state_handler, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_NAME_STATE))
    tg.msg_handler(input_lots_state_handler, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_LOTS_STATE))
    
    tg.cbq_handler(enable_lots, lambda c: c.data.startswith(f"{ENABLE_LOTS_CBT}:"))
    tg.cbq_handler(disable_lots, lambda c: c.data.startswith(f"{DISABLE_LOTS_CBT}:"))
    
    tg.cbq_handler(delete_group, lambda c: c.data.startswith(f"{DELETE_GROUP_CBT}:"))

    tg.cbq_handler(add_lots_start, lambda c: c.data.startswith(f"{ADD_LOTS_CBT}:"))
    tg.msg_handler(input_add_lots_handler,
                   func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, INPUT_ADD_LOTS_STATE))
    tg.cbq_handler(remove_lots_menu, lambda c: c.data.startswith(f"{REMOVE_LOTS_CBT}:"))
    tg.cbq_handler(remove_one_lot, lambda c: c.data.startswith(f"{REMOVE_ONE_LOT_CBT}:"))


BIND_TO_PRE_INIT = [init]