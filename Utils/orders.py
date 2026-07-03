"""
Учёт заказов через БД — «единый источник правды» поверх Google Sheets.

Схема надёжности (чинит боль №1: пропуск заказов и пустой ID лота):
  1. Новый заказ -> определяем ID лота (реестр + матчер) -> пишем в БД (локально, надёжно).
  2. БД -> Google Sheets: фоновый цикл выгружает несинхронизированные заказы,
     повторяя попытку при сбоях сети/таблицы.
  3. Сверка: периодически тянем заказы через get_sells и дописываем те, что бот
     пропустил во время сбоя FunPay или простоя.

Все операции с сетью/таблицей обёрнуты в try/except: сбой синхронизации не теряет
заказ (он остаётся в БД с флагом synced=0 и уйдёт при следующей попытке).
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from threading import Thread
from typing import TYPE_CHECKING

from FunPayAPI.common.enums import OrderStatuses
from Utils import vertex_tools
from Utils.lot_matcher import match_lot

if TYPE_CHECKING:
    from vertex import Vertex

logger = logging.getLogger("FPV.orders")

STATUS_NAMES = {
    OrderStatuses.PAID: "Оплачен",
    OrderStatuses.REFUNDED: "Возвращен",
    OrderStatuses.CLOSED: "Закрыт",
}

SYNC_INTERVAL = 45          # сек: как часто выгружать несинхр. заказы в таблицу
RECONCILE_INTERVAL = 600    # сек: как часто сверяться с FunPay (get_sells)


# --------------------------------------------------------------- реестр лотов
def refresh_lot_registry(v: "Vertex") -> int:
    """Пересобирает реестр лотов в БД из профиля продавца (для сопоставления заказ->ID лота)."""
    db = getattr(v, "db", None)
    if not db:
        return 0
    profile = getattr(v, "tg_profile", None) or getattr(v, "profile", None)
    if not profile:
        return 0
    try:
        rows = []
        for lot in profile.get_lots():
            title = getattr(lot, "title", None) or getattr(lot, "description", None)
            if not title:
                continue
            sub = getattr(lot, "subcategory", None)
            sub_id = getattr(sub, "id", None)
            sub_type = getattr(getattr(sub, "type", None), "value", None)
            rows.append((int(lot.id), sub_id, sub_type, title))
        return db.replace_lots(rows)
    except Exception as exc:
        logger.error("Не удалось обновить реестр лотов: %r", exc)
        logger.debug("TRACEBACK", exc_info=True)
        return 0


def resolve_order_lot(v: "Vertex", description: str) -> dict:
    """
    Определяет ID лота по описанию заказа через реестр лотов в БД.
    Возвращает dict от match_lot: lot_id, title, ambiguous, tied_ids.
    """
    empty = {"lot_id": None, "title": None, "ambiguous": False, "tied_ids": []}
    db = getattr(v, "db", None)
    if not db:
        return empty
    try:
        candidates = [(r["lot_id"], r["title"]) for r in db.get_lots()]
    except Exception:
        return empty
    return match_lot(description, candidates)


def _notify_lot_unresolved(v: "Vertex", order, match: dict, notify: bool) -> None:
    """Логирует (и при notify=True шлёт в Telegram) неопределённый/неоднозначный ID лота."""
    if match["ambiguous"]:
        logger.warning("Заказ %s: ID лота НЕОДНОЗНАЧЕН (совпали лоты %s) по описанию %r.",
                       order.id, match["tied_ids"], order.description)
    else:
        logger.warning("Заказ %s: не удалось определить ID лота по описанию %r.",
                       order.id, order.description)
    if not notify:
        return
    tg = getattr(v, "telegram", None)
    if not tg:
        return
    try:
        from tg_bot.utils import NotificationTypes, escape
        text = (f"⚠️ <b>Заказ <code>{order.id}</code>: не определён ID лота для таблицы</b>\n"
                f"<code>{escape(str(order.description))}</code>")
        if match["ambiguous"]:
            ids = ", ".join(str(i) for i in match["tied_ids"])
            text += f"\n\nСовпало несколько лотов: <code>{ids}</code>\nПроверьте строку в таблице вручную."
        else:
            text += "\n\nЛот не найден в реестре. Проверьте строку в таблице вручную."
        tg.send_notification(text, notification_type=NotificationTypes.critical)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


# --------------------------------------------------------- регистрация заказов
def register_order(v: "Vertex", order, notify: bool = False) -> bool:
    """
    Идемпотентно регистрирует заказ в БД с определением ID лота.
    order — OrderShortcut (из события нового заказа или из get_sells).
    notify=True (только для живых новых заказов) — шлёт в Telegram алерт, если ID
    лота не определён или неоднозначен. Сверка старых заказов вызывает с notify=False,
    чтобы не спамить.
    Возвращает True, если заказ новый.
    """
    db = getattr(v, "db", None)
    if not db:
        return False

    match = resolve_order_lot(v, order.description)
    lot_id, lot_title = match["lot_id"], match["title"]
    now = datetime.now()
    amount = order.amount or 1
    status = STATUS_NAMES.get(order.status, "Неизвестно")

    try:
        is_new = db.insert_order(
            order_id=order.id,
            lot_id=lot_id,
            lot_title=lot_title,
            description=order.description,
            unit_price=round(order.price / amount, 4),
            amount=amount,
            total_price=order.price,
            status=status,
            buyer=order.buyer_username,
            order_date=now.strftime("%d.%m.%Y"),
            order_time=now.strftime("%H:%M"),
        )
    except Exception as exc:
        logger.error("Не удалось записать заказ %s в БД: %r", order.id, exc)
        logger.debug("TRACEBACK", exc_info=True)
        return False

    if is_new and (lot_id is None or match["ambiguous"]):
        _notify_lot_unresolved(v, order, match, notify)
    return is_new


def register_status_change(v: "Vertex", order) -> None:
    """Обновляет статус заказа в БД (пометит на ресинхронизацию в таблицу)."""
    db = getattr(v, "db", None)
    if not db:
        return
    status = STATUS_NAMES.get(order.status, "Неизвестно")
    try:
        # Если заказа ещё нет в БД (пропущен) — сначала регистрируем.
        if not db.order_exists(order.id):
            register_order(v, order)
        db.set_order_status(order.id, status)
    except Exception as exc:
        logger.error("Не удалось обновить статус заказа %s: %r", order.id, exc)
        logger.debug("TRACEBACK", exc_info=True)


# ------------------------------------------------ синхронизация с Google Sheets
def sync_pending_orders(v: "Vertex") -> int:
    """Выгружает несинхронизированные заказы из БД в Google Sheets. Возвращает кол-во выгруженных."""
    db = getattr(v, "db", None)
    spreadsheet = getattr(v, "spreadsheet", None)
    if not db or not spreadsheet:
        return 0

    synced = 0
    try:
        pending = db.get_unsynced_orders()
    except Exception as exc:
        logger.error("Не удалось получить несинхр. заказы: %r", exc)
        return 0

    for row in pending:
        try:
            vertex_tools.upsert_order_row(spreadsheet, dict(row))
            db.mark_synced(row["order_id"])
            synced += 1
        except Exception as exc:
            logger.error("Ошибка синхронизации заказа %s в таблицу: %r", row["order_id"], exc)
            logger.debug("TRACEBACK", exc_info=True)
            # оставляем synced=0 -> попробуем снова в следующий раз
    if synced:
        logger.info("Синхронизировано заказов в таблицу: %d.", synced)
    return synced


# ----------------------------------------------------------- сверка с FunPay
def seed_from_sheet(v: "Vertex") -> int:
    """
    Первичное заполнение: помечает уже присутствующие в таблице заказы как
    синхронизированные, чтобы сверка не дублировала их.
    """
    db = getattr(v, "db", None)
    spreadsheet = getattr(v, "spreadsheet", None)
    if not db or not spreadsheet:
        return 0
    try:
        existing_ids = vertex_tools.get_sheet_order_ids(spreadsheet)
    except Exception as exc:
        logger.error("Не удалось прочитать ID заказов из таблицы: %r", exc)
        return 0

    seeded = 0
    for oid in existing_ids:
        try:
            if not db.order_exists(oid):
                db.insert_order(order_id=oid, status="Оплачен")
                db.mark_synced(oid)  # уже в таблице
                seeded += 1
        except Exception:
            continue
    if seeded:
        logger.info("В БД засеяно %d уже существующих в таблице заказов.", seeded)
    return seeded


def reconcile_orders(v: "Vertex") -> int:
    """
    Сверяется с FunPay: тянет последние заказы через get_sells и дописывает те,
    которых нет в БД (заказы, пропущенные во время сбоя FunPay или простоя бота).
    """
    db = getattr(v, "db", None)
    if not db or not getattr(v, "account", None):
        return 0
    try:
        _, orders = v.account.get_sells()
    except Exception as exc:
        logger.error("Сверка заказов: не удалось получить список продаж: %r", exc)
        logger.debug("TRACEBACK", exc_info=True)
        return 0

    added = 0
    for order in orders:
        try:
            if db.order_exists(order.id):
                continue
            if register_order(v, order):
                added += 1
        except Exception:
            continue
    if added:
        logger.info("Сверка: добавлено пропущенных заказов: %d.", added)
    return added


# ------------------------------------------------------------------- циклы
def sync_loop(v: "Vertex") -> None:
    logger.info("Цикл синхронизации заказов с таблицей запущен.")
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            sync_pending_orders(v)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)


def reconcile_loop(v: "Vertex") -> None:
    logger.info("Цикл сверки заказов с FunPay запущен.")
    while True:
        time.sleep(RECONCILE_INTERVAL)
        try:
            refresh_lot_registry(v)   # подхватываем новые лоты в реестр
            reconcile_orders(v)
            sync_pending_orders(v)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)


def start_order_sync(v: "Vertex") -> None:
    """Запускает фоновые циклы синхронизации и сверки (вызывается один раз после старта)."""
    if not getattr(v, "db", None):
        return
    refresh_lot_registry(v)
    seed_from_sheet(v)
    sync_pending_orders(v)
    Thread(target=sync_loop, args=(v,), daemon=True).start()
    Thread(target=reconcile_loop, args=(v,), daemon=True).start()
