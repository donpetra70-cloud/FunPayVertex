"""
Панель «Магазин / Ресток» лота (Фаза 3). Плагин ПУ: привязка FunPay-лота к позиции магазина
(shop_restock.position_id) + настройки авто-рестока (MIN_STOCK / BUY_RESTOCK) + тумблер
авто-рестока. Открывается из панели демпера (кнопка «🛒 Магазин / Ресток»).
1 продажа FunPay = 1 строка secrets. Обычный лот — 1 ключ одной позиции в строке. Комбо-лот
(shop_restock.recipe, кнопка «🧩 Состав (комбо)») — несколько ключей РАЗНЫХ позиций в одной строке:
состав «69x1 + 68x2» = ресток покупает 1 ключ позиции 69 и 2 ключа позиции 68, пишет их одной
строкой «KEY + KEY + KEY», себестоимость продажи (минималка демпера) = сумма закупок трёх ключей.
Порог и докупка считаются в продажах (строках).

Часть B (синк цены) использует привязку сразу. Часть A (авто-докупка) — следующий инкремент.
Здесь НЕТ покупок и записи в FunPay: только чтение позиции (get_position) для проверки/показа и
запись настроек в БД (shop_restock).

Чистая логика (bind_position / set_restock_int / format_shop_panel_text / shop_panel_kb) вынесена на
уровень модуля и покрыта тестами (tests/test_shop.py); init_shop_cp только связывает её с коллбэками.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from telebot.types import Message, CallbackQuery, InlineKeyboardMarkup as K, InlineKeyboardButton as B

if TYPE_CHECKING:
    from vertex import Vertex
from tg_bot import CBT
from Utils.db import parse_recipe, format_recipe, BUNDLE_SEP

logger = logging.getLogger("TGBot")

# Внутренние callback-префиксы панели магазина (вход — CBT.SHOP_LOT из панели демпера).
_BIND = "shop.bind"
_SEARCH = "shop.search"
_PICK = "shop.pick"
_UNBIND = "shop.unbind"
_TOGGLE = "shop.toggle"
_EMIN = "shop.emin"
_EBUY = "shop.ebuy"
_RECIPE = "shop.recipe"


# =============================== чистая логика ===============================
def parse_int(s, minv=None):
    try:
        n = int(str(s).strip())
    except (ValueError, TypeError):
        return None
    if minv is not None and n < minv:
        return None
    return n


def is_operator(pos) -> bool:
    """Позиция магазина выполняется оператором (донат в игру), а не выдаёт ключи."""
    return str((pos or {}).get("fulfillment_type") or "").lower() == "operator"


def bind_position(v, lot_id, position_id_raw) -> tuple[bool, str]:
    """Проверяет position_id через магазин (защита от опечатки -> покупки чужого товара) и сохраняет
    привязку. Требует включённого магазина. -> (ok, текст для пользователя, HTML)."""
    shop = getattr(v, "shop", None)
    if shop is None:
        return False, "❌ Магазин выключен. Включите <b>[Shop]</b> и задайте токен, затем привяжите позицию."
    pid = parse_int(position_id_raw, minv=1)
    if pid is None:
        return False, "❌ Нужен ID позиции — целое число больше 0."
    try:
        pos = shop.get_position(pid)
    except Exception as e:
        return False, f"❌ Позиция {pid} не найдена в магазине: {e}"
    if is_operator(pos):
        # Операторская позиция: ключей нет, покупка делается после оплаты на данные покупателя.
        v.db.set_shop_restock(lot_id, position_id=pid, recipe="", operator=1, restock_enabled=0)
        try:   # лот мог быть создан только что: без записи в реестре заказ на него не опознать
            from Utils import orders as orders_mod
            orders_mod.refresh_lot_registry(v)
        except Exception:
            pass
        return True, (f"✅ Лот привязан к <b>операторской</b> позиции <code>{pid}</code>:\n"
                      f"<b>{pos.get('name')}</b> · закупка <b>{pos.get('price')}</b>\n"
                      "После оплаты бот сам попросит у покупателя почту аккаунта, купит позицию в "
                      "DPGame и передаст оператору код из письма. Авто-выдачу FunPay на этом лоте "
                      "держите выключенной.")
    v.db.set_shop_restock(lot_id, position_id=pid, recipe="", operator=0)   # обычный лот: состав сбрасывается
    return True, (f"✅ Лот привязан к позиции <code>{pid}</code>:\n"
                  f"<b>{pos.get('name')}</b> · закупка <b>{pos.get('price')}</b> · "
                  f"в наличии <b>{pos.get('products_available')}</b>")


def set_restock_int(v, lot_id, field, raw) -> tuple[bool, str]:
    """Устанавливает целочисленное поле рестока. field: min_stock / buy_restock."""
    n = parse_int(raw, minv=0)
    if n is None:
        return False, "❌ Нужно целое число ≥ 0."
    v.db.set_shop_restock(lot_id, **{field: n})
    return True, "✅ Сохранено."


def lot_recipe(row) -> list[tuple[int, int]]:
    """Состав одной продажи лота по строке shop_restock: [(position_id, кол-во)]; [] — не привязан."""
    if not row or row["position_id"] is None:
        return []
    if row["recipe"]:
        try:
            return parse_recipe(row["recipe"])
        except ValueError:
            return []
    return [(int(row["position_id"]), 1)]


def set_recipe(v, lot_id, raw) -> tuple[bool, str]:
    """Задаёт состав комбо-лота («69x1 + 68x2»). Каждая позиция проверяется через магазин (защита
    от опечатки -> покупки чужого товара). Состав из одного ключа («69») = обычная привязка.
    -> (ok, текст для пользователя, HTML)."""
    shop = getattr(v, "shop", None)
    if shop is None:
        return False, "❌ Магазин выключен. Включите <b>[Shop]</b> и задайте токен, затем задайте состав."
    try:
        recipe = parse_recipe(raw)
    except ValueError as e:
        return False, f"❌ Состав не принят: {e}."
    rows, total = [], 0.0
    for pid, qty in recipe:
        try:
            pos = shop.get_position(pid)
        except Exception as e:
            return False, f"❌ Позиция {pid} не найдена в магазине: {e}"
        if is_operator(pos):
            if len(recipe) > 1 or qty > 1:
                return False, (f"❌ Позиция {pid} — операторская (выполняется человеком, ключей нет). "
                               "В комбо-лот её добавить нельзя: привяжите её к отдельному лоту по ID.")
            return bind_position(v, lot_id, pid)
        try:
            total += float(pos.get("price")) * qty
        except (TypeError, ValueError):
            pass
        rows.append(f"• <code>{pid}</code> × {qty} — <b>{pos.get('name')}</b> · закупка "
                    f"<b>{pos.get('price')}</b> · в наличии <b>{pos.get('products_available')}</b>")
    keys = sum(q for _, q in recipe)
    v.db.set_shop_restock(lot_id, position_id=recipe[0][0], operator=0,
                          recipe=format_recipe(recipe) if keys > 1 else "")
    if keys == 1:
        return True, "✅ Обычный лот (1 ключ в продаже):\n" + rows[0]
    return True, (f"✅ Состав сохранён — <b>{keys}</b> ключа(ей) в одной продаже:\n" + "\n".join(rows)
                  + f"\nСтрока лота: <code>{BUNDLE_SEP.join(['KEY'] * keys)}</code> · закупка за "
                    f"продажу ≈ <b>{total:g}</b>\n"
                  "Порог и докупка считаются в продажах (строках). Строки, которые уже лежат в "
                  "лоте, не меняются — проверьте, что среди них нет строк старого состава.")


def can_enable_restock(row) -> tuple[bool, str]:
    """Проверка перед включением рестока: с порогом 0 цикл молча никогда не покупает
    (len(секретов) >= 0 всегда истинно), поэтому включаем только настроенный лот."""
    if not row or row["position_id"] is None:
        return False, "Сначала привяжите позицию магазина."
    if row["operator"]:
        return False, ("Позиция операторская — ключей у неё нет, докупать нечего. Такие заказы бот "
                       "выполняет после оплаты сам.")
    if (row["min_stock"] or 0) < 1:
        return False, "Задайте «Порог остатка» ≥ 1 — с порогом 0 ресток никогда не сработает."
    if (row["buy_restock"] or 0) < 1:
        return False, "Задайте «Докупать за раз» ≥ 1 — иначе нечего покупать."
    return True, ""


def format_shop_panel_text(v, lot_id) -> str:
    row = v.db.get_shop_restock(lot_id)
    pid = row["position_id"] if row else None
    restock_on = bool(row and row["restock_enabled"])
    min_stock = (row["min_stock"] if row else 0) or 0
    buy = (row["buy_restock"] if row else 0) or 0
    recipe = lot_recipe(row)
    combo = sum(q for _, q in recipe) > 1
    shop = getattr(v, "shop", None)
    operator = bool(row and row["operator"])

    lines = [f"🛒 <b>Магазин / Ресток — лот <code>{lot_id}</code></b>", ""]
    if pid is None:
        lines.append("Позиция магазина: <b>не привязана</b>")
    elif not combo:
        lines.append(f"Позиция магазина: <code>{pid}</code>")
        if shop is not None:
            try:
                pos = shop.get_position(pid)
                lines.append(f"<b>{pos.get('name')}</b> · закупка <b>{pos.get('price')}</b> · "
                             f"в наличии <b>{pos.get('products_available')}</b>")
            except Exception:
                lines.append("<i>(не удалось получить данные позиции из магазина)</i>")
    else:
        lines.append(f"🧩 Комбо-лот, состав одной продажи: <b>{format_recipe(recipe, pretty=True)}</b>")
        total, known = 0.0, shop is not None
        for part_id, qty in recipe:
            if shop is None:
                lines.append(f"• <code>{part_id}</code> × {qty}")
                continue
            try:
                pos = shop.get_position(part_id)
                lines.append(f"• <code>{part_id}</code> × {qty} — <b>{pos.get('name')}</b> · закупка "
                             f"<b>{pos.get('price')}</b> · в наличии <b>{pos.get('products_available')}</b>")
                total += float(pos.get("price")) * qty
            except Exception:
                known = False
                lines.append(f"• <code>{part_id}</code> × {qty} — <i>(не удалось получить данные позиции)</i>")
        if known:
            lines.append(f"Закупка за одну продажу сейчас: <b>{total:g}</b>")
    try:
        held = v.db.held_by_position(lot_id)
    except Exception:
        held = {}
    if held:
        lines.append("⏳ Куплено и ждёт остальные ключи состава: "
                     + ", ".join(f"позиция {p} — {n} шт." for p, n in sorted(held.items())))
    if operator:
        lines += [
            "",
            "👤 <b>Операторская позиция</b> — выполняется человеком в DPGame, ключей нет.",
            "После оплаты бот просит у покупателя почту аккаунта, покупает позицию и передаёт "
            "оператору код из письма. Ресток для такого лота не используется.",
        ]
        if row["auto_off"]:
            lines.append("🔴 Сейчас лот выключен ботом: позицию нельзя выполнить (недоступна в DPGame "
                         "или не хватает баланса). Включу сам, когда причина уйдёт.")
        if shop is None:
            lines += ["", "⚠️ Магазин выключен ([Shop].enabled=0) — операторские заказы не выполняются."]
        return "\n".join(lines)
    lines += [
        "",
        f"Авто-ресток: <b>{'✅ вкл' if restock_on else '❌ выкл'}</b>",
        f"Докупать, когда на FunPay меньше: <b>{min_stock}</b>",
        f"Докупать за раз: <b>{buy}</b>",
    ]
    if combo:
        lines.append("<i>Порог и докупка — в продажах (строках). За одну докупку: "
                     + ", ".join(f"позиция {p} — {q * buy} шт." for p, q in recipe) + ".</i>")
    if getattr(v, "shop", None) is None:
        lines += ["", "⚠️ Магазин выключен ([Shop].enabled=0) — синк цены и ресток не работают."]
    elif restock_on and (min_stock < 1 or buy < 1):
        lines += ["", "⚠️ Ресток включён, но порог/докупка не заданы (≥ 1) — ничего не купится."]
    return "\n".join(lines)


def shop_panel_kb(v, lot_id) -> K:
    row = v.db.get_shop_restock(lot_id)
    bound = bool(row and row["position_id"] is not None)
    restock_on = bool(row and row["restock_enabled"])
    kb = K()
    kb.row(B("🔗 Привязать по ID", callback_data=f"{_BIND}:{lot_id}"),
           B("🔎 Поиск по названию", callback_data=f"{_SEARCH}:{lot_id}"))
    kb.add(B("🧩 Состав (комбо-лот)", callback_data=f"{_RECIPE}:{lot_id}"))
    if bound and row["operator"]:
        kb.add(B("🗑 Отвязать", callback_data=f"{_UNBIND}:{lot_id}"))
    elif bound:
        kb.add(B(f"♻️ Авто-ресток: {'✅ вкл' if restock_on else '❌ выкл'}", callback_data=f"{_TOGGLE}:{lot_id}"))
        kb.row(B("✏️ Порог остатка", callback_data=f"{_EMIN}:{lot_id}"),
               B("✏️ Докупать", callback_data=f"{_EBUY}:{lot_id}"))
        kb.add(B("🗑 Отвязать", callback_data=f"{_UNBIND}:{lot_id}"))
    kb.add(B("◀️ К лоту", callback_data=f"{CBT.EDIT_ADUMP_LOT}:{lot_id}"))
    return kb


# ============================= плагин (коллбэки) =============================
def init_shop_cp(vtx: "Vertex", *args):
    tg = vtx.telegram
    bot = tg.bot

    def _render(chat_id, message_id, lot_id):
        bot.edit_message_text(format_shop_panel_text(vtx, lot_id), chat_id, message_id,
                              reply_markup=shop_panel_kb(vtx, lot_id))

    def _send_panel(chat_id, lot_id):
        bot.send_message(chat_id, format_shop_panel_text(vtx, lot_id), reply_markup=shop_panel_kb(vtx, lot_id))

    def _lot_from_state(m):
        st = tg.get_state(m.chat.id, m.from_user.id)
        return (st or {}).get("data", {}).get("lot_id")

    def open_shop_lot(c: CallbackQuery):
        tg.clear_state(c.message.chat.id, c.from_user.id)
        lot_id = c.data.split(":")[1]
        _render(c.message.chat.id, c.message.id, lot_id)
        bot.answer_callback_query(c.id)

    def toggle(c: CallbackQuery):
        lot_id = c.data.split(":")[1]
        row = vtx.db.get_shop_restock(lot_id)
        if row and row["restock_enabled"]:
            vtx.db.set_shop_restock(lot_id, restock_enabled=0)
        else:
            ok, why = can_enable_restock(row)
            if not ok:
                return bot.answer_callback_query(c.id, f"❌ {why}", show_alert=True)
            vtx.db.set_shop_restock(lot_id, restock_enabled=1)
        _render(c.message.chat.id, c.message.id, lot_id)
        bot.answer_callback_query(c.id)

    def unbind(c: CallbackQuery):
        lot_id = c.data.split(":")[1]
        vtx.db.set_shop_restock(lot_id, position_id="", recipe="", restock_enabled=0, operator=0, auto_off=0)   # "" -> NULL
        _render(c.message.chat.id, c.message.id, lot_id)
        bot.answer_callback_query(c.id, "Отвязано")

    def bind_start(c: CallbackQuery):
        lot_id = c.data.split(":")[1]
        m = bot.send_message(c.message.chat.id, "🔗 Пришлите <b>ID позиции</b> магазина (число):")
        tg.set_state(c.message.chat.id, m.id, c.from_user.id, _BIND, {"lot_id": lot_id})
        bot.answer_callback_query(c.id)

    def bind_input(m: Message):
        lot_id = _lot_from_state(m)
        tg.clear_state(m.chat.id, m.from_user.id, True)
        ok, text = bind_position(vtx, lot_id, m.text)
        bot.send_message(m.chat.id, text)
        _send_panel(m.chat.id, lot_id)

    def search_start(c: CallbackQuery):
        lot_id = c.data.split(":")[1]
        if getattr(vtx, "shop", None) is None:
            return bot.answer_callback_query(c.id, "Магазин выключен ([Shop].enabled=0)", show_alert=True)
        m = bot.send_message(c.message.chat.id, "🔎 Пришлите <b>название</b> позиции для поиска:")
        tg.set_state(c.message.chat.id, m.id, c.from_user.id, _SEARCH, {"lot_id": lot_id})
        bot.answer_callback_query(c.id)

    def search_input(m: Message):
        lot_id = _lot_from_state(m)
        tg.clear_state(m.chat.id, m.from_user.id, True)
        shop = getattr(vtx, "shop", None)
        if shop is None:
            return bot.send_message(m.chat.id, "Магазин выключен.")
        try:
            results = shop.search_catalog(m.text.strip(), limit=10)
        except Exception as e:
            return bot.send_message(m.chat.id, f"Ошибка поиска: {e}")
        if not results:
            return bot.send_message(m.chat.id, "Ничего не найдено. Попробуйте другое название.")
        kb = K()
        for pos in results[:10]:
            kb.add(B(f"{pos.get('name')} · {pos.get('price')} · {pos.get('products_available')}шт (#{pos.get('id')})",
                     callback_data=f"{_PICK}:{lot_id}:{pos.get('id')}"))
        kb.add(B("◀️ К лоту", callback_data=f"{CBT.EDIT_ADUMP_LOT}:{lot_id}"))
        bot.send_message(m.chat.id, "Выберите позицию для привязки:", reply_markup=kb)

    def pick(c: CallbackQuery):
        _, lot_id, pid = c.data.split(":")
        ok, text = bind_position(vtx, lot_id, pid)
        bot.answer_callback_query(c.id)
        bot.send_message(c.message.chat.id, text)
        _send_panel(c.message.chat.id, lot_id)

    def _edit_int_start(c: CallbackQuery, state, prompt):
        lot_id = c.data.split(":")[1]
        m = bot.send_message(c.message.chat.id, prompt)
        tg.set_state(c.message.chat.id, m.id, c.from_user.id, state, {"lot_id": lot_id})
        bot.answer_callback_query(c.id)

    def _edit_int_input(m: Message, field):
        lot_id = _lot_from_state(m)
        tg.clear_state(m.chat.id, m.from_user.id, True)
        ok, text = set_restock_int(vtx, lot_id, field, m.text)
        bot.send_message(m.chat.id, text)
        _send_panel(m.chat.id, lot_id)

    def emin_start(c): _edit_int_start(c, _EMIN, "✏️ Докупать, когда остаток на FunPay меньше этого числа:")
    def emin_input(m): _edit_int_input(m, "min_stock")
    def ebuy_start(c): _edit_int_start(c, _EBUY, "✏️ Сколько штук докупать за раз:")
    def ebuy_input(m): _edit_int_input(m, "buy_restock")

    def recipe_start(c):
        _edit_int_start(c, _RECIPE,
                        "🧩 Пришлите <b>состав одной продажи</b> — ID позиций магазина и количество ключей:\n"
                        "<code>69x1 + 68x2</code> — 1 ключ позиции 69 и 2 ключа позиции 68 в одной строке.\n"
                        "Просто <code>69</code> — обычный лот (1 ключ).")

    def recipe_input(m: Message):
        lot_id = _lot_from_state(m)
        tg.clear_state(m.chat.id, m.from_user.id, True)
        ok, text = set_recipe(vtx, lot_id, m.text)
        bot.send_message(m.chat.id, text)
        _send_panel(m.chat.id, lot_id)

    tg.cbq_handler(open_shop_lot, lambda c: c.data.startswith(f"{CBT.SHOP_LOT}:"))
    tg.cbq_handler(toggle, lambda c: c.data.startswith(f"{_TOGGLE}:"))
    tg.cbq_handler(unbind, lambda c: c.data.startswith(f"{_UNBIND}:"))
    tg.cbq_handler(bind_start, lambda c: c.data.startswith(f"{_BIND}:"))
    tg.msg_handler(bind_input, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, _BIND))
    tg.cbq_handler(search_start, lambda c: c.data.startswith(f"{_SEARCH}:"))
    tg.msg_handler(search_input, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, _SEARCH))
    tg.cbq_handler(pick, lambda c: c.data.startswith(f"{_PICK}:"))
    tg.cbq_handler(emin_start, lambda c: c.data.startswith(f"{_EMIN}:"))
    tg.msg_handler(emin_input, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, _EMIN))
    tg.cbq_handler(ebuy_start, lambda c: c.data.startswith(f"{_EBUY}:"))
    tg.msg_handler(ebuy_input, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, _EBUY))
    tg.cbq_handler(recipe_start, lambda c: c.data.startswith(f"{_RECIPE}:"))
    tg.msg_handler(recipe_input, func=lambda m: m.text and tg.check_state(m.chat.id, m.from_user.id, _RECIPE))


BIND_TO_PRE_INIT = [init_shop_cp]
