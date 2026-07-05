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
from datetime import datetime, timedelta
from threading import Thread, Lock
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

SYNC_INTERVAL = 45              # сек: как часто выгружать несинхр. заказы в таблицу
LOT_REGISTRY_INTERVAL = 600     # сек: как часто обновлять реестр лотов
CATCHUP_MAX_PAGES = 10          # предохранитель пагинации догона (10 стр. ≈ до 1000 заказов)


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
        # upsert БЕЗ удаления: распроданные/деактивированные лоты остаются в реестре (active=0),
        # чтобы заказы за оффлайн-окно по ним по-прежнему матчились (раньше был DELETE — лоты
        # «забывались» и заказы получали lot_id=NULL).
        return db.upsert_lots(rows)
    except Exception as exc:
        logger.error("Не удалось обновить реестр лотов: %r", exc)
        logger.debug("TRACEBACK", exc_info=True)
        return 0


def resolve_order_lot(v: "Vertex", description: str) -> dict:
    """
    Определяет ID лота по описанию заказа через реестр лотов в БД. ЕДИНЫЙ проход по всем
    кандидатам (активные + распроданные + история названий): побеждает самое длинное (наиболее
    конкретное) совпадение, где бы оно ни лежало. Двухпроходная схема «сначала только активные»
    ошибалась: заказ распроданного «660 uc…» матчился с активным коротким «60 uc…», не дойдя
    до истории. Активность лота — только тай-брейк при ТОЧНОМ равенстве совпадений (иначе
    исторические названия давали ложную неоднозначность).
    Возвращает dict от match_lot: lot_id, title, ambiguous, tied_ids.
    """
    empty = {"lot_id": None, "title": None, "ambiguous": False, "tied_ids": []}
    db = getattr(v, "db", None)
    if not db:
        return empty
    try:
        all_candidates = list(db.get_lot_candidates(active_only=False))
        match = match_lot(description, all_candidates)
        if match["lot_id"] is None or not match["ambiguous"]:
            return match
        # Ничья между лотами. Тай-брейк 1: ТЕКУЩЕЕ название активного лота бьёт историческое —
        # иначе старое имя переименованного лота А ложно спорило бы с текущим именем лота Б.
        active_current = list(db.get_lot_candidates(active_only=True))
        sub = match_lot(description, active_current)
        if (sub["lot_id"] is not None and not sub["ambiguous"]
                and int(sub["lot_id"]) in {int(i) for i in match["tied_ids"]}):
            return sub
        # Тай-брейк 2: если ровно один из споривших лотов активен — он и есть ответ.
        active_ids = {int(i) for i, _ in active_current}
        tied_active = [i for i in match["tied_ids"] if int(i) in active_ids]
        if len(tied_active) == 1:
            return match_lot(description,
                             [(i, t) for i, t in all_candidates if int(i) == int(tied_active[0])])
        return match
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return empty


def reresolve_unmatched_orders(v: "Vertex") -> int:
    """
    Самолечение: пробует заново определить лот у заказов с lot_id=NULL (после обновления реестра).
    Как только распроданный лот вернулся в профиль (или нашёлся в истории названий), его старые
    NULL-заказы дозаполняются и помечаются на ресинк — строка в таблице обновится по ID заказа.
    Без Telegram-алертов (фоновая доводка). Возвращает число вылеченных заказов.
    """
    db = getattr(v, "db", None)
    if not db:
        return 0
    try:
        rows = db.get_unmatched_orders()
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return 0
    healed = 0
    for row in rows:
        try:
            match = resolve_order_lot(v, row["description"])
            if match["lot_id"] is not None and not match["ambiguous"]:
                db.set_order_lot(row["order_id"], match["lot_id"], match["title"])
                healed += 1
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    if healed:
        logger.info(f"Реестр: дозаполнен ID лота у {healed} заказ(ов) — лот вернулся в реестр/историю.")
    return healed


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
    # Берём РЕАЛЬНУЮ дату заказа из FunPay (order.date), а не время обработки — иначе у заказов
    # из сверки в таблице стоит сегодняшняя дата вместо настоящей.
    order_dt = getattr(order, "date", None) or datetime.now()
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
            order_date=order_dt.strftime("%d.%m.%Y"),
            order_time=order_dt.strftime("%H:%M"),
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
_SYNC_LOCK = Lock()   # чтобы две выгрузки не шли параллельно и не дублировали строки в таблице


def sync_pending_orders(v: "Vertex") -> int:
    """Выгружает несинхронизированные заказы из БД в Google Sheets. Возвращает кол-во выгруженных."""
    db = getattr(v, "db", None)
    spreadsheet = getattr(v, "spreadsheet", None)
    if not db or not spreadsheet:
        return 0

    # Параллельные вызовы (событие нового заказа + фоновый цикл) без блокировки читают один и тот
    # же список несинхр. заказов и дописывают их в таблицу ДВАЖДЫ — дубли строк. Если синхронизация
    # уже идёт, выходим: оставшиеся заказы уйдут при следующем проходе.
    if not _SYNC_LOCK.acquire(blocking=False):
        return 0
    try:
        try:
            pending = db.get_unsynced_orders()
        except Exception as exc:
            logger.error("Не удалось получить несинхр. заказы: %r", exc)
            return 0
        if not pending:
            return 0

        # Читаем лист и колонку A ОДИН раз на весь пакет (а не на каждый заказ) — иначе
        # выгрузка бэклога упирается в квоту Google Sheets по чтениям в минуту.
        try:
            worksheet = vertex_tools.get_worksheet(spreadsheet)
            col_ids = worksheet.col_values(1) if worksheet else None
        except Exception as exc:
            logger.error("Не удалось прочитать таблицу для синхронизации: %r", exc)
            logger.debug("TRACEBACK", exc_info=True)
            return 0

        synced = 0
        for row in pending:
            try:
                vertex_tools.upsert_order_row(spreadsheet, dict(row), worksheet=worksheet, col_ids=col_ids)
                # Снимок status/lot_id: если заказ изменился, пока шла выгрузка (новый статус или
                # вылеченный лот), пометка не применится и заказ уйдёт повторно со свежими данными.
                db.mark_synced(row["order_id"], status=row["status"], lot_id=row["lot_id"])
                synced += 1
            except Exception as exc:
                logger.error("Ошибка синхронизации заказа %s в таблицу: %r", row["order_id"], exc)
                logger.debug("TRACEBACK", exc_info=True)
                # оставляем synced=0 -> попробуем снова в следующий раз
        if synced:
            logger.info("Синхронизировано заказов в таблицу: %d.", synced)
        return synced
    finally:
        _SYNC_LOCK.release()


# ------------------------------------------------ догон заказов после офлайна
def catch_up_missed_orders(v: "Vertex") -> int:
    """
    Догоняет заказы, пропущенные пока бот был офлайн (сбой FunPay, перезапуск, падение).

    Тянет заказы через get_sells (от свежих к старым, с пагинацией) и дописывает те, которых
    нет в БД, ПОКА не встретит первый УЖЕ ИЗВЕСТНЫЙ заказ (order_exists) — это граница «докуда
    мы дошли в прошлый раз». Всё, что новее границы, — пропущенные за офлайн заказы; на границе
    останавливаемся. Никаких дат (они у FunPay/сервера ненадёжны), только ID заказов.

    Если БД пуста — догонять не от чего (нет границы), иначе утащили бы всю историю; в этом
    случае просто выходим (чистый старт: учёт пойдёт с новых заказов).
    Возвращает число дописанных заказов.
    """
    db = getattr(v, "db", None)
    account = getattr(v, "account", None)
    if not db or not account:
        return 0
    try:
        if db.orders_count() == 0:
            logger.info("Догон: БД пуста — границы нет, историю не тяну (учёт с новых заказов).")
            # Говорим об этом владельцу ЯВНО: пустая БД = продажи до этого момента в учёт не попадут
            # (иначе это выглядит как «пропуски» — см. инцидент 2026-07-05 с ручной очисткой таблицы).
            tg = getattr(v, "telegram", None)
            if tg:
                try:
                    from tg_bot.utils import NotificationTypes
                    tg.send_notification(
                        "ℹ️ <b>Учёт заказов: БД пуста — начинаю с чистого листа.</b>\n\n"
                        "Историю продаж не тяну (нет границы «докуда дошли в прошлый раз»). "
                        "Заказы, проданные ДО этого момента, в БД/таблицу не попадут. "
                        "Учёт пойдёт с первого нового заказа.",
                        notification_type=NotificationTypes.critical,
                    )
                except Exception:
                    logger.debug("TRACEBACK", exc_info=True)
            return 0
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return 0

    added = 0
    start_from = None
    reached_known = False
    for _ in range(CATCHUP_MAX_PAGES):
        try:
            next_from, page = account.get_sells(start_from=start_from)
        except Exception as exc:
            logger.error("Догон заказов: не удалось получить список продаж: %r", exc)
            logger.debug("TRACEBACK", exc_info=True)
            break

        for order in page:
            if db.order_exists(order.id):
                reached_known = True
                logger.info("Догон: дошёл до известного заказа %s — останавливаюсь.", order.id)
                break  # дальше только уже учтённые заказы
            try:
                if register_order(v, order):
                    added += 1
            except Exception:
                logger.debug("TRACEBACK", exc_info=True)
                continue

        if reached_known or not next_from:
            break
        start_from = next_from

    logger.info("Догон: добавлено пропущенных за офлайн заказов: %d.", added)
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


def lot_registry_loop(v: "Vertex") -> None:
    """
    Периодически обновляет реестр лотов (для сопоставления заказ -> ID лота), чтобы подхватывать
    новые лоты. Историю заказов не сверяем.
    """
    logger.info("Цикл обновления реестра лотов запущен.")
    while True:
        time.sleep(LOT_REGISTRY_INTERVAL)
        try:
            refresh_lot_registry(v)
            reresolve_unmatched_orders(v)   # самолечение NULL-заказов, когда лот вернулся в реестр
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)


def _startup_catchup(v: "Vertex") -> None:
    """Догон при старте (в отдельном потоке, чтобы не задерживать старт прослушки событий)."""
    try:
        catch_up_missed_orders(v)
        reresolve_unmatched_orders(v)   # долечить NULL-заказы прошлых запусков до выгрузки
        sync_pending_orders(v)   # выгрузить и догнанные, и любые оставшиеся несинхр. заказы
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def start_order_sync(v: "Vertex") -> None:
    """
    Учёт заказов: новые заказы пишутся по событиям (NewOrderEvent), а при старте догоняются
    заказы, пропущенные пока бот был офлайн — по ID, до первого уже известного заказа
    (см. catch_up_missed_orders). Историю целиком не тянем; на пустой БД догон не работает.
    """
    if not getattr(v, "db", None):
        return
    refresh_lot_registry(v)          # реестр лотов для сопоставления заказ -> ID лота
    Thread(target=_startup_catchup, args=(v,), daemon=True).start()  # догон офлайн-заказов
    Thread(target=sync_loop, args=(v,), daemon=True).start()
    Thread(target=lot_registry_loop, args=(v,), daemon=True).start()
