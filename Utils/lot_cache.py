"""
Общий «снимок» лота для основного бота и демпера.

И ресток (основной бот), и демпер (отдельный процесс) читают одну и ту же страницу лота
(lots/offerEdit) чаще всего лишь затем, чтобы убедиться, что делать ничего не нужно: ключей хватает,
цена не изменилась. Вдвоём они упирались в лимит запросов FunPay (429). Здесь результат чтения
кладётся в общую БД, и второй процесс берёт его оттуда, пока снимок свежий.

ПРАВИЛО БЕЗОПАСНОСТИ. Снимок — только для РЕШЕНИЯ «надо ли что-то делать». Любая запись в лот
делается со свежего чтения с FunPay: save_lot постит все поля, включая secrets, и сохранение
старого слепка вернуло бы в лот уже проданный ключ (двойная продажа). Объект из снимка помечен
`from_cache = True`, и Account.save_lot отказывается его сохранять.

Снимок сбрасывается:
  * при любом сохранении лота (хук Account.lot_saved_hook, ставится install());
  * при продаже (handlers: новый заказ -> drop);
  * целиком — при старте основного бота (пока он был выключен, события продаж не приходили).
Изменения, сделанные руками на сайте FunPay, видны для решений с задержкой до TTL.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from FunPayAPI import types

logger = logging.getLogger("FPV.lot_cache")

DEFAULT_TTL = 600        # сек: сколько снимок считается свежим ([Other] lotCacheTtl; 0 — выключить)
STATS_EVERY = 300        # сек: как часто писать в лог, сколько чтений сэкономлено

_stats_lock = threading.Lock()
_stats = {"hit": 0, "miss": 0, "since": time.time()}


def ttl(v) -> int:
    try:
        return max(0, int(float(v.MAIN_CFG["Other"].get("lotCacheTtl", DEFAULT_TTL))))
    except Exception:
        return DEFAULT_TTL


def install(v) -> None:
    """Ставит на аккаунт хук «лот сохранён» -> сброс снимка. Вызывается при старте обоих процессов."""
    account, db = getattr(v, "account", None), getattr(v, "db", None)
    if account is None or db is None:
        return

    def _saved(lot_id) -> None:
        try:
            db.lot_snapshot_drop(lot_id)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)

    try:
        account.lot_saved_hook = _saved
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def drop(v, lot_id=None) -> None:
    """Сбрасывает снимок лота (lot_id=None — все снимки)."""
    db = getattr(v, "db", None)
    if db is None:
        return
    try:
        db.lot_snapshot_drop(lot_id)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _count(kind: str) -> None:
    with _stats_lock:
        _stats[kind] += 1
        if time.time() - _stats["since"] < STATS_EVERY:
            return
        hit, miss, period = _stats["hit"], _stats["miss"], time.time() - _stats["since"]
        _stats.update(hit=0, miss=0, since=time.time())
    if hit:
        logger.info(f"Снимки лотов: за {round(period / 60)} мин из общего снимка взято {hit}, "
                    f"прочитано с FunPay {miss}.")


def _pack(lot) -> str:
    return json.dumps({"prices": lot.prices, "table_price": lot.table_price,
                       "commission_percent": lot.commission_percent, "currency": lot.currency,
                       "fields": dict(lot.fields)}, ensure_ascii=False)


def _unpack(lot_id, payload: str):
    d = json.loads(payload)
    lot = types.LotFields(int(lot_id), d["prices"], d["table_price"], d["commission_percent"],
                          d["currency"], d["fields"])
    lot.from_cache = True
    return lot


def fresh(v, lot_id):
    """Свежее чтение лота с FunPay; результат кладётся в общий снимок. -> LotFields | None."""
    started = time.time()
    lot = v.account.get_lot_fields(int(lot_id))
    _count("miss")
    db = getattr(v, "db", None)
    # Кладём только настоящий LotFields (не None и не тестовую заглушку) и только при включённом кэше.
    if db is not None and isinstance(lot, types.LotFields) and ttl(v) > 0:
        try:
            db.lot_snapshot_put(lot_id, _pack(lot), started)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return lot


def get(v, lot_id):
    """Лот для РЕШЕНИЯ: из общего снимка, если он свежий, иначе с FunPay. У объекта из снимка
    `from_cache = True` — сохранять его нельзя, перед записью нужен fresh()."""
    db, max_age = getattr(v, "db", None), ttl(v)
    if db is not None and max_age > 0:
        try:
            payload = db.lot_snapshot_get(lot_id, max_age)
            if payload:
                lot = _unpack(lot_id, payload)
                _count("hit")
                return lot
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
    return fresh(v, lot_id)


def is_cached(lot) -> bool:
    return bool(getattr(lot, "from_cache", False))
