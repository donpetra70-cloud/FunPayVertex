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
    logger.info(f"$CYANShop sync запущен (Часть B: порог цены, интервал {_poll_interval(v)}с).")
    time.sleep(30)   # дать боту прогрузиться
    while True:
        if getattr(v, "run_id", 0) != instance_id:
            return
        try:
            sync_prices(v)          # Часть B: порог цены (read-only по магазину)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        try:
            restock_lots(v)         # Часть A: авто-ресток (ТРАТИТ деньги + пишет в FunPay)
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
            logger.warning(f"Shop: позиция {position_id} (лот {lot_id}) не прочитана: {e}")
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
        logger.warning(f"Shop: позиция {position_id} вернула цену {price} — пропуск (защита от битой цены)")
        return False

    dump_row = v.db.get_dumping_lot(lot_id)
    if dump_row is None:
        # Нет строки демпинга — писать некуда и незачем: демпер обрабатывает только свои лоты и
        # авто-регистрирует лоты профиля, так что строка появится позже.
        logger.debug(f"Shop: у лота {lot_id} нет строки демпинга — синк цены пропущен")
        return False

    cur_raw = dump_row["product_price"]
    try:
        cur = float(cur_raw) if cur_raw not in (None, "") else None
    except (TypeError, ValueError):
        cur = None
    if cur is not None and abs(cur - price) <= PRICE_EPSILON:
        return False   # без изменений — не создаём лишних записей

    if v.db.set_dumping_field(lot_id, "product_price", str(price)):
        logger.info(f"$MAGENTAShop: лот {lot_id} product_price {cur_raw} -> {price}")
        return True
    return False


# =========================== Часть A: авто-ресток ===========================
# Покупает ключи в DPGame и дописывает их в родную Авто-выдачу FunPay (secrets), когда лот пустеет.
# ТРАТИТ деньги и ПИШЕТ в FunPay. Принцип «оплаченные ключи не теряются»: купили -> буфер shop_keys
# (delivered=0) -> в secrets + save_lot -> пометить выданными; при сбое save_lot коды остаются в
# буфере и досылаются в следующем цикле (с дедупом против текущих secrets — без задвоения).
_ALERT_TS: dict[str, float] = {}
ALERT_THROTTLE = 6 * 3600          # не повторять один и тот же алерт чаще, чем раз в N секунд
MAX_BUYS_PER_CYCLE = 20            # страховка от рантайм-бага: не более N покупок за один проход


def _alert(v, key: str, text: str) -> None:
    """Троттлящийся КРИТИЧЕСКИЙ алерт владельцу (нехватка баланса/стока, сбой). Не роняет цикл."""
    now = time.time()
    if now - _ALERT_TS.get(key, 0) < ALERT_THROTTLE:
        return
    _ALERT_TS[key] = now
    logger.warning(f"Ресток: {text}")
    tg = getattr(v, "telegram", None)
    if not tg:
        return
    try:
        from tg_bot.utils import NotificationTypes
        tg.send_notification(f"🛒 <b>Авто-ресток</b>\n\n{text}", notification_type=NotificationTypes.critical)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _notify_ok(v, text: str) -> None:
    """Информационное уведомление об успешном рестоке (обычный тип, без троттлинга)."""
    tg = getattr(v, "telegram", None)
    if not tg:
        return
    try:
        from tg_bot.utils import NotificationTypes
        tg.send_notification(f"🛒 <b>Авто-ресток</b>\n\n{text}", notification_type=NotificationTypes.other)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _secrets_lines(text) -> list[str]:
    return [s for s in (text or "").split("\n") if s.strip()]


def restock_lots(v) -> int:
    """Проход авто-рестока по лотам с restock_enabled=1 и привязанной позицией. Возвращает число
    реально пополненных лотов. ТРАТИТ деньги и пишет в FunPay."""
    db = getattr(v, "db", None)
    shop = getattr(v, "shop", None)
    acc = getattr(v, "account", None)
    if not (db and shop and acc):
        return 0
    done = buys = 0
    for row in db.list_shop_restock_enabled():
        if buys >= MAX_BUYS_PER_CYCLE:
            _alert(v, "mass_buy",
                   f"Ресток остановлен: за один проход достигнут лимит покупок ({MAX_BUYS_PER_CYCLE}). "
                   "Похоже на аномалию — проверьте настройки/логи.")
            break
        try:
            appended, bought = _restock_one(v, row)
            done += 1 if appended else 0
            buys += 1 if bought else 0
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return done


def _restock_one(v, row) -> tuple[bool, bool]:
    """Ресток одного лота. -> (пополнили_ли_FunPay, была_ли_покупка)."""
    db, shop, acc = v.db, v.shop, v.account
    lot_id = row["lot_id"]
    position_id = row["position_id"]
    min_stock = row["min_stock"] or 0
    buy_restock = row["buy_restock"] or 0

    lot_fields = acc.get_lot_fields(int(lot_id))
    if lot_fields is None:
        logger.debug(f"Ресток: лот {lot_id} не найден на FunPay — пропуск")
        return False, False
    if lot_fields.fields.get("auto_delivery", "") != "on":
        _alert(v, f"noad_{lot_id}",
               f"Лот <code>{lot_id}</code> помечен для рестока, но у него ВЫКЛЮЧЕНА Авто-выдача FunPay — "
               "докупка невозможна (некуда класть ключи). Включите Авто-выдачу на лоте.")
        return False, False

    # 1) Досыл из буфера (коды прошлого сбоя) ДО решения о покупке. Если досыл не удался (save_lot
    #    упал) — не покупаем ещё (не компаундим), подождём следующего цикла.
    _flush_buffer(v, lot_id, lot_fields)
    if db.count_undelivered_keys(lot_id) > 0:
        return False, False

    current = _secrets_lines(lot_fields.fields.get("secrets", ""))
    if len(current) >= min_stock or buy_restock < 1:
        return False, False

    # 2) Проверка баланса и цены.
    try:
        balance = float(shop.get_me().get("balance") or 0)
        price = float(shop.get_position(position_id).get("price") or 0)
    except Exception as e:
        logger.warning(f"Ресток: не удалось получить баланс/цену DPGame (лот {lot_id}): {e}")
        return False, False
    cost = price * buy_restock
    if balance < cost:
        _alert(v, "dpgame_no_balance",
               f"Закончился баланс DPGame — не могу пополнить лот <code>{lot_id}</code> "
               f"(нужно ~{cost:.3f}, на балансе {balance:.3f}). Пополните баланс — ресток возобновится сам.")
        return False, False

    # 3) Покупка. Раздельные алерты по причине; привязка НЕ удаляется -> ресток сам возобновится.
    try:
        purchase = shop.purchase(position_id, buy_restock)
    except ShopAPIError as e:
        if e.code == "insufficient_products":
            _alert(v, f"dpgame_no_stock_{position_id}",
                   f"Закончился сток DPGame по позиции {position_id} — не могу пополнить лот "
                   f"<code>{lot_id}</code>. Добавьте ключи — ресток возобновится сам.")
        elif e.code == "insufficient_balance":
            _alert(v, "dpgame_no_balance",
                   f"Закончился баланс DPGame — не могу пополнить лот <code>{lot_id}</code>. "
                   "Пополните баланс — ресток возобновится сам.")
        else:
            _alert(v, f"buyerr_{lot_id}", f"Ошибка покупки DPGame для лота <code>{lot_id}</code>: {e}")
        return False, False

    codes = purchase.get("products") or []
    if not codes:
        logger.warning(f"Ресток: покупка для лота {lot_id} вернула 0 кодов")
        return False, True

    # 4) БУФЕР ПЕРВЫМ — деньги потрачены, коды не теряем.
    db.add_shop_keys(lot_id, position_id, purchase.get("id"), codes)

    # 5) Дописать в FunPay (+реактивация) и пометить выданными.
    appended = _flush_buffer(v, lot_id, lot_fields)
    return appended, True


def _flush_buffer(v, lot_id, lot_fields) -> bool:
    """Дописывает невыданные коды из буфера в secrets лота (с дедупом против текущих), реактивирует
    лот, сохраняет и помечает выданными. True — если реально что-то дописал в FunPay."""
    db, acc = v.db, v.account
    pending = db.get_undelivered_keys(lot_id)
    if not pending:
        return False
    current = _secrets_lines(lot_fields.fields.get("secrets", ""))
    seen = set(current)
    to_append, to_mark = [], []
    for k in pending:
        to_mark.append(k["id"])
        if k["code"] not in seen:            # дедуп: коды могли попасть в secrets при сбое до пометки
            to_append.append(k["code"])
            seen.add(k["code"])

    if not to_append:
        # Все коды уже в secrets (сбой после save_lot, но до пометки) — просто помечаем выданными.
        db.mark_shop_keys_delivered(to_mark)
        return False

    lot_fields.edit_fields({"secrets": "\n".join(current + to_append)})
    lot_fields.active = True                 # есть ключи -> лот должен продаваться
    try:
        acc.save_lot(lot_fields)
    except Exception as e:
        logger.warning(f"Ресток: save_lot для лота {lot_id} не удался: {e} — коды в буфере, повтор позже")
        _alert(v, f"savefail_{lot_id}",
               f"Не удалось записать ключи в лот <code>{lot_id}</code>: {e}. Ключи сохранены в буфере, "
               "повторю в следующем цикле.")
        return False

    db.mark_shop_keys_delivered(to_mark)
    logger.info(f"$GREENРесток: лот {lot_id} пополнен на {len(to_append)} ключ(ей).")
    _notify_ok(v, f"Лот <code>{lot_id}</code> пополнен на <b>{len(to_append)}</b> ключ(ей) из DPGame.")
    return True
