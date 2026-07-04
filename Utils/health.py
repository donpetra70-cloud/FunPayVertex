# -*- coding: utf-8 -*-
"""Мониторинг здоровья парсинга FunPay.

Весь бот читает HTML FunPay по хардкоду CSS-классов и русских строк, и это ломается МОЛЧА:
  * ``Runner.listen(ignore_exceptions=True)`` глушит любое исключение парсинга в DEBUG-трейс и
    крутится дальше — даже «громкий» AttributeError превращается в тихо вставший поток событий;
  * ``get_sells()`` при сломанном селекторе строки ``a.tc-item`` возвращает ``(None, [])`` —
    байт-в-байт как пустая страница заказов, так что «заказов нет» неотличимо от «парсер умер».

Итог: при смене вёрстки FunPay бот не падает и не пишет ошибку — он остаётся зелёным и мёртвым,
пока не пожалуется покупатель. Этот модуль периодически проверяет несколько дешёвых инвариантов
и при явной поломке шлёт владельцу КРИТИЧЕСКИЙ алерт в Telegram (критический тип обходит тумблеры
уведомлений — см. tg_bot/chat_sync_plugin.py).

Запускается фоновым демон-потоком из POST_START-хендлера (handlers.start_health_monitor).
Состояние (стрики, отметки времени) — в таблице ``meta`` БД. Алерты троттлятся, чтобы не спамить.
"""
import logging
import time

logger = logging.getLogger("FPV.health")

# Интервал между проверками (сек). 300с = 5 мин: дёшево (1 доп. запрос get_sells за цикл),
# при этом поломка ловится в пределах ~5 минут, а не «когда пожалуется покупатель».
CHECK_INTERVAL = 300
# Сколько проверок подряд инвариант должен быть нарушен, прежде чем алертить (гасит разовый сбой сети).
STREAK_LIMIT = 3
# Не повторять один и тот же алерт (по ключу) чаще, чем раз в N секунд.
ALERT_THROTTLE = 6 * 3600
# Демпер считаем живым, если его heartbeat в meta не старше N секунд (цикл демпера ~40с, берём с запасом).
DUMPER_STALE_AFTER = 15 * 60
# Синк магазина считаем живым, если его heartbeat не старше N секунд (цикл ~8 мин, берём с запасом).
SHOP_STALE_AFTER = 30 * 60

_last_alert_ts: dict[str, float] = {}


def _alert(v, key: str, text: str) -> None:
    """Шлёт владельцу критический алерт (троттлится по ``key``). Никогда не роняет вызывающего."""
    now = time.time()
    if now - _last_alert_ts.get(key, 0) < ALERT_THROTTLE:
        return
    _last_alert_ts[key] = now
    logger.warning("Здоровье парсинга: %s", text)
    tg = getattr(v, "telegram", None)
    if not tg:
        return
    try:
        from tg_bot.utils import NotificationTypes
        tg.send_notification(
            f"⚠️ <b>Здоровье парсинга FunPay</b>\n\n{text}",
            notification_type=NotificationTypes.critical,
        )
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _meta_get_int(v, key: str, default: int = 0) -> int:
    try:
        raw = v.db.get_meta(key)
        return int(raw) if raw is not None else default
    except Exception:
        return default


def _meta_set(v, key: str, value) -> None:
    try:
        v.db.set_meta(key, str(value))
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _check_currency(v, acc) -> None:
    """get() зануляет currency, если сломался парс переключателя валют (account.py get() ~244-249)."""
    try:
        if getattr(acc, "currency", None) is None:
            _alert(v, "currency_none",
                   "Валюта аккаунта не распозналась (<code>currency=None</code>) — вероятно, изменился "
                   "селектор переключателя валют. Цена/валюта заказов могут писаться в БД/таблицу неверно.")
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _check_categories(v, acc) -> None:
    """Если __setup_categories сломался, список категорий пуст → авто-подъём и таргетинг демпинга
    молча мертвы. Алертим только при СХЛОПЫВАНИИ (было >0, стало 0)."""
    try:
        count = len(acc.categories or [])
        last = _meta_get_int(v, "health_category_count", -1)
        if count == 0 and last > 0:
            _alert(v, "categories_zero",
                   f"Карта категорий FunPay схлопнулась до 0 (было {last}) — вероятно, изменился селектор "
                   "списка игр (<code>promo-game-list</code>). Авто-подъём и таргетинг демпинга не работают.")
        if count > 0:
            _meta_set(v, "health_category_count", count)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _check_dumper_heartbeat(v) -> None:
    """Демпер — отдельный процесс; он пишет heartbeat в meta каждый цикл. Если автодемпинг включён,
    а heartbeat устарел — процесс демпера, вероятно, упал или завис."""
    try:
        if not v.MAIN_CFG["FunPay"].getboolean("autoDumping"):
            return
        hb = _meta_get_int(v, "dumper_heartbeat_ts", 0)
        if hb and (time.time() - hb) > DUMPER_STALE_AFTER:
            mins = int((time.time() - hb) / 60)
            _alert(v, "dumper_stale",
                   f"Автодемпинг включён, но процесс демпера молчит {mins} мин (нет свежего heartbeat в БД). "
                   "Вероятно, демпер упал или завис — цены не обновляются.")
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _check_shop_heartbeat(v) -> None:
    """Синк с магазином (Фаза 3) пишет heartbeat в meta каждый цикл. Если [Shop] включён, а heartbeat
    устарел — цикл синка, вероятно, встал (цены/ресток не обновляются)."""
    try:
        if not v.MAIN_CFG["Shop"].getboolean("enabled"):
            return
        hb = _meta_get_int(v, "shop_sync_heartbeat_ts", 0)
        if hb and (time.time() - hb) > SHOP_STALE_AFTER:
            mins = int((time.time() - hb) / 60)
            _alert(v, "shop_stale",
                   f"Синхронизация с магазином включена, но цикл молчит {mins} мин (нет свежего heartbeat "
                   "в БД). Вероятно, синк встал — цены/ресток не обновляются.")
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _check_order_stream(v, acc) -> None:
    """Канарейка списка заказов — самое важное. get_sells() при сломанном селекторе строки a.tc-item
    возвращает (None, []) = неотличимо от «заказов нет». Кросс-проверка: бейдж active_sales > 0, но
    строк 0 несколько проверок подряд → селектор сломан, новые заказы/возвраты НЕ отслеживаются."""
    sells = None
    try:
        _, sells = acc.get_sells()
        _meta_set(v, "health_sells_error_streak", 0)
    except Exception:
        # get_sells упал с ИСКЛЮЧЕНИЕМ (а не тихо (None,[])) — тоже сигнал поломки/сети.
        logger.debug("TRACEBACK", exc_info=True)
        streak = _meta_get_int(v, "health_sells_error_streak") + 1
        _meta_set(v, "health_sells_error_streak", streak)
        if streak >= STREAK_LIMIT:
            _alert(v, "sells_error",
                   f"Парсер списка заказов падает с ошибкой {streak} проверок подряд — вероятно, изменилась "
                   "вёрстка страницы заказов (/orders/trade). Проверьте логи.")
        return

    if sells is None:
        return
    active = getattr(acc, "active_sales", 0) or 0
    if active > 0 and len(sells) == 0:
        streak = _meta_get_int(v, "health_sells_empty_streak") + 1
        _meta_set(v, "health_sells_empty_streak", streak)
        if streak >= STREAK_LIMIT:
            _alert(v, "sells_empty",
                   f"В профиле активных продаж: {active}, но парсер списка заказов вернул 0 строк {streak} "
                   "проверок подряд — вероятно, сломался селектор <code>a.tc-item</code>. Новые заказы и "
                   "возвраты сейчас могут НЕ отслеживаться.")
    else:
        _meta_set(v, "health_sells_empty_streak", 0)


def health_check(v) -> None:
    """Одна проверка инвариантов парсинга. Каждая ветка изолирована try/except — мониторинг здоровья
    сам по себе никогда не должен ронять бота."""
    acc = getattr(v, "account", None)
    if acc is None or getattr(v, "db", None) is None:
        return
    _check_currency(v, acc)
    _check_categories(v, acc)
    _check_dumper_heartbeat(v)
    _check_shop_heartbeat(v)
    _check_order_stream(v, acc)   # делает 1 сетевой запрос — последним


def health_loop(v) -> None:
    """Фоновый демон-цикл. Останавливается при смене run_id (перезапуск вертекса), как process_events."""
    instance_id = getattr(v, "run_id", 0)
    logger.info("$CYANМониторинг здоровья парсинга запущен (интервал %sс).", CHECK_INTERVAL)
    time.sleep(60)   # дать боту прогрузить аккаунт/категории/первый get_sells
    while True:
        if getattr(v, "run_id", 0) != instance_id:
            return
        try:
            health_check(v)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        time.sleep(CHECK_INTERVAL)
