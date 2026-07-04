# -*- coding: utf-8 -*-
"""Синхронизация с магазином (Фаза 3, Часть B: порог цены).

Демон-цикл в ОСНОВНОМ боте: для каждого FunPay-лота, привязанного к позиции магазина
(shop_restock.position_id), читает цену магазина (наша закупка, read-only) и пишет её в
product_price настроек демпинга. Демпер (отдельный процесс) читает product_price живьём и держит
цену продажи не ниже себестоимости по формуле cost-plus — рестарт не нужен, запись в FunPay здесь
НЕ делается.

Покупок здесь НЕТ (только GET /positions/{id}). Ресток с покупкой + запись в secrets — отдельный
инкремент (Часть A).
"""
from __future__ import annotations

import logging
import time
from threading import Thread

from Utils.shop_client import ShopAPIError

logger = logging.getLogger("FPV.shop")

POLL_INTERVAL_DEFAULT = 480   # 8 мин — как цикл codes_activator; щадящий темп для общего с FunPay IP
PRICE_EPSILON = 1e-6          # не переписываем product_price при незначимой разнице цены


def start_shop_sync(v) -> None:
    """POST_START-хендлер: поднимает демон-цикл, если клиент магазина сконструирован ([Shop].enabled)."""
    if getattr(v, "shop", None) is None:
        return
    Thread(target=shop_sync_loop, args=(v,), daemon=True).start()


def _poll_interval(v) -> int:
    try:
        return max(60, int(v.MAIN_CFG["Shop"].get("pollInterval", POLL_INTERVAL_DEFAULT)))
    except Exception:
        return POLL_INTERVAL_DEFAULT


def shop_sync_loop(v) -> None:
    """Фоновый демон. Останавливается при смене run_id (перезапуск вертекса), как process_events."""
    instance_id = getattr(v, "run_id", 0)
    logger.info("$CYANShop sync запущен (Часть B: порог цены, интервал %sс).", _poll_interval(v))
    time.sleep(30)   # дать боту прогрузиться
    while True:
        if getattr(v, "run_id", 0) != instance_id:
            return
        try:
            sync_prices(v)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        # Heartbeat: мониторинг здоровья (Utils/health.py) алертит, если синк молчит.
        try:
            v.db.set_meta("shop_sync_heartbeat_ts", str(int(time.time())))
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        time.sleep(_poll_interval(v))


def sync_prices(v) -> int:
    """Один проход синхронизации цен. Возвращает число реально обновлённых лотов."""
    db = getattr(v, "db", None)
    shop = getattr(v, "shop", None)
    if db is None or shop is None:
        return 0
    updated = 0
    for row in db.list_shop_mapped():
        lot_id = row["lot_id"]
        position_id = row["position_id"]
        try:
            if _sync_one(v, lot_id, position_id):
                updated += 1
        except ShopAPIError as e:
            logger.warning("Shop: позиция %s (лот %s) не прочитана: %s", position_id, lot_id, e)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return updated


def _sync_one(v, lot_id, position_id) -> bool:
    """Читает цену позиции магазина и пишет её в product_price лота, если изменилась. True — если записал."""
    pos = v.shop.get_position(position_id)
    try:
        price = float(pos.get("price"))
    except (TypeError, ValueError):
        return False
    if price <= 0:
        logger.warning("Shop: позиция %s вернула цену %s — пропуск (защита от битой цены)", position_id, price)
        return False

    dump_row = v.db.get_dumping_lot(lot_id)
    if dump_row is None:
        # Нет строки демпинга — писать некуда и незачем: демпер обрабатывает только свои лоты и
        # авто-регистрирует лоты профиля, так что строка появится позже.
        logger.debug("Shop: у лота %s нет строки демпинга — синк цены пропущен", lot_id)
        return False

    cur_raw = dump_row["product_price"]
    try:
        cur = float(cur_raw) if cur_raw not in (None, "") else None
    except (TypeError, ValueError):
        cur = None
    if cur is not None and abs(cur - price) <= PRICE_EPSILON:
        return False   # без изменений — не создаём лишних записей

    if v.db.set_dumping_field(lot_id, "product_price", str(price)):
        logger.info("$MAGENTAShop: лот %s product_price %s -> %s", lot_id, cur_raw, price)
        return True
    return False
