# -*- coding: utf-8 -*-
"""Синхронизация с магазином DPGame: себестоимость лотов (Часть B) и авто-ресток (Часть A).

Демон-цикл в ОСНОВНОМ боте. product_price настроек демпинга — себестоимость лота: демпер
(отдельный процесс) читает её живьём и держит цену продажи не ниже безубытка по формуле cost-plus;
лоты вне демпера получают цену cost-plus отсюда (авто-цена). Откуда берётся себестоимость:
  * лоты С рестоком — по ФАКТУ закупки: самая дорогая закупка среди ключей, которые лежат в лоте,
    пересчитывается только при дозакупе (_flush_fresh). Продаём то, что уже купили, поэтому текущая
    цена магазина роли не играет, а курс вниз не снижает минималку, пока дорогие ключи не проданы;
  * лоты БЕЗ рестока (привязка только ради порога) — по цене магазина, раз в priceSyncInterval
    (sync_prices), т.к. покупок, от которых можно считать, у них нет.

Комбинированные лоты (shop_restock.recipe, например «69x1+68x2»): одна продажа FunPay = несколько
ключей РАЗНЫХ позиций магазина в одной строке secrets («K69 + K68 + K68»). Порог и докупка
считаются в ПРОДАЖАХ (строках); на каждую позицию состава уходит свой заказ в магазин, строка
собирается, когда пришли все ключи (Database.add_shop_keys), а себестоимость продажи = сумма
закупок всех её ключей. Для лотов без рестока — сумма цен магазина по составу.
"""
from __future__ import annotations

import logging
import math
import time
from threading import Thread, Event

from Utils.shop_client import ShopAPIError
from Utils import lot_cache
from Utils.db import BUNDLE_SEP, parse_recipe, format_recipe

logger = logging.getLogger("FPV.shop")

POLL_INTERVAL_DEFAULT = 480   # 8 мин — как цикл codes_activator; щадящий темп для общего с FunPay IP
PRICE_SYNC_INTERVAL_DEFAULT = 3600   # сек; синк цены магазина для лотов БЕЗ рестока
POS_CACHE_TTL = 300           # сек; кэш позиций магазина живёт один проход (страховка от устаревания)
PRICE_EPSILON = 1e-6          # не переписываем product_price при незначимой разнице цены
WITHDRAW_COMISSION = 94       # как в демпере: вывод с FunPay отдаёт 94% от цены лота


def _min_lot_price(shop_price: float, markup_raw) -> float:
    """Минимальная цена лота FunPay (безубыток по формуле демпера): закупка × наценка / 0.94,
    округление ВВЕРХ до копеек. Наценка не задана в панели демпера -> 1.0 (чистый безубыток)."""
    try:
        markup = 1 + float(markup_raw) / 100 if markup_raw not in (None, "") else 1.0
    except (TypeError, ValueError):
        markup = 1.0
    return math.ceil(shop_price * markup / (WITHDRAW_COMISSION / 100) * 100) / 100


def start_shop_sync(v) -> None:
    """POST_START-хендлер: поднимает демон-цикл, если клиент магазина сконструирован ([Shop].enabled)."""
    if getattr(v, "shop", None) is None:
        return
    Thread(target=shop_sync_loop, args=(v,), daemon=True).start()
    Thread(target=order_wait_loop, args=(v,), daemon=True).start()


def _poll_interval(v) -> int:
    try:
        return max(60, int(v.MAIN_CFG["Shop"].get("pollInterval", POLL_INTERVAL_DEFAULT)))
    except Exception:
        return POLL_INTERVAL_DEFAULT


def shop_sync_loop(v) -> None:
    """Фоновый демон. Останавливается при смене run_id (перезапуск вертекса), как process_events."""
    instance_id = getattr(v, "run_id", 0)
    logger.info(f"$CYANShop sync запущен (ресток каждые {_poll_interval(v)} с; цена магазина для лотов "
                f"без рестока — каждые {_shop_cfg_int(v, 'priceSyncInterval', PRICE_SYNC_INTERVAL_DEFAULT)} с).")
    time.sleep(30)   # дать боту прогрузиться
    last_price_sync = 0.0
    while True:
        if getattr(v, "run_id", 0) != instance_id:
            return
        if time.time() - last_price_sync >= _shop_cfg_int(v, "priceSyncInterval",
                                                          PRICE_SYNC_INTERVAL_DEFAULT, minimum=60):
            try:
                sync_prices(v)      # Часть B: цена магазина -> себестоимость лотов БЕЗ рестока
            except Exception:
                logger.debug("TRACEBACK", exc_info=True)
            last_price_sync = time.time()
        try:
            restock_lots(v)         # Часть A: авто-ресток (ТРАТИТ деньги + пишет в FunPay)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        try:
            from Utils import operator_orders
            operator_orders.sync_operator_lots(v)   # выключить/включить операторские лоты по доступности
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        # Heartbeat: мониторинг здоровья (Utils/health.py) алертит, если синк молчит.
        try:
            v.db.set_meta("shop_sync_heartbeat_ts", str(int(time.time())))
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        time.sleep(_poll_interval(v))


def _reset_position_cache(v) -> None:
    """Открывает новый проход: позиции магазина будут перечитаны заново."""
    v._shop_pos_cache = {}


def _position(v, position_id) -> dict:
    """Позиция магазина с кэшем на проход: sync_prices и restock_lots в одном проходе читают одну
    позицию ОДИН раз (раньше — 2-3 раза). Кэш сбрасывает sync_prices в начале прохода; TTL —
    страховка на случай длинного прохода или вызова вне цикла."""
    cache = getattr(v, "_shop_pos_cache", None)
    if cache is None:
        cache = v._shop_pos_cache = {}
    key = int(position_id)
    hit = cache.get(key)
    if hit is not None and time.time() - hit[0] < POS_CACHE_TTL:
        return hit[1]
    pos = v.shop.get_position(key) or {}
    cache[key] = (time.time(), pos)
    return pos


def _shop_stock(pos) -> int | None:
    """Сколько штук позиции можно купить сейчас. None — магазин не сообщил либо позиция
    always_in_stock (под заказ с фондированным шлюзом / операторская) — ограничения нет.
    Иначе available_quantity (под заказ: сколько купить можно прямо сейчас) или products_available
    (локальный пул кодов)."""
    if not pos or pos.get("always_in_stock"):
        return None
    for key in ("available_quantity", "products_available"):
        val = pos.get(key)
        if val is None:
            continue
        try:
            return max(0, int(val))
        except (TypeError, ValueError):
            continue
    return None


def _recipe(row) -> list[tuple[int, int]]:
    """Состав одной продажи лота: [(position_id, кол-во ключей), ...]. Обычный лот —
    [(position_id, 1)]. ValueError — если состав в БД не разбирается (панель такое не сохраняет;
    вызывающий обязан НЕ покупать: с неверным составом покупатель получил бы не тот товар)."""
    try:
        raw = row["recipe"]
    except (KeyError, IndexError):
        raw = None
    if raw not in (None, ""):
        return parse_recipe(raw)
    return [(int(row["position_id"]), 1)]


def _is_combo(recipe) -> bool:
    return sum(q for _, q in recipe) > 1


def _lot_recipe(v, lot_id):
    """Состав лота по БД; None — строки нет/позиция не привязана/состав битый (обращаться как с
    обычным лотом: ключ уже куплен, собрать его не с чем)."""
    try:
        row = v.db.get_shop_restock(lot_id)
        if row is None or row["position_id"] is None:
            return None
        return _recipe(row)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return None


def _buffer_codes(v, lot_id, position_id, purchase_id, codes, unit_cost) -> int:
    """Купленные коды -> буфер. Единая точка для всех путей прихода кодов (обычная покупка, заказ
    «под заказ», сверка). У комбо-лота коды откладываются, пока не придут ключи всех позиций
    состава, и тогда собираются в строку. -> число строк, готовых к выдаче."""
    recipe = _lot_recipe(v, lot_id)
    ready = v.db.add_shop_keys(lot_id, position_id, purchase_id, codes, unit_cost=unit_cost, recipe=recipe)
    if recipe and _is_combo(recipe):
        logger.info(f"Ресток: комбо-лот {lot_id} — позиция {position_id}: получено {len(codes)} "
                    f"ключ(ей), собрано строк: {ready}")
    return ready


def _lines_available(recipe, stocks, held) -> tuple[int | None, int | None]:
    """Сколько продаж можно собрать из стока магазина и уже отложенных ключей.
    -> (число продаж или None — без ограничения, позиция-ограничитель или None).
    stocks: {position_id: штук или None}; None целиком — сток неизвестен."""
    best = short = None
    for pid, qty in recipe:
        st = None if stocks is None else stocks.get(pid)
        if st is None:
            continue
        n = (st + held.get(pid, 0)) // qty
        if best is None or n < best:
            best, short = n, pid
    return best, short


def sync_prices(v) -> int:
    """Один проход синка цены магазина — ТОЛЬКО для лотов, привязанных к позиции без рестока
    (у лотов с рестоком себестоимость считается по факту закупки, см. _flush_fresh).
    Возвращает число реально обновлённых лотов."""
    db = getattr(v, "db", None)
    shop = getattr(v, "shop", None)
    if db is None or shop is None:
        return 0
    _reset_position_cache(v)
    updated = 0
    for row in db.list_shop_mapped():
        if row["restock_enabled"]:
            continue
        lot_id = row["lot_id"]
        position_id = row["position_id"]
        try:
            recipe = _recipe(row)
            if not _is_combo(recipe):
                # Тип позиции (ключи / оператор) мог смениться в магазине — держим флаг актуальным.
                from Utils import operator_orders
                operator_orders.refresh_operator_flag(v, row, _position(v, position_id))
            if _sync_one(v, lot_id, recipe):
                updated += 1
        except ShopAPIError as e:
            logger.warning(f"Shop: позиция {position_id} (лот {lot_id}) не прочитана: {e}")
        except ValueError as e:
            logger.warning(f"Shop: у лота {lot_id} не разобран состав — синк цены пропущен: {e}")
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return updated


def _sync_one(v, lot_id, recipe) -> bool:
    """Читает цены позиций магазина по составу лота, пишет себестоимость ОДНОЙ ПРОДАЖИ (сумма
    цена × кол-во по составу; у обычного лота — просто цена позиции) в product_price лота, если
    изменилась, и держит ПОЛ ЦЕНЫ на самом лоте FunPay для лотов вне демпера.
    True — если что-то реально изменил."""
    price = 0.0
    for position_id, qty in recipe:
        try:
            part = float(_position(v, position_id).get("price"))
        except (TypeError, ValueError):
            return False
        if part <= 0:
            logger.warning(f"Shop: позиция {position_id} вернула цену {part} — пропуск "
                           "(защита от битой цены)")
            return False
        price += part * qty
    price = round(price, 6)

    dump_row = v.db.get_dumping_lot(lot_id)
    if dump_row is None:
        # Нет строки демпинга — писать некуда и незачем: демпер обрабатывает только свои лоты и
        # авто-регистрирует лоты профиля, так что строка появится позже.
        logger.debug(f"Shop: у лота {lot_id} нет строки демпинга — синк цены пропущен")
        return False

    changed = False
    cur_raw = dump_row["product_price"]
    try:
        cur = float(cur_raw) if cur_raw not in (None, "") else None
    except (TypeError, ValueError):
        cur = None
    if cur is None or abs(cur - price) > PRICE_EPSILON:
        if v.db.set_dumping_field(lot_id, "product_price", str(price)):
            logger.info(f"$MAGENTAShop: лот {lot_id} product_price {cur_raw} -> {price}")
            changed = True

    # Авто-цена для лотов ВНЕ демпера (enabled=0): держим цену = закупка × наценка / 0.94.
    # Демперские лоты (enabled=1) держит сам демпер — его min_price_limit считается из того же
    # product_price.
    if not dump_row["enabled"]:
        changed = _enforce_autoprice(v, lot_id, price, dump_row) or changed
    else:
        logger.debug(f"Shop: лот {lot_id} в демпере (enabled=1) — авто-цена пропущена, цену водит демпер")
    return changed


class _NeedFreshLot(Exception):
    """Решение принято по снимку, а лот нужно менять — перечитать с FunPay и пересчитать."""


def _enforce_autoprice(v, lot_id, shop_price: float, dump_row, _fresh: bool = False) -> bool:
    """Авто-цена cost-plus для лота ВНЕ демпера. ВВЕРХ — сразу (защита от продажи в минус),
    причём минималка считается от максимума из текущей закупки и САМОГО ДОРОГОГО непроданного
    ключа. ВНИЗ (закупка подешевела) — только когда среди ключей в продаже не осталось купленных
    дороже текущей закупки и закупка ВСЕХ строк известна: старый дорогой сток не должен уйти в
    минус (FunPay выдаёт строки сверху, дозапись — в конец, так что старые продаются первыми).
    Ключи с неизвестной закупкой (ручные/до обновления) блокируют снижение, повышению не мешают.
    Решение принимается по общему снимку лота (lot_cache); если цену надо менять — лот
    перечитывается с FunPay и решение пересчитывается (_fresh=True). True — если цена изменена."""
    db, acc = v.db, v.account
    if not db.acquire_lot_lock(lot_id, "restock", ttl=60):   # тот же поток, что и ресток
        return False
    try:
        lot = lot_cache.fresh(v, lot_id) if _fresh else lot_cache.get(v, lot_id)
        if lot is None or lot.active is False:
            return False   # неактивный не продаётся — цену выставит ресток при реактивации
        if not _fields_complete(lot):
            return False   # урезанная форма -> save создал бы лот-дубликат; подождём следующего прохода
        cur = getattr(lot, "price", None)
        if cur is None:
            return False
        lines = _secrets_lines(lot.fields.get("secrets", ""))
        max_cost, all_known = db.get_stock_costs(lot_id, lines)
        markup = dump_row["markup"]

        # 1) Пол: закупка (или дорогой непроданный ключ) выше цены -> поднимаем сразу.
        floor_cost = max(shop_price, max_cost) if max_cost is not None else shop_price
        floor = _min_lot_price(floor_cost, markup)
        if cur + 1e-9 < floor:
            if lot_cache.is_cached(lot):
                raise _NeedFreshLot()
            lot.price = floor
            acc.save_lot(lot)
            logger.info(f"$MAGENTAShop: лот {lot_id} поднят до безубытка {cur} -> {floor} "
                        f"(закупка {floor_cost}, наценка {markup or '0'}%)")
            _notify_ok(v, f"Закупка подорожала: цена лота {_lot_ref(v, lot_id, lot)} поднята "
                          f"<b>{cur} → {floor}</b> (закупка {floor_cost}, наценка "
                          f"{markup or '0'}%) — защита от продажи в минус.")
            return True

        # 2) Снижение вслед за подешевевшей закупкой: только когда дорогой сток распродан.
        target = _min_lot_price(shop_price, markup)
        if cur > target + 1e-9:
            if not all_known:
                logger.info(f"Shop: лот {lot_id} НЕ снижаю {cur} -> {target}: в продаже есть "
                            "строки с неизвестной закупкой (ручные/старые ключи) — распродайте "
                            "или удалите их из лота")
                return False
            if max_cost is not None and max_cost > shop_price + 1e-9:
                logger.info(f"Shop: лот {lot_id} НЕ снижаю {cur} -> {target}: непроданные ключи "
                            f"куплены дороже текущей закупки ({max_cost} > {shop_price})")
                return False
            if lot_cache.is_cached(lot):
                raise _NeedFreshLot()
            lot.price = target
            acc.save_lot(lot)
            logger.info(f"$MAGENTAShop: лот {lot_id} снижен вслед за закупкой {cur} -> {target} "
                        f"(закупка {shop_price}, наценка {markup or '0'}%)")
            _notify_ok(v, f"Закупка подешевела: цена лота {_lot_ref(v, lot_id, lot)} снижена "
                          f"<b>{cur} → {target}</b> (закупка {shop_price}, наценка "
                          f"{markup or '0'}%) — дорогие ключи распроданы.")
            return True
        return False
    except _NeedFreshLot:
        pass
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return False
    finally:
        db.release_lot_lock(lot_id, "restock")
    return _enforce_autoprice(v, lot_id, shop_price, dump_row, _fresh=True)


# =========================== Часть A: авто-ресток ===========================
# Покупает ключи в DPGame и дописывает их в родную Авто-выдачу FunPay (secrets), когда лот пустеет.
# ТРАТИТ деньги и ПИШЕТ в FunPay. Принцип «оплаченные ключи не теряются»: купили -> буфер shop_keys
# (delivered=0) -> в secrets + save_lot -> пометить выданными; при сбое save_lot коды остаются в
# буфере и досылаются в следующем цикле (с дедупом против текущих secrets — без задвоения).
_ALERT_TS: dict[str, float] = {}
ALERT_THROTTLE = 6 * 3600          # не повторять один и тот же алерт чаще, чем раз в N секунд
MAX_BUYS_PER_CYCLE = 20            # страховка от рантайм-бага: не более N покупок за один проход
LOT_LOCK_TTL = 300                 # сек; ресток держит замок лота через несколько HTTP-вызовов
INTENT_FAIL_GRACE = 1800           # сек; pending-интент без покупки в истории старше этого = не прошла
INTENT_MATCH_SLACK = 8 * 3600      # сек; допуск на часовые пояса при сверке created_at покупки

# Позиции «под заказ» (stock_source=external_on_demand): DPGame выкупает код у поставщика ПОСЛЕ
# оплаты — purchase возвращает order_id и пустые products, заказ висит в processing: от десятков
# секунд до суток, либо failed с возвратом денег. Коды ждёт ОТДЕЛЬНЫЙ поток-ожидатель
# (order_wait_loop): опрашивает GET /orders/{id} с экспоненциальной паузой orderPollStart × 2^n,
# но не реже orderPollMax (10 -> 20 -> 40 -> 80 -> 160 -> 320 -> 360 с ...). Счётчик опросов и
# время следующего хранятся в интенте (БД) — после рестарта расписание продолжается, не сбрасывается.
ORDER_POLL_START_DEFAULT = 10      # сек; первая пауза перед опросом заказа
ORDER_POLL_MAX_DEFAULT = 360       # сек; потолок паузы между опросами
ORDER_STALE_ALERT_DEFAULT = 10800  # сек; заказ без кодов дольше этого -> алерт владельцу (троттлится)
ORDER_WAIT_IDLE = 60               # сек; как часто ожидатель заглядывает в БД, когда ждать нечего
ORDER_FAILED_STATUSES = {"failed", "cancelled", "canceled", "refunded", "expired", "rejected"}
ORDER_WAKE = Event()               # ресток будит ожидателя, когда появился новый заказ «под заказ»


def _throttle_ok(v, key: str) -> bool:
    """True — алерт key можно слать (с прошлого прошло >= ALERT_THROTTLE). Отметка времени хранится
    в meta БД и переживает рестарт: раньше она жила в памяти процесса, и каждый рестарт давал волну
    одинаковых алертов по всем позициям. Без БД (тесты/деградация) — память процесса."""
    now = time.time()
    db = getattr(v, "db", None)
    last = None
    if db is not None:
        try:
            last = db.get_meta(f"alert_ts:{key}")
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
            db = None
    if db is None:
        last = _ALERT_TS.get(key, 0)
    try:
        last = float(last or 0)
    except (TypeError, ValueError):
        last = 0.0
    if now - last < ALERT_THROTTLE:
        return False
    _ALERT_TS[key] = now
    if db is not None:
        try:
            db.set_meta(f"alert_ts:{key}", str(int(now)))
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return True


def _alert(v, key: str, text: str) -> None:
    """Троттлящийся КРИТИЧЕСКИЙ алерт владельцу (нехватка баланса, сбой покупки, сломанная форма).
    Тип critical уходит ВО ВСЕ чаты уведомлений, минуя тумблеры — только для того, что требует
    действий владельца. Не роняет цикл."""
    if not _throttle_ok(v, key):
        return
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
    """Информационное уведомление об успешном рестоке (без троттлинга). Тип products_alert —
    тот же, что у «❗ Все товары для лота … закончились»: уходит в ту же группу/чат, где
    сотрудники следят за остатками (решение пользователя: ресток виден там же, где out-of-stock)."""
    tg = getattr(v, "telegram", None)
    if not tg:
        return
    try:
        from tg_bot.utils import NotificationTypes
        tg.send_notification(f"🛒 <b>Авто-ресток</b>\n\n{text}",
                             notification_type=NotificationTypes.products_alert)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _secrets_lines(text) -> list[str]:
    return [s for s in (text or "").split("\n") if s.strip()]


def _lot_title(v, lot_id, lot_fields=None) -> str:
    """Человекочитаемое название лота для уведомлений: из формы лота (summary ru/en),
    иначе из названия в настройках демпинга, иначе пустая строка."""
    try:
        if lot_fields is not None:
            t = (lot_fields.fields.get("fields[summary][ru]")
                 or lot_fields.fields.get("fields[summary][en]") or "").strip()
            if t:
                return t
        row = v.db.get_dumping_lot(lot_id)
        if row is not None and (row["name"] or "").strip():
            return str(row["name"]).strip()
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
    return ""


def _lot_ref(v, lot_id, lot_fields=None) -> str:
    """«<code>id</code> (Название)» для уведомлений; без названия — просто id."""
    title = _lot_title(v, lot_id, lot_fields)
    if title:
        try:
            from tg_bot.utils import escape
            title = escape(title)
        except Exception:
            pass
        return f"<code>{lot_id}</code> ({title})"
    return f"<code>{lot_id}</code>"


def _fields_complete(lot_fields) -> bool:
    """Страховка перед save_lot: если страница формы отдалась урезанной (например, под 429),
    в полях может не быть offer_id/csrf_token — тогда FunPay примет POST как СОЗДАНИЕ НОВОГО
    лота («успех» + url), а целевой лот не изменится. С неполной формой не сохраняем."""
    f = getattr(lot_fields, "fields", {}) or {}
    return bool(f.get("offer_id")) and bool(f.get("csrf_token"))


def restock_lots(v) -> int:
    """Проход авто-рестока по лотам с restock_enabled=1 и привязанной позицией. Возвращает число
    реально пополненных лотов. ТРАТИТ деньги и пишет в FunPay."""
    db = getattr(v, "db", None)
    shop = getattr(v, "shop", None)
    acc = getattr(v, "account", None)
    if not (db and shop and acc):
        return 0
    # Сверка незавершённых интентов ДО новых трат: добор оплаченного, разблокировка «не прошедших».
    _reset_position_cache(v)
    _reconcile_intents(v)
    done = buys = 0
    v._shop_no_stock = []   # позиции без стока за этот проход -> один дайджест вместо алерта на лот
    for row in db.list_shop_restock_enabled():
        if buys >= MAX_BUYS_PER_CYCLE:
            _alert(v, "mass_buy",
                   f"Ресток остановлен: за один проход достигнут лимит покупок ({MAX_BUYS_PER_CYCLE}). "
                   "Похоже на аномалию — проверьте настройки/логи.")
            break
        try:
            appended, bought = _restock_one(v, row)
            done += 1 if appended else 0
            buys += int(bought)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    try:
        _flush_no_stock_digest(v)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
    return done


NO_STOCK_DIGEST_MAX_LINES = 30     # строк в дайджесте «нет стока»; остальное — «и ещё N»


def _note_no_stock(v, position_id, lot_id) -> None:
    """Запоминает позицию без стока для дайджеста в конце прохода (в лог — DEBUG, без шума)."""
    lst = getattr(v, "_shop_no_stock", None)
    if lst is None:
        lst = v._shop_no_stock = []
    lst.append((int(position_id), lot_id))
    logger.debug(f"Ресток: позиция {position_id} (лот {lot_id}) без стока в DPGame — пропуск")


def _flush_no_stock_digest(v) -> None:
    """Один дайджест за проход по всем позициям без стока — типом products_alert (группа остатков),
    а не critical во все чаты. Троттлится по НАБОРУ позиций: тот же набор — не чаще ALERT_THROTTLE,
    изменился (кончилась ещё одна / появился сток) — новый дайджест сразу."""
    items = getattr(v, "_shop_no_stock", None) or []
    v._shop_no_stock = []
    if not items:
        return
    positions = sorted({p for p, _ in items})
    logger.warning(f"Ресток: нет стока DPGame по позициям {', '.join(map(str, positions))} — "
                   f"лоты ({len(items)}) ждут пополнения магазина")
    if not _throttle_ok(v, "no_stock:" + ",".join(map(str, positions))):
        return
    lines = [f"• позиция {p} → лот {_lot_ref(v, lot)}" for p, lot in items[:NO_STOCK_DIGEST_MAX_LINES]]
    if len(items) > NO_STOCK_DIGEST_MAX_LINES:
        lines.append(f"… и ещё {len(items) - NO_STOCK_DIGEST_MAX_LINES}")
    _notify_ok(v, f"Нет стока DPGame по {len(positions)} позиц. — ресток этих лотов ждёт пополнения "
                  "магазина (возобновится сам):\n" + "\n".join(lines))


def _shop_cfg_int(v, key: str, default: int, minimum: int = 0) -> int:
    """Целочисленный ключ [Shop] из живого конфига (правится без рестарта); дефолт при отсутствии."""
    try:
        return max(minimum, int(v.MAIN_CFG["Shop"].get(key, default)))
    except Exception:
        return default


def _order_codes(order) -> list[str]:
    """Коды из заказа магазина: появляются в items[].products, когда поставщик их выдал."""
    codes: list[str] = []
    for item in (order or {}).get("items") or []:
        codes.extend(str(c) for c in (item.get("products") or []) if c)
    return codes


def _order_unit_cost(order, n_codes: int):
    """Закупка за ключ по заказу: items[].unit_price, иначе total_price / кол-во, иначе None."""
    try:
        prices = [float(i.get("unit_price")) for i in (order.get("items") or [])
                  if i.get("unit_price") not in (None, "", 0)]
        if prices:
            return max(prices)
        qty = sum(int(i.get("quantity") or 0) for i in (order.get("items") or [])) or n_codes
        return float(order.get("total_price")) / qty if qty else None
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _resolve_awaiting(v, intent) -> str:
    """Один опрос заказа «под заказ» по интенту awaiting. Денег НЕ тратит.
    -> 'done'    коды пришли: положены в буфер, интент закрыт (дописать в FunPay — дело вызывающего);
       'failed'  поставщик не выдал (статус failed/cancelled): деньги вернулись, интент failed,
                 лот разблокирован — следующий проход купит заново;
       'waiting' заказ ещё в обработке;
       'error'   опрос не удался (сеть/магазин) — считать как waiting."""
    db, shop = v.db, v.shop
    lot_id, order_id, purchase_id = intent["lot_id"], intent["order_id"], intent["purchase_id"]
    try:
        order = shop.get_order(order_id) or {}
    except ShopAPIError as e:
        logger.warning(f"Ресток: заказ {order_id} (лот {lot_id}) не опросился: {e}")
        return "error"
    status = str(order.get("status") or "").lower()
    codes = _order_codes(order)
    if not codes and status == "completed" and purchase_id is not None:
        # Заказ закрыт, но коды в items не отдались — страховка через карточку покупки.
        try:
            codes = [str(c) for c in (shop.get_purchase(purchase_id) or {}).get("products") or [] if c]
        except ShopAPIError:
            codes = []
    if codes:
        already = purchase_id is not None and db.count_purchase_keys(purchase_id) > 0
        if not already:
            _buffer_codes(v, lot_id, intent["position_id"], purchase_id, codes,
                          _order_unit_cost(order, len(codes)))
        db.set_purchase_intent(intent["id"], "done")
        logger.info(f"$GREENРесток: заказ {order_id} (лот {lot_id}) выдал {len(codes)} код(ов) — "
                    f"в буфере, дописываю в FunPay.")
        return "done"
    if status in ORDER_FAILED_STATUSES:
        db.set_purchase_intent(intent["id"], "failed")
        _alert(v, f"orderfail_{lot_id}",
               f"Поставщик DPGame не выдал код по заказу <code>{order_id}</code> для лота "
               f"<code>{lot_id}</code> (статус {status}) — деньги возвращены на баланс магазина. "
               "Покупку повторю в следующем цикле.")
        return "failed"
    logger.debug(f"Ресток: заказ {order_id} (лот {lot_id}) ещё в обработке (статус {status or '?'})")
    return "waiting"


def _poll_delay(v, polls: int) -> int:
    """Пауза перед следующим опросом заказа после polls уже сделанных: start × 2^polls, не выше max."""
    start = _shop_cfg_int(v, "orderPollStart", ORDER_POLL_START_DEFAULT, minimum=1)
    cap = _shop_cfg_int(v, "orderPollMax", ORDER_POLL_MAX_DEFAULT, minimum=start)
    return int(min(cap, start * (2 ** max(0, min(polls, 30)))))


def poll_awaiting_orders(v, now: float | None = None) -> float | None:
    """Один проход ожидателя: опрашивает заказы «под заказ», у которых подошло время (next_poll_ts <=
    now), остальные не трогает. Пришедшие коды сразу дописывает в лот FunPay; при failed интент
    закрывается (деньги вернулись, следующий проход рестока купит заново); при ожидании — следующий
    опрос назначается с удвоенной паузой. -> epoch ближайшего следующего опроса или None, если ждать
    нечего. Денег НЕ тратит."""
    db = v.db
    now = time.time() if now is None else now
    stale_after = _shop_cfg_int(v, "orderStaleAlert", ORDER_STALE_ALERT_DEFAULT, minimum=0)
    next_wake: float | None = None
    for it in db.get_awaiting_intents():
        try:
            if not it["order_id"]:
                continue   # без order_id нечего опрашивать — доберёт сверка по purchase_id
            due = it["next_poll_ts"]
            if due is not None and due > now:
                next_wake = due if next_wake is None else min(next_wake, due)
                continue
            res = _resolve_awaiting(v, it)
            if res == "done":
                _deliver_lot(v, it["lot_id"])
                continue
            if res == "failed":
                continue
            polls = int(it["polls"] or 0) + 1
            delay = _poll_delay(v, polls)
            db.schedule_intent_poll(it["id"], polls, int(now + delay))
            logger.debug(f"Ресток: заказ {it['order_id']} (лот {it['lot_id']}) опрос #{polls} — "
                         f"ещё в обработке, следующий через {delay} с")
            next_wake = now + delay if next_wake is None else min(next_wake, now + delay)
            age = _intent_age(it, now)
            if stale_after and age > stale_after:
                _alert(v, f"orderstale_{it['lot_id']}",
                       f"Заказ DPGame <code>{it['order_id']}</code> для лота <code>{it['lot_id']}</code> "
                       f"уже {int(age // 60)} мин без кодов. Ресток лота заблокирован до выдачи/отмены "
                       "заказа (при отказе деньги вернутся сами) — проверьте его в кабинете DPGame.")
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return next_wake


def order_wait_loop(v) -> None:
    """Демон-ожидатель заказов «под заказ». Просыпается по ORDER_WAKE (ресток создал новый заказ),
    к ближайшему next_poll_ts или раз в ORDER_WAIT_IDLE. Останавливается при смене run_id."""
    instance_id = getattr(v, "run_id", 0)
    logger.info(f"$CYANОжидатель заказов DPGame запущен (пауза {_poll_delay(v, 0)} с × 2^n, "
                f"потолок {_shop_cfg_int(v, 'orderPollMax', ORDER_POLL_MAX_DEFAULT)} с).")
    while True:
        if getattr(v, "run_id", 0) != instance_id:
            return
        try:
            next_wake = poll_awaiting_orders(v)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
            next_wake = None
        timeout = ORDER_WAIT_IDLE if next_wake is None else max(1.0, next_wake - time.time())
        ORDER_WAKE.wait(timeout=min(timeout, ORDER_WAIT_IDLE))
        ORDER_WAKE.clear()


def _deliver_lot(v, lot_id) -> bool:
    """Досыл буфера в FunPay из потока-ожидателя (пришли коды заказа «под заказ»): берёт замок
    лота, перечитывает свежий слепок, держит пол цены и дописывает ключи. True — если дописал.
    Не дописалось — ключи остаются в буфере, ближайший проход рестока дошлёт. Владелец замка —
    свой ("restock_wait"): один owner должен жить в одном потоке (см. Database.acquire_lot_lock)."""
    db = v.db
    if db.count_undelivered_keys(lot_id) == 0:
        return False   # комбо-лот: пришла только часть состава — строка ещё не собрана, писать нечего
    if not db.acquire_lot_lock(lot_id, "restock_wait", ttl=LOT_LOCK_TTL):
        logger.debug(f"Ресток: лот {lot_id} занят (демпер/ресток) — досыл кодов заказа в следующем цикле")
        return False
    try:
        fresh = v.account.get_lot_fields(int(lot_id))
        if fresh is None:
            _alert(v, f"refetch_{lot_id}",
                   f"Лот <code>{lot_id}</code> не перечитался после покупки — ключи в буфере, "
                   "дошлю в следующем цикле.")
            return False
        if fresh.fields.get("auto_delivery", "") != "on":
            return False   # алерт про выключенную авто-выдачу даст следующий проход
        return _flush_fresh(v, lot_id, fresh)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return False
    finally:
        db.release_lot_lock(lot_id, "restock_wait")


def _intent_age(intent, now: float | None = None) -> float:
    """Возраст интента в секундах (created_at — локальное ISO-время из db._now())."""
    try:
        from datetime import datetime
        now = time.time() if now is None else now
        return now - datetime.fromisoformat(intent["created_at"]).timestamp()
    except Exception:
        return 0.0


def _purchase_epoch(p) -> float | None:
    """created_at покупки магазина -> epoch (best-effort: ISO с 'Z'/смещением или наивное)."""
    try:
        from datetime import datetime
        raw = str(p.get("created_at") or "").replace("Z", "+00:00")
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return None


def _reconcile_intents(v) -> None:
    """Разбирает незавершённые интенты покупок (сбой сети/БД в прошлый раз). Денег НЕ тратит:
      * pending без purchase_id — ищет «нашу» покупку в истории магазина (та же позиция и кол-во,
        ID которой мы ещё не знаем, создана не раньше интента с допуском на часовые пояса);
        нашлась -> добирает коды; не нашлась и интент старше INTENT_FAIL_GRACE -> failed
        (покупка не прошла, ресток лота разблокируется);
      * orphan / pending с известным purchase_id — добирает коды через get_purchase;
      * awaiting (заказ «под заказ») — НЕ трогает: их опрашивает поток-ожидатель
        (poll_awaiting_orders) по экспоненциальному расписанию.
    Пока у лота есть открытый интент, _restock_one его НЕ покупает (максимум один незавершённый
    интент на лот) — поэтому сверка «новая неизвестная покупка той же позиции/кол-ва» однозначна."""
    db, shop = v.db, v.shop
    try:
        intents = db.get_open_purchase_intents()
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return
    if not intents:
        return
    recent = None   # история покупок магазина — грузим лениво, один раз на проход
    for it in intents:
        try:
            if it["status"] == "awaiting" and it["order_id"]:
                continue   # владелец — поток-ожидатель (poll_awaiting_orders), не дублируем опрос
            purchase_id = it["purchase_id"]
            if purchase_id is None:
                # Коды этого интента могли уже доехать до буфера (краш между add_shop_keys и
                # закрытием интента): такие ключи датированы не раньше интента — интент завершён.
                if db.count_keys_since(it["lot_id"], it["position_id"], it["created_at"]) > 0:
                    db.set_purchase_intent(it["id"], "done")
                    continue
                if recent is None:
                    recent = shop.list_purchases(limit=50)
                known = db.known_purchase_ids()
                intent_epoch = time.time() - _intent_age(it)
                candidates = []
                for p in recent:
                    pid = p.get("id")
                    pos = (p.get("position") or {})
                    if pid is None or pid in known:
                        continue
                    if int(pos.get("id") or 0) != int(it["position_id"]):
                        continue
                    if int(p.get("quantity") or 0) != int(it["quantity"]):
                        continue
                    pe = _purchase_epoch(p)
                    # Отсекаем СТАРЫЕ неизвестные покупки (ручные на сайте и т.п.); допуск щедрый,
                    # т.к. часовой пояс сервера магазина не гарантирован.
                    if pe is not None and pe < intent_epoch - INTENT_MATCH_SLACK:
                        continue
                    candidates.append(p)
                if not candidates:
                    if _intent_age(it) > INTENT_FAIL_GRACE:
                        db.set_purchase_intent(it["id"], "failed")
                        _notify_ok(v, f"Сверка: покупка для лота <code>{it['lot_id']}</code> в истории "
                                      "магазина не найдена (деньги не списаны) — ресток разблокирован.")
                    continue
                purchase_id = max(candidates, key=lambda p: int(p.get("id") or 0)).get("id")
                logger.info(f"Сверка: нашёл потерянную покупку {purchase_id} "
                            f"(лот {it['lot_id']}, позиция {it['position_id']}).")
            # purchase_id известен: добираем коды, если их ещё нет в буфере.
            if db.count_purchase_keys(purchase_id) == 0:
                purch = shop.get_purchase(purchase_id) or {}
                codes = purch.get("products") or []
                if not codes:
                    continue   # история ещё не отдала коды — попробуем в следующем проходе
                try:
                    unit = float(purch.get("total_price")) / (int(purch.get("quantity") or 0) or len(codes))
                except (TypeError, ValueError, ZeroDivisionError):
                    unit = None
                _buffer_codes(v, it["lot_id"], it["position_id"], purchase_id, codes, unit)
                _notify_ok(v, f"Сверка: восстановил <b>{len(codes)}</b> ключ(ей) покупки {purchase_id} "
                              f"для лота <code>{it['lot_id']}</code> — допишу в лот в этом же цикле.")
            db.set_purchase_intent(it["id"], "done", purchase_id=purchase_id)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)


def _restock_one(v, row) -> tuple[bool, int]:
    """Ресток одного лота. -> (пополнили_ли_FunPay, число покупок в магазине)."""
    db = v.db
    lot_id = row["lot_id"]
    min_stock = row["min_stock"] or 0
    buy_restock = row["buy_restock"] or 0
    if row["operator"]:
        # Операторская позиция ключей не выдаёт — её покупают после оплаты (Utils/operator_orders).
        logger.debug(f"Ресток: лот {lot_id} привязан к операторской позиции — пропуск")
        return False, False

    # Тумблер включён, но параметры не заданы (порог 0 => len(секретов) >= 0 всегда истинно, лот
    # молча никогда не пополнялся бы). Панель такие больше не включает; это страховка для старых строк.
    if min_stock < 1 or buy_restock < 1:
        _alert(v, f"cfg_{lot_id}",
               f"Ресток включён для лота <code>{lot_id}</code>, но не заданы порог/докупка "
               f"(порог={min_stock}, докупка={buy_restock}). Задайте оба ≥ 1 в панели «Магазин / Ресток».")
        return False, False

    # Открытый интент = прошлая покупка в неопределённом состоянии. НЕ покупаем, пока сверка не
    # разберётся (иначе рискуем купить дважды). Досыл буфера тоже подождёт: не смешиваем состояния.
    if db.count_open_purchase_intents(lot_id) > 0:
        logger.warning(f"Ресток: у лота {lot_id} незавершённая покупка (или заказ под заказ ещё "
                       "в обработке) — жду сверку, не покупаю.")
        return False, False

    # Сток магазина ДО обращения к FunPay: без стока в DPGame ресток невозможен, так что страницу
    # лота не грузим и покупку не пробуем (раньше каждый проход был: страница FunPay + баланс +
    # позиция + заведомо провальный POST /purchase на каждый пустой лот — кормило 429 от FunPay).
    # Исключение — невыданные ключи в буфере: их надо дослать независимо от стока.
    try:
        recipe = _recipe(row)
    except ValueError as e:
        _alert(v, f"recipe_{lot_id}",
               f"У лота <code>{lot_id}</code> не разобран состав ({e}) — ресток пропущен. "
               "Задайте состав заново в панели «Магазин / Ресток».")
        return False, False
    # Комбо-лот: из уже купленных отложенных ключей могла набраться полная строка (недостающий
    # ключ докуплен отдельно / состав поменяли) — собираем без покупки.
    if db.held_by_position(lot_id):
        db.assemble_shop_lines(lot_id, recipe)
    held = db.held_by_position(lot_id)
    has_buffer = db.count_undelivered_keys(lot_id) > 0
    stocks: dict | None = {}
    try:
        for pid, _ in recipe:
            stocks[pid] = _shop_stock(_position(v, pid))
    except Exception as e:
        logger.warning(f"Ресток: позиции лота {lot_id} не прочитаны: {e}")
        if not has_buffer:
            return False, False
        stocks = None   # буфер дослать надо; покупка ниже сама упрётся в недоступную позицию
    can, short = _lines_available(recipe, stocks, held)
    if can is not None and can < 1:   # хотя бы одной позиции не хватает на одну продажу
        _note_no_stock(v, short, lot_id)
        if not has_buffer:
            return False, False

    # Межпроцессный замок: демпер не должен сохранить свой (старый) слепок лота, пока мы дописываем
    # ключи в secrets — save_lot постит все поля, и его репрайс затёр бы нашу запись.
    if not db.acquire_lot_lock(lot_id, "restock", ttl=LOT_LOCK_TTL):
        logger.debug(f"Ресток: лот {lot_id} занят демпером — пропуск до следующего цикла")
        return False, False
    try:
        return _restock_one_locked(v, row, min_stock, buy_restock, recipe, stocks)
    finally:
        db.release_lot_lock(lot_id, "restock")


def _restock_one_locked(v, row, min_stock: int, buy_restock: int, recipe,
                        stocks: dict | None = None) -> tuple[bool, int]:
    """Тело рестока одного лота (замок лота уже взят вызывающим). min_stock и buy_restock — в
    ПРОДАЖАХ (строках secrets). recipe — состав одной продажи [(позиция, кол-во)]; stocks —
    сток магазина по позициям ({id: штук | None}, None целиком — неизвестен): покупаем не больше,
    чем хватит на полные строки. -> (пополнили_ли_FunPay, число покупок в магазине)."""
    db, shop, acc = v.db, v.shop, v.account
    lot_id = row["lot_id"]

    # Есть невыданные ключи в буфере -> их будем дописывать в лот, нужен свежий слепок. Иначе для
    # решения «хватает ли ключей» достаточно общего снимка (его мог только что прочитать демпер).
    if db.count_undelivered_keys(lot_id) > 0:
        lot_fields = lot_cache.fresh(v, lot_id)
    else:
        lot_fields = lot_cache.get(v, lot_id)
    if lot_fields is None:
        logger.debug(f"Ресток: лот {lot_id} не найден на FunPay — пропуск")
        return False, 0
    if lot_fields.fields.get("auto_delivery", "") != "on":
        _alert(v, f"noad_{lot_id}",
               f"Лот <code>{lot_id}</code> помечен для рестока, но у него ВЫКЛЮЧЕНА Авто-выдача FunPay — "
               "докупка невозможна (некуда класть ключи). Включите Авто-выдачу на лоте.")
        return False, 0

    # 1) Досыл из буфера (коды прошлого сбоя) ДО решения о покупке. Если досыл не удался (save_lot
    #    упал) — не покупаем ещё (не компаундим), подождём следующего цикла.
    _flush_buffer(v, lot_id, lot_fields)
    if db.count_undelivered_keys(lot_id) > 0:
        return False, 0
    held = db.held_by_position(lot_id)
    can, _short = _lines_available(recipe, stocks, held)
    if can is not None and can < 1:
        return False, 0   # буфер дослан, а докупать нечего — стока магазина нет и на одну продажу

    current = _secrets_lines(lot_fields.fields.get("secrets", ""))
    if len(current) >= min_stock:
        return False, 0
    if lot_cache.is_cached(lot_fields):
        # По снимку ключей мало — прежде чем ТРАТИТЬ деньги, перепроверяем по свежему чтению
        # (ключи могли добавить вручную на сайте, авто-выдачу — выключить).
        lot_fields = lot_cache.fresh(v, lot_id)
        if lot_fields is None or lot_fields.fields.get("auto_delivery", "") != "on":
            return False, 0
        current = _secrets_lines(lot_fields.fields.get("secrets", ""))
        if len(current) >= min_stock:
            return False, 0

    # Стока меньше докупки — берём сколько есть (раньше POST падал бы с insufficient_products и лот
    # не пополнялся вовсе, пока магазин не наберёт полную партию).
    if can is not None and can < buy_restock:
        logger.info(f"Ресток: лот {lot_id} — стока DPGame хватает на {can} из {buy_restock} продаж(и), "
                    f"покупаю на {can}")
        buy_restock = can
    # Что заказать: на каждую позицию состава — ключи на buy_restock продаж минус уже купленные и
    # отложенные (остаток прошлой неполной закупки). Некомплект в лот не пишется никогда.
    need = [(pid, buy_restock * qty - held.get(pid, 0)) for pid, qty in recipe]
    need = [(pid, n) for pid, n in need if n > 0]
    if not need:
        return False, 0

    # 2) Проверка баланса и цен СРАЗУ НА ВЕСЬ СОСТАВ (позиции — из кэша прохода): не начинаем
    #    закупку комбо, на которую заведомо не хватит денег — иначе часть ключей зависнет без пары.
    try:
        balance = float(shop.get_me().get("balance") or 0)
        prices = {pid: float(_position(v, pid).get("price") or 0) for pid, _ in need}
    except Exception as e:
        logger.warning(f"Ресток: не удалось получить баланс/цену DPGame (лот {lot_id}): {e}")
        return False, 0
    cost = sum(prices[pid] * n for pid, n in need)
    if balance < cost:
        _alert(v, "dpgame_no_balance",
               f"Закончился баланс DPGame — не могу пополнить лот <code>{lot_id}</code> "
               f"(нужно ~{cost:.3f}, на балансе {balance:.3f}). Пополните баланс — ресток возобновится сам.")
        return False, 0

    # 3) Покупки: по одной на позицию состава. Первая же неудача останавливает закупку лота —
    #    уже купленные ключи остаются отложенными и в следующем проходе докупается только недостающее.
    bought = 0
    for pid, n in need:
        did_buy, go_on = _buy_position(v, lot_id, pid, n, prices[pid])
        bought += 1 if did_buy else 0
        if not go_on:
            break
    if not bought or db.count_undelivered_keys(lot_id) == 0:
        # Ничего не куплено, либо строки ещё не собрались (ждём заказ «под заказ» / сверку /
        # недостающую позицию) — дописывать в FunPay пока нечего.
        return False, bought

    # 5) Дописать в FunPay: СВЕЖИЙ слепок лота. Старый пережил несколько HTTP-вызовов — за это время
    #    Авто-выдача могла продать ключ (строка secrets исчезает на FunPay), и сохранение старого
    #    слепка воскресило бы проданный ключ (двойная продажа). Дозаписываем строго в конец.
    fresh = acc.get_lot_fields(int(lot_id))
    if fresh is None:
        _alert(v, f"refetch_{lot_id}",
               f"Лот <code>{lot_id}</code> не перечитался после покупки — ключи в буфере, "
               "дошлю в следующем цикле.")
        return False, bought

    return _flush_fresh(v, lot_id, fresh), bought


def _buy_position(v, lot_id, position_id, quantity: int, price: float) -> tuple[bool, bool]:
    """Одна покупка в магазине: quantity ключей позиции position_id для лота lot_id; коды — в буфер.
    -> (прошла_ли_покупка, можно_ли_покупать_остальные_позиции_состава). «Дальше нельзя» — при
    любом сбое или неясном исходе: остальное не покупаем, пока сверка не разберётся."""
    db, shop = v.db, v.shop
    # Интент пишется ДО POST: если ответ потеряется, сверка найдёт покупку в истории магазина и
    # доберёт коды — повторной покупки (двойного списания) не будет.
    intent_id = db.add_purchase_intent(lot_id, position_id, quantity)
    try:
        purchase = shop.purchase(position_id, quantity)
    except ShopAPIError as e:
        # Неоднозначный исход: сетевой сбой ИЛИ 5xx (шлюз/сервер мог провести покупку и потерять
        # ответ — классика двойного списания). Интент остаётся pending — лот заблокирован от новых
        # покупок, сверка найдёт покупку в истории или спишет интент по grace.
        if e.code == "network_error" or (e.status is not None and e.status >= 500):
            _alert(v, f"netfail_{lot_id}",
                   f"Покупка DPGame для лота <code>{lot_id}</code>: сбой ({e.code or e.status}), "
                   "результат неизвестен. Повторно НЕ покупаю — сверю с историей покупок в следующем цикле.")
        else:
            # Сервер разобрал запрос и отказал (4xx / прикладной код) — покупки точно не было.
            db.set_purchase_intent(intent_id, "failed")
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

    purchase_id = purchase.get("id")
    codes = purchase.get("products") or []
    order_id = purchase.get("order_id")
    if not codes and order_id:
        # Позиция «под заказ»: деньги списаны, код магазин выкупает у поставщика (от секунд до суток).
        # Интент -> awaiting (лот заблокирован от повторных покупок); коды ждёт поток-ожидатель
        # (poll_awaiting_orders) с экспоненциальной паузой — первый опрос через orderPollStart с.
        # Остальные позиции состава покупаем дальше: их ключи подождут этот заказ отложенными.
        db.set_purchase_intent(intent_id, "awaiting", purchase_id=purchase_id, order_id=order_id)
        db.schedule_intent_poll(intent_id, 0, int(time.time() + _poll_delay(v, 0)))
        ORDER_WAKE.set()
        logger.info(f"Ресток: лот {lot_id} — позиция {position_id} под заказ, заказ {order_id} в "
                    f"обработке, жду коды (первый опрос через {_poll_delay(v, 0)} с).")
        return True, True
    if not codes:
        # Куплено, но кодов в ответе нет (аномалия API). С purchase_id сверка доберёт их через
        # get_purchase; без него интент остаётся pending — доберём по истории.
        if purchase_id is not None:
            db.set_purchase_intent(intent_id, "orphan", purchase_id=purchase_id)
        logger.warning(f"Ресток: покупка для лота {lot_id} вернула 0 кодов — доберу сверкой")
        return True, False

    # 4) БУФЕР ПЕРВЫМ — деньги потрачены, коды не теряем. unit_cost — для авто-цены (снижение
    #    продажи возможно только после распродажи ключей, купленных дороже): фактическая закупка из
    #    ответа магазина (total_price / кол-во), а не цена из кэша.
    try:
        unit = float(purchase.get("total_price")) / (int(purchase.get("quantity") or 0) or len(codes))
        if not unit > 0:
            unit = price
    except (TypeError, ValueError, ZeroDivisionError):
        unit = price
    try:
        _buffer_codes(v, lot_id, position_id, purchase_id, codes, unit)
        db.set_purchase_intent(intent_id, "done", purchase_id=purchase_id)
    except Exception:
        # Деньги потрачены, а буфер не записался: интент с purchase_id -> orphan, сверка доберёт
        # коды через get_purchase. Громкий алерт вместо тихой потери.
        logger.debug("TRACEBACK", exc_info=True)
        if purchase_id is not None:
            db.set_purchase_intent(intent_id, "orphan", purchase_id=purchase_id)
        _alert(v, f"buffail_{lot_id}",
               f"Купил ключи для лота <code>{lot_id}</code> (покупка {purchase_id}), но не смог записать "
               "их в буфер БД! Коды доберу из истории покупок в следующем цикле.")
        return True, False
    return True, True


def _set_floor_cost(v, lot_id, floor_cost: float, all_known: bool, dump_row) -> bool:
    """Пишет себестоимость лота (product_price) по факту закупки. Снижение — только если закупка
    ВСЕХ ключей в лоте известна (ручные/старые без unit_cost могут быть дорогими); повышение —
    всегда. Без изменения ничего не пишет и не логирует. True — если записал."""
    cur_raw = dump_row["product_price"]
    try:
        cur = float(cur_raw) if cur_raw not in (None, "") else None
    except (TypeError, ValueError):
        cur = None
    if cur is not None:
        if abs(cur - floor_cost) <= PRICE_EPSILON:
            return False
        if floor_cost < cur and not all_known:
            logger.info(f"Shop: лот {lot_id} себестоимость НЕ снижаю {cur} -> {floor_cost}: в лоте есть "
                        "ключи с неизвестной закупкой (ручные/старые) — распродайте или удалите их")
            return False
    if v.db.set_dumping_field(lot_id, "product_price", str(round(floor_cost, 6))):
        logger.info(f"$MAGENTAShop: лот {lot_id} product_price {cur_raw} -> {round(floor_cost, 6)} "
                    "(по закупке ключей в лоте)")
        return True
    return False


def _flush_fresh(v, lot_id, fresh) -> bool:
    """Дописывает буфер в СВЕЖИЙ слепок лота и пересчитывает СЕБЕСТОИМОСТЬ лота по факту: самая
    дорогая закупка среди ключей, которые лежат в лоте (secrets) и дописываются сейчас (буфер).
    Пишется в product_price — от него демпер считает минималку; лоты вне демпера получают цену
    cost-plus тем же save_lot, которым дописываются ключи (вверх — всегда, вниз — только когда
    закупка всех ключей известна, т.е. дорогие распроданы). Это ЕДИНСТВЕННЫЙ момент пересчёта
    (решение пользователя): между докупками ключи только продаются, и запоздалое снижение
    минималки убытка не даёт. Если flush не сохранит (дедуп/сбой), цену лота выставит следующая
    докупка. True — если реально дописал."""
    db = v.db
    floor_note = None
    try:
        max_cost, all_known = db.get_stock_costs(lot_id, _secrets_lines(fresh.fields.get("secrets", "")))
        costs = [max_cost] if max_cost is not None else []
        for k in db.get_undelivered_keys(lot_id):
            if k["unit_cost"] is None:
                all_known = False
            else:
                costs.append(float(k["unit_cost"]))
        dump_row = db.get_dumping_lot(lot_id)
        if costs and dump_row is not None:
            floor_cost = max(costs)
            _set_floor_cost(v, lot_id, floor_cost, all_known, dump_row)
            if not dump_row["enabled"]:
                cur = getattr(fresh, "price", None)
                target = _min_lot_price(floor_cost, dump_row["markup"])
                if cur is not None and cur + 1e-9 < target:
                    fresh.price = target
                    floor_note = ("Закупка подорожала", "поднята", cur, target, "защита от продажи в минус")
                elif cur is not None and all_known and cur > target + 1e-9:
                    fresh.price = target
                    floor_note = ("Закупка подешевела", "снижена", cur, target, "дорогие ключи распроданы")
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)

    appended = _flush_buffer(v, lot_id, fresh)
    if appended and floor_note:
        head, verb, cur, target, why = floor_note
        _notify_ok(v, f"{head}: цена лота <code>{lot_id}</code> {verb} <b>{cur} → {target}</b> "
                      f"при дозакупе — {why}.")
    return appended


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

    if not _fields_complete(lot_fields):
        _alert(v, f"badform_{lot_id}",
               f"Форма лота <code>{lot_id}</code> отдалась неполной (нет offer_id/csrf) — запись "
               "отложена, чтобы не создать лот-дубликат. Повторю в следующем цикле.")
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

    # САМОПРОВЕРКА: FunPay может принять offerSave («успех», url) и МОЛЧА не применить форму
    # (наблюдалось живьём). Перечитываем лот и сверяем, что ключи реально записались; только
    # после этого помечаем выданными. Не записались/не проверилось -> ключи остаются в буфере,
    # следующий цикл дедупнет против secrets и допишет без задвоения.
    try:
        chk = acc.get_lot_fields(int(lot_id))
    except Exception:
        chk = None
    if chk is None:
        logger.warning(f"Ресток: лот {lot_id} не перечитался после записи — ключи в буфере до проверки")
        return False
    written = set(_secrets_lines(chk.fields.get("secrets", "")))
    missing = [c for c in to_append if c not in written]
    if missing:
        _alert(v, f"verifyfail_{lot_id}",
               f"⚠️ FunPay ответил «успех», но ключи НЕ записались в лот <code>{lot_id}</code> "
               f"(не хватает {len(missing)} из {len(to_append)}). Ключи в буфере, повторю в "
               "следующем цикле. Если повторится — проверьте лот вручную.")
        return False
    if not chk.active:
        _alert(v, f"activefail_{lot_id}",
               f"⚠️ Ключи записались в лот <code>{lot_id}</code>, но лот остался ВЫКЛЮЧЕННЫМ "
               "после save_lot — включите вручную и проверьте настройки лота.")

    db.mark_shop_keys_delivered(to_mark)
    logger.info(f"$GREENРесток: лот {lot_id} пополнен на {len(to_append)} ключ(ей) (проверено).")

    # Стоимость дозакупа для уведомления — из закупочных цен дописанных ключей.
    cost_note = ""
    try:
        appended_set = set(to_append)
        costs = [k["unit_cost"] for k in pending
                 if k["code"] in appended_set and k["unit_cost"] is not None]
        if costs:
            total = sum(costs)
            if len(set(costs)) == 1:
                cost_note = f" (цена покупки: {len(costs)} × {costs[0]:g} = <b>{total:g}</b>)"
            else:
                cost_note = f" (цена покупки: <b>{total:g}</b>)"
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)

    recipe = _lot_recipe(v, lot_id)
    what = "ключ(ей)"
    if recipe and _is_combo(recipe) and any(BUNDLE_SEP in c for c in to_append):
        what = f"комплект(ов) [{format_recipe(recipe, pretty=True)}]"
    _notify_ok(v, f"Лот {_lot_ref(v, lot_id, lot_fields)} пополнен на <b>{len(to_append)}</b> "
                  f"{what} из DPGame{cost_note}.")
    return True
