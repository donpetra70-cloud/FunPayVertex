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
import math
import time
from threading import Thread

from Utils.shop_client import ShopAPIError

logger = logging.getLogger("FPV.shop")

POLL_INTERVAL_DEFAULT = 480   # 8 мин — как цикл codes_activator; щадящий темп для общего с FunPay IP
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
    """Читает цену позиции магазина, пишет её в product_price лота (если изменилась) и держит
    ПОЛ ЦЕНЫ на самом лоте FunPay для лотов вне демпера. True — если что-то реально изменил."""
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


def _enforce_autoprice(v, lot_id, shop_price: float, dump_row) -> bool:
    """Авто-цена cost-plus для лота ВНЕ демпера. ВВЕРХ — сразу (защита от продажи в минус),
    причём минималка считается от максимума из текущей закупки и САМОГО ДОРОГОГО непроданного
    ключа. ВНИЗ (закупка подешевела) — только когда среди ключей в продаже не осталось купленных
    дороже текущей закупки и закупка ВСЕХ строк известна: старый дорогой сток не должен уйти в
    минус (FunPay выдаёт строки сверху, дозапись — в конец, так что старые продаются первыми).
    Ключи с неизвестной закупкой (ручные/до обновления) блокируют снижение, повышению не мешают.
    Стоит одного get_lot_fields на привязанный лот за проход (~8 мин). True — если цена изменена."""
    db, acc = v.db, v.account
    if not db.acquire_lot_lock(lot_id, "restock", ttl=60):   # тот же поток, что и ресток
        return False
    try:
        lot = acc.get_lot_fields(int(lot_id))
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
            lot.price = target
            acc.save_lot(lot)
            logger.info(f"$MAGENTAShop: лот {lot_id} снижен вслед за закупкой {cur} -> {target} "
                        f"(закупка {shop_price}, наценка {markup or '0'}%)")
            _notify_ok(v, f"Закупка подешевела: цена лота {_lot_ref(v, lot_id, lot)} снижена "
                          f"<b>{cur} → {target}</b> (закупка {shop_price}, наценка "
                          f"{markup or '0'}%) — дорогие ключи распроданы.")
            return True
        return False
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return False
    finally:
        db.release_lot_lock(lot_id, "restock")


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
    _reconcile_intents(v)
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


def _intent_age(intent) -> float:
    """Возраст интента в секундах (created_at — локальное ISO-время из db._now())."""
    try:
        from datetime import datetime
        return time.time() - datetime.fromisoformat(intent["created_at"]).timestamp()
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
      * orphan / pending с известным purchase_id — добирает коды через get_purchase.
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
                db.add_shop_keys(it["lot_id"], it["position_id"], purchase_id, codes, unit_cost=unit)
                _notify_ok(v, f"Сверка: восстановил <b>{len(codes)}</b> ключ(ей) покупки {purchase_id} "
                              f"для лота <code>{it['lot_id']}</code> — допишу в лот в этом же цикле.")
            db.set_purchase_intent(it["id"], "done", purchase_id=purchase_id)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)


def _restock_one(v, row) -> tuple[bool, bool]:
    """Ресток одного лота. -> (пополнили_ли_FunPay, была_ли_покупка)."""
    db = v.db
    lot_id = row["lot_id"]
    min_stock = row["min_stock"] or 0
    buy_restock = row["buy_restock"] or 0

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
        logger.warning(f"Ресток: у лота {lot_id} незавершённая покупка — жду сверку, не покупаю.")
        return False, False

    # Межпроцессный замок: демпер не должен сохранить свой (старый) слепок лота, пока мы дописываем
    # ключи в secrets — save_lot постит все поля, и его репрайс затёр бы нашу запись.
    if not db.acquire_lot_lock(lot_id, "restock", ttl=LOT_LOCK_TTL):
        logger.debug(f"Ресток: лот {lot_id} занят демпером — пропуск до следующего цикла")
        return False, False
    try:
        return _restock_one_locked(v, row, min_stock, buy_restock)
    finally:
        db.release_lot_lock(lot_id, "restock")


def _restock_one_locked(v, row, min_stock: int, buy_restock: int) -> tuple[bool, bool]:
    """Тело рестока одного лота (замок лота уже взят вызывающим)."""
    db, shop, acc = v.db, v.shop, v.account
    lot_id = row["lot_id"]
    position_id = row["position_id"]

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
    if len(current) >= min_stock:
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

    # 3) Покупка. Интент пишется ДО POST: если ответ потеряется, сверка найдёт покупку в истории
    #    магазина и доберёт коды — повторной покупки (двойного списания) не будет.
    intent_id = db.add_purchase_intent(lot_id, position_id, buy_restock)
    try:
        purchase = shop.purchase(position_id, buy_restock)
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
    if not codes:
        # Куплено, но кодов в ответе нет (аномалия API). С purchase_id сверка доберёт их через
        # get_purchase; без него интент остаётся pending — доберём по истории.
        if purchase_id is not None:
            db.set_purchase_intent(intent_id, "orphan", purchase_id=purchase_id)
        logger.warning(f"Ресток: покупка для лота {lot_id} вернула 0 кодов — доберу сверкой")
        return False, True

    # 4) БУФЕР ПЕРВЫМ — деньги потрачены, коды не теряем. unit_cost — для авто-цены (снижение
    #    продажи возможно только после распродажи ключей, купленных дороже).
    try:
        db.add_shop_keys(lot_id, position_id, purchase_id, codes, unit_cost=price)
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
        return False, True

    # 5) Дописать в FunPay: СВЕЖИЙ слепок лота. Старый пережил несколько HTTP-вызовов — за это время
    #    Авто-выдача могла продать ключ (строка secrets исчезает на FunPay), и сохранение старого
    #    слепка воскресило бы проданный ключ (двойная продажа). Дозаписываем строго в конец.
    fresh = acc.get_lot_fields(int(lot_id))
    if fresh is None:
        _alert(v, f"refetch_{lot_id}",
               f"Лот <code>{lot_id}</code> не перечитался после покупки — ключи в буфере, "
               "дошлю в следующем цикле.")
        return False, True

    # Защита от продажи в минус при дозакупе: закупка могла подорожать — поднимаем цену тем же
    # save_lot, которым дописываем ключи (лоты вне демпера; демперские держит демпер). Минималка
    # учитывает и самый дорогой непроданный ключ. Только ВВЕРХ: снижение делает sync_prices,
    # когда дорогой сток распродан. Если flush не сохранит (дедуп/сбой), цену выставит ближайший
    # проход sync_prices.
    floor_note = None
    try:
        dump_row = db.get_dumping_lot(lot_id)
        if dump_row is not None and not dump_row["enabled"]:
            cur = getattr(fresh, "price", None)
            max_cost, _ = db.get_stock_costs(lot_id, _secrets_lines(fresh.fields.get("secrets", "")))
            floor_cost = max(price, max_cost) if max_cost is not None else price
            floor = _min_lot_price(floor_cost, dump_row["markup"])
            if cur is not None and cur + 1e-9 < floor:
                fresh.price = floor
                floor_note = (cur, floor)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)

    appended = _flush_buffer(v, lot_id, fresh)
    if appended and floor_note:
        _notify_ok(v, f"Закупка подорожала: цена лота <code>{lot_id}</code> поднята "
                      f"<b>{floor_note[0]} → {floor_note[1]}</b> при дозакупе — защита от продажи в минус.")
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

    _notify_ok(v, f"Лот {_lot_ref(v, lot_id, lot_fields)} пополнен на <b>{len(to_append)}</b> "
                  f"ключ(ей) из DPGame{cost_note}.")
    return True
