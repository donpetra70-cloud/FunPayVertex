# -*- coding: utf-8 -*-
"""Операторские лоты DPGame (донат в игры Supercell и т.п.): товар выдаёт не ключом, а человек-оператор
магазина, которому нужна почта игрового аккаунта и одноразовый код входа из письма.

Отличие от рестока: ключи покупаются заранее, а здесь покупка в DPGame делается ПОСЛЕ оплаты на
FunPay, на данные конкретного покупателя. Сценарий одного заказа FunPay (таблица operator_orders):

  await_email   заказ оплачен -> просим почту аккаунта; почту достаём из любого текста шаблоном;
  await_confirm «Ваша почта: X, верно?» -> ждём «да» (другой адрес = замена и новый вопрос);
  buying        покупаем позицию в DPGame (проверки: позиция включена, цена не подскочила, баланс);
  purchasing    POST покупки отправлен, ответ ещё не записан (остался после сбоя = исход неизвестен);
  in_work       заказ DPGame опрашивается; оператор запросил код -> просим у покупателя и передаём;
  done          выполнен: покупателю — скриншоты и просьба подтвердить заказ;
  manager       отмена/сбой/неясность: покупателю «передано менеджеру», владельцу алерт. На FunPay
                бот НИЧЕГО не возвращает — решает человек (при отмене DPGame сам вернул деньги на баланс);
  closed        возврат на FunPay до покупки — делать нечего.

Деньги: POST покупки не ретраится и не повторяется никогда. Состояние purchasing пишется ДО запроса,
поэтому ни сбой сети, ни падение процесса посреди покупки не приводят к второй покупке — такой
заказ уходит менеджеру с пометкой «исход неизвестен».

Модуль не зависит от Telegram-панели: точки входа — on_new_order / on_new_message /
on_order_status_changed (хендлеры событий FunPay), tick (один проход опроса, его крутит
operator_loop) и sync_operator_lots (автовыключение лотов, вызывается из цикла shop_sync).
Настройки и тексты сообщений покупателю — configs/operator.cfg (создаётся сам, читается на лету).
"""
from __future__ import annotations

import configparser
import io
import logging
import os
import re
import threading
import time

import requests

from Utils.shop_client import ShopAPIError

logger = logging.getLogger("FPV.operator")

CFG_PATH = "configs/operator.cfg"
_LOCK = threading.RLock()          # переходы состояний: хендлер сообщений и цикл опроса — разные потоки
PURCHASING_STALE = 120             # сек; purchasing дольше этого = покупка оборвалась, исход неизвестен
BUYING_TIMEOUT = 1800              # сек; не удаётся купить (нет баланса/позиция выключена) -> менеджеру
PROOF_MAX_BYTES = 10 * 1024 * 1024
ORDER_DEAD_STATUSES = {"failed", "cancelled", "canceled", "refunded", "expired", "rejected"}

_DEFAULTS = {
    "Settings": {
        "pollInterval": "30",          # сек; как часто опрашивать заказы DPGame в работе
        "emailReminders": "600,3600",  # сек после оплаты: напоминания про почту; после последнего — алерт владельцу
        "confirmReminder": "600",      # сек: напомнить про «да», если покупатель не подтвердил почту
        "codeReminders": "300,1200",   # сек после запроса кода: напоминания про код
        "quietBeforeHint": "60",       # сек тишины покупателя перед ответом «не вижу почту»
        "priceGuardPct": "3",          # не покупать, если цена DPGame выше себестоимости лота больше чем на N %
        "balanceReserve": "0",         # считать, что денег нет, если баланс DPGame после покупки ниже этого
        "sendProofImages": "1",        # 1 — скриншоты картинками в чат FunPay, 0 — покупателю не слать (ссылки придут только вам в Telegram)
    },
    "Texts": {
        "ask_email": "Спасибо за покупку! Чтобы выполнить заказ, пришлите почту, к которой привязан "
                     "игровой аккаунт (Supercell ID).",
        "email_not_found": "Не вижу почту в сообщении. Пришлите, пожалуйста, адрес почты аккаунта, "
                           "например: name@gmail.com",
        "email_invalid": "Похоже на почту, но в адресе ошибка. Проверьте и пришлите ещё раз, "
                         "например: name@gmail.com",
        "email_many": "В сообщении несколько адресов. Пришлите один — тот, к которому привязан аккаунт.",
        "email_remind": "Напоминаю: для выполнения заказа нужна почта игрового аккаунта. Пришлите её сюда.",
        "confirm_email": "Ваша почта: {email}, верно?\\nНапишите «Да», чтобы я начал выполнять заказ. "
                         "Если адрес неверный — пришлите правильный.",
        "confirm_remind": "Жду подтверждения: почта {email} верна? Напишите «Да» или пришлите "
                          "правильный адрес.",
        "accepted": "Принято, заказ передан в работу. Когда понадобится код из письма, я напишу сюда — "
                    "оставайтесь, пожалуйста, на связи.",
        "need_code": "На почту {email} отправлен код для входа. Пришлите его сюда (цифры из письма) — "
                     "он нужен, чтобы выполнить заказ.",
        "code_rejected": "Код не подошёл или устарел. На почту {email} отправлен новый — пришлите его сюда.",
        "code_remind": "Напоминаю: жду код из письма на {email}. Без него заказ не может быть выполнен.",
        "code_sent": "Код получил и передал оператору. Ожидайте.",
        "next_unit": "Выполнено {n} из {total}. Приступаю к следующему — снова понадобится код из письма.",
        "done": "Заказ выполнен! Проверьте аккаунт и, пожалуйста, подтвердите выполнение заказа на FunPay.",
        "to_manager": "Заказ передан менеджеру — он ответит вам в этом чате.",
    },
}
_cfg_cache: tuple[float, configparser.ConfigParser] | None = None


def _spawn(fn, *args) -> None:
    """Фоновый запуск (в тестах подменяется на синхронный вызов)."""
    threading.Thread(target=fn, args=args, daemon=True).start()


# ============================== настройки и тексты ==============================
def _load_cfg() -> configparser.ConfigParser:
    """configs/operator.cfg поверх дефолтов; файл создаётся при первом обращении, перечитывается
    при изменении (правки применяются без рестарта). Любая проблема с файлом -> дефолты."""
    global _cfg_cache
    try:
        mtime = os.path.getmtime(CFG_PATH)
    except OSError:
        mtime = -1.0
    if _cfg_cache is not None and _cfg_cache[0] == mtime:
        return _cfg_cache[1]
    cfg = configparser.ConfigParser(interpolation=None, delimiters=(":", "="))
    cfg.optionxform = str
    cfg.read_dict(_DEFAULTS)
    if mtime < 0:
        try:
            if os.path.isdir(os.path.dirname(CFG_PATH)):
                with open(CFG_PATH, "w", encoding="utf-8") as f:
                    f.write("# Операторские лоты DPGame: настройки и тексты сообщений покупателю.\n"
                            "# Правки применяются без перезапуска. Перенос строки в тексте — \\n.\n"
                            "# Пустой текст = сообщение не отправляется (например ask_email, если\n"
                            "# просьба прислать почту уже стоит в шаблоне лота FunPay после оплаты).\n\n")
                    cfg.write(f)
                mtime = os.path.getmtime(CFG_PATH)
        except OSError:
            logger.debug("TRACEBACK", exc_info=True)
    else:
        try:
            cfg.read(CFG_PATH, encoding="utf-8")
        except (configparser.Error, OSError, UnicodeDecodeError):
            logger.warning(f"Оператор: {CFG_PATH} не читается — использую значения по умолчанию")
            cfg = configparser.ConfigParser(interpolation=None, delimiters=(":", "="))
            cfg.optionxform = str
            cfg.read_dict(_DEFAULTS)
    _cfg_cache = (mtime, cfg)
    return cfg


def _num(key: str) -> float:
    try:
        return float(_load_cfg()["Settings"].get(key, _DEFAULTS["Settings"][key]))
    except (TypeError, ValueError):
        return float(_DEFAULTS["Settings"][key])


def _schedule(key: str) -> list[int]:
    raw = _load_cfg()["Settings"].get(key, _DEFAULTS["Settings"][key])
    out = []
    for part in str(raw).split(","):
        try:
            out.append(max(1, int(float(part.strip()))))
        except ValueError:
            continue
    return sorted(out)


def _text(key: str, **fmt) -> str:
    raw = _load_cfg()["Texts"].get(key, _DEFAULTS["Texts"].get(key, "")) or ""
    raw = raw.replace("\\n", "\n").strip()
    if not raw:
        return ""
    try:
        return raw.format(**fmt)
    except (KeyError, IndexError, ValueError):
        return raw   # владелец написал лишнюю {скобку} — шлём как есть, а не теряем сообщение


# ============================== разбор сообщений покупателя ==============================
_EMAIL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._%+\-]*@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}")
_EMAIL_HINT_RE = re.compile(r"@|собак|gmail|mail\.|yandex|яндекс|icloud|outlook|hotmail|rambler|"
                            r"почт[аыу]\s*[:\-]", re.IGNORECASE)
_YES_RE = re.compile(r"^(да+|дa|ага|угу|верно|вс[её]\s+верно|правильно|подтверждаю|точно|именно|"
                     r"yes|yep|yeah|ok|ок|окей)(?![a-zа-яё])", re.IGNORECASE)
_NO_RE = re.compile(r"^(нет|неа|не\s+верно|неверно|неправильно|не\s+правильно|не\s+та|ошибся|ошиблась|"
                    r"no|nope)(?![a-zа-яё])", re.IGNORECASE)
_CODE_RE = re.compile(r"(?<!\d)\d(?:[ \-]?\d){3,7}(?!\d)")


def find_emails(text: str) -> list[str]:
    """Адреса почты из произвольного текста («Привет, вот моя почта: a@b.ru»), без повторов."""
    out: list[str] = []
    for m in _EMAIL_RE.findall(text or ""):
        e = m.strip(".").lower()
        if ".." not in e and e not in out:
            out.append(e)
    return out


def looks_like_email_attempt(text: str) -> bool:
    """Покупатель явно пытался написать почту, но адрес не разобрался (gmail,com / пробел / кириллица)."""
    return bool(_EMAIL_HINT_RE.search(text or ""))


def _norm_reply(text: str) -> str:
    return re.sub(r"^[\s\"'«»(\[]+", "", (text or "").strip())


def is_yes(text: str) -> bool:
    t = _norm_reply(text)
    return t.rstrip(" .!)") == "+" or bool(_YES_RE.match(t)) and not _NO_RE.match(t)


def is_no(text: str) -> bool:
    t = _norm_reply(text)
    return t.rstrip(" .!)") == "-" or bool(_NO_RE.match(t))


def find_code(text: str) -> str | None:
    """Одноразовый код входа из сообщения: 4-8 цифр (у Supercell — 6), допускаются «123 456» и
    «123-456». Если чисел несколько — берём шестизначное, иначе первое."""
    found = [re.sub(r"\D", "", m) for m in _CODE_RE.findall(text or "")]
    found = [c for c in found if 4 <= len(c) <= 8]
    if not found:
        return None
    return next((c for c in found if len(c) == 6), found[0])


# ============================== уведомления ==============================
def _tg(v, text: str, critical: bool = False, throttle_key: str | None = None) -> None:
    """Уведомление владельцу. critical — во все чаты уведомлений (нужно действие человека);
    обычное — туда же, где ресток. throttle_key — не чаще раза в 6 часов по этому ключу."""
    if throttle_key:
        from Utils.shop_sync import _throttle_ok
        if not _throttle_ok(v, throttle_key):
            return
    (logger.warning if critical else logger.info)(f"Оператор: {re.sub(r'<[^>]+>', '', text)}")
    tg = getattr(v, "telegram", None)
    if not tg:
        return
    try:
        from tg_bot.utils import NotificationTypes
        tg.send_notification(f"👤 <b>Операторские заказы</b>\n\n{text}",
                             notification_type=NotificationTypes.critical if critical
                             else NotificationTypes.products_alert)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _esc(s) -> str:
    return str(s if s is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _order_ref(row) -> str:
    return (f"<a href=\"https://funpay.com/orders/{_esc(row['fp_order_id'])}/\">#{_esc(row['fp_order_id'])}</a> "
            f"(покупатель <b>{_esc(row['buyer'])}</b>, лот <code>{row['lot_id']}</code>)")


def _say(v, row, key: str, **fmt) -> bool:
    """Сообщение покупателю в чат FunPay по ключу текста. Пустой текст — не отправляем."""
    text = _text(key, **fmt)
    if not text:
        return False
    try:
        return bool(v.send_message(row["chat_id"], text, row["buyer"]))
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return False


def _to_manager(v, row, reason: str, tell_buyer: bool = True) -> None:
    """Бот прекращает вести заказ: покупателю — «передано менеджеру», владельцу — критический алерт."""
    v.db.op_update(row["fp_order_id"], state="manager", note=reason[:500], state_ts=int(time.time()))
    if tell_buyer:
        _say(v, row, "to_manager")
    dp = f"\nЗаказ DPGame: <code>{_esc(row['dp_order_id'])}</code>" if row["dp_order_id"] else ""
    email = f"\nПочта: <code>{_esc(row['email'])}</code>" if row["email"] else ""
    _tg(v, f"⚠️ Заказ {_order_ref(row)} передан менеджеру.\n<b>Причина:</b> {_esc(reason)}{email}{dp}\n"
           "Бот этот заказ больше не ведёт и на FunPay ничего не возвращает — решение за вами.",
        critical=True)


# ============================== события FunPay ==============================
def _operator_row(v, lot_id):
    row = v.db.get_shop_restock(lot_id) if lot_id is not None else None
    if row is None or row["position_id"] is None or not row["operator"]:
        return None
    return row


_REGISTRY_RETRY_EVERY = 60     # сек: не чаще перечитывать лоты с FunPay ради неопознанного заказа
_registry_retry_ts = 0.0


def _resolve_lot(v, description) -> dict:
    """Лот заказа по описанию. Реестр лотов обновляется раз в 10 минут, поэтому заказ на только что
    созданный (или переименованный) лот может не найтись: тогда, если операторские лоты вообще есть,
    один раз перечитываем лоты с FunPay и пробуем снова."""
    global _registry_retry_ts
    from Utils import orders as orders_mod
    match = orders_mod.resolve_order_lot(v, description)
    if match.get("lot_id") is not None or match.get("ambiguous"):
        return match
    if not any(r["operator"] for r in v.db.list_shop_mapped()):
        return match
    if time.time() - _registry_retry_ts < _REGISTRY_RETRY_EVERY:
        return match
    _registry_retry_ts = time.time()
    try:
        update = getattr(v, "update_lots_and_categories", None)
        if update is not None:
            update()
        orders_mod.refresh_lot_registry(v)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return match
    match = orders_mod.resolve_order_lot(v, description)
    if match.get("lot_id") is not None:
        logger.info(f"Оператор: лот {match['lot_id']} найден после обновления реестра лотов")
    return match


def on_new_order(v, e, *args) -> None:
    """NEW_ORDER: если заказ — на операторский лот, заводим его и просим у покупателя почту."""
    db = getattr(v, "db", None)
    if db is None or getattr(v, "shop", None) is None:
        return
    try:
        order = e.order
        match = _resolve_lot(v, order.description)
        if match.get("ambiguous"):
            if any(_operator_row(v, i) is not None for i in match.get("tied_ids") or []):
                _tg(v, f"⚠️ Заказ <code>#{_esc(order.id)}</code> ({_esc(order.buyer_username)}): не смог "
                       "однозначно определить лот по названию, а среди совпавших есть операторский. "
                       "Бот заказ НЕ ведёт — выполните вручную. Сделайте названия лотов различимыми.",
                    critical=True)
            return
        row = _operator_row(v, match.get("lot_id"))
        if row is None:
            return
        chat = v.account.get_chat_by_name(order.buyer_username, True)
        if chat is None:
            _tg(v, f"⚠️ Операторский заказ <code>#{_esc(order.id)}</code> ({_esc(order.buyer_username)}): "
                   "не нашёл чат с покупателем — выполните заказ вручную.", critical=True)
            return
        if not db.op_create(order.id, row["lot_id"], row["position_id"], chat.id,
                            order.buyer_username, getattr(order, "amount", None) or 1):
            return   # уже заведён (повтор события)
        logger.info(f"Оператор: заказ #{order.id} на лот {row['lot_id']} (позиция {row['position_id']}) — "
                    "жду почту покупателя")
        _say(v, db.op_get(order.id), "ask_email")
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def on_new_message(v, e, *args) -> None:
    """NEW_MESSAGE: сообщение покупателя в чате с незавершённым операторским заказом."""
    db = getattr(v, "db", None)
    if db is None or getattr(v, "shop", None) is None:
        return
    try:
        msg = getattr(e, "message", None)
        if msg is None or not getattr(msg, "text", None):
            return   # режим старых сообщений / картинка — автора не определить, не действуем
        if msg.author_id in (0, getattr(v.account, "id", None)) or getattr(msg, "by_bot", False) \
                or getattr(msg, "badge", None):
            return   # системное / наше / поддержка FunPay
        if db.op_active_by_chat(msg.chat_id) is None:
            return
        with _LOCK:
            row = db.op_active_by_chat(msg.chat_id)
            if row is not None:
                _on_buyer_text(v, row, msg.text)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def on_order_status_changed(v, e, *args) -> None:
    """ORDER_STATUS_CHANGED: возврат на FunPay. До покупки в DPGame — просто закрываем; после —
    деньги в DPGame уже потрачены, это видит только человек."""
    db = getattr(v, "db", None)
    if db is None:
        return
    try:
        status = getattr(getattr(e.order, "status", None), "name", "")
        if status != "REFUNDED":
            return
        with _LOCK:
            row = db.op_get(e.order.id)
            if row is None:
                return
            if row["state"] in ("await_email", "await_confirm", "buying"):
                db.op_update(row["fp_order_id"], state="closed", note="возврат на FunPay до покупки",
                             state_ts=int(time.time()))
                logger.info(f"Оператор: заказ #{row['fp_order_id']} возвращён на FunPay до покупки — закрыт")
            elif row["state"] in ("purchasing", "in_work"):
                _to_manager(v, row, "по заказу сделан возврат на FunPay, а заказ в DPGame уже оплачен и в работе",
                            tell_buyer=False)
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def _on_buyer_text(v, row, text: str) -> None:
    db = v.db
    oid = row["fp_order_id"]
    now = int(time.time())
    state = row["state"]

    if state in ("await_email", "await_confirm"):
        emails = find_emails(text)
        if len(emails) > 1:
            db.op_update(oid, last_buyer_ts=now, hint_pending=0)
            _say(v, row, "email_many")
            return
        if len(emails) == 1:
            db.op_update(oid, email=emails[0], state="await_confirm", state_ts=now, reminders=0,
                         hint_pending=0, last_buyer_ts=now)
            _say(v, row, "confirm_email", email=emails[0])
            return
        if state == "await_email":
            # Почты нет. Сразу не отвечаем: покупатель часто пишет «Привет» / «Да момент» / почту
            # тремя сообщениями подряд — подсказку даст tick после паузы.
            hint = 2 if looks_like_email_attempt(text) else max(1, int(row["hint_pending"] or 0))
            db.op_update(oid, last_buyer_ts=now, hint_pending=hint)
            return
        if is_yes(text):
            db.op_update(oid, state="buying", state_ts=now, reminders=0, last_buyer_ts=now)
            _say(v, row, "accepted")
            _spawn(_tick_one, v, oid)   # купить сразу, не дожидаясь очередного опроса
        elif is_no(text):
            db.op_update(oid, state="await_email", email=None, state_ts=now, reminders=0,
                         hint_pending=0, last_buyer_ts=now)
            _say(v, row, "email_remind")
        else:
            db.op_update(oid, last_buyer_ts=now)
        return

    if state == "in_work" and (row["dp_status"] or "") == "awaiting_code":
        code = find_code(text)
        if code:
            _submit_code(v, row, code)


def _submit_code(v, row, code: str) -> None:
    """Передаёт код оператору. Сам код в логи не пишем."""
    oid = row["fp_order_id"]
    try:
        ful = v.shop.submit_code(row["dp_order_id"], code)
    except ShopAPIError as e:
        if e.status == 400:
            # Код уже не ждут (оператор успел / заказ отменён) — следующий опрос покажет статус.
            logger.info(f"Оператор: заказ #{oid} — DPGame сейчас не ждёт код ({e.code or e.status})")
        else:
            logger.warning(f"Оператор: заказ #{oid} — код не передался: {e.code or e.status}")
            _tg(v, f"⚠️ Заказ {_order_ref(row)}: покупатель прислал код, но передать его в DPGame не "
                   f"удалось ({_esc(e.code or e.status)}). Попрошу код ещё раз при следующем запросе "
                   "оператора; если срочно — введите код в кабинете DPGame вручную.",
                critical=True, throttle_key=f"op_code_{oid}")
        return
    status = str((ful or {}).get("status") or "code_submitted").lower()
    v.db.op_update(oid, dp_status=status, reminders=0)
    logger.info(f"Оператор: заказ #{oid} — код покупателя передан оператору")
    _say(v, row, "code_sent")


# ============================== покупка и опрос ==============================
def _fields_for(position: dict, email: str) -> tuple[dict | None, str]:
    """Поля покупки по required_fields позиции. Бот умеет заполнять только почту аккаунта.
    -> (fields | None, какое обязательное поле заполнить нечем)."""
    specs = position.get("required_fields") or []
    if not specs:
        return {"account_email": email}, ""
    fields = {}
    for spec in specs:
        key = str(spec.get("key") or "")
        if str(spec.get("type") or "").lower() == "email" or "email" in key.lower() or "mail" in key.lower():
            fields[key] = email
        elif spec.get("required", True):
            return None, str(spec.get("label_ru") or key)
    return (fields, "") if fields else (None, "почта аккаунта")


def _known_cost(v, lot_id) -> float | None:
    """Себестоимость лота, от которой выставлена цена на FunPay (product_price из синка цены)."""
    try:
        dump = v.db.get_dumping_lot(lot_id)
        raw = dump["product_price"] if dump is not None else None
        return float(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return None


def _try_purchase(v, row, now: int) -> None:
    """Состояние buying: проверки и покупка одной штуки в DPGame. ТРАТИТ деньги, ровно один POST."""
    db, shop = v.db, v.shop
    oid, pid = row["fp_order_id"], row["position_id"]
    try:
        pos = shop.get_position(pid) or {}
        price = float(pos.get("price") or 0)
    except ShopAPIError as e:
        if e.status == 404:
            _to_manager(v, row, f"позиция DPGame {pid} не найдена")
        else:
            logger.warning(f"Оператор: заказ #{oid} — позиция {pid} не прочитана ({e}), повторю")
            _buying_timeout(v, row, now, "позиция DPGame не читается")
        return
    except (TypeError, ValueError):
        price = 0.0
    if price <= 0:
        _to_manager(v, row, f"позиция DPGame {pid} вернула некорректную цену")
        return
    if pos.get("is_offline"):
        _tg(v, f"Заказ {_order_ref(row)} ждёт: позиция DPGame {pid} выключена оператором. "
               "Куплю, как только её включат.", throttle_key=f"op_offline_{oid}")
        _buying_timeout(v, row, now, f"позиция DPGame {pid} выключена оператором")
        return
    if str(pos.get("fulfillment_type") or "").lower() != "operator":
        _to_manager(v, row, f"позиция DPGame {pid} больше не операторская — проверьте привязку лота")
        return
    fields, missing = _fields_for(pos, row["email"])
    if fields is None:
        _to_manager(v, row, f"позиция DPGame {pid} требует поле «{missing}», которое бот не умеет заполнять")
        return

    # Защита от покупки в минус: цена лота на FunPay выставлена от себестоимости, которую синк цены
    # обновляет раз в час. Если магазин за это время подорожал сильнее допуска — не покупаем.
    known = _known_cost(v, row["lot_id"])
    guard = _num("priceGuardPct")
    if known and price > known * (1 + guard / 100) + 1e-9:
        _to_manager(v, row, f"позиция DPGame подорожала: сейчас {price:g}, а цена лота считалась от "
                            f"{known:g} (допуск {guard:g} %). Покупка не сделана")
        return

    try:
        balance = float(shop.get_me().get("balance") or 0)
    except Exception as e:
        logger.warning(f"Оператор: заказ #{oid} — баланс DPGame не получен ({e}), повторю")
        _buying_timeout(v, row, now, "не удаётся получить баланс DPGame")
        return
    if balance - _num("balanceReserve") < price:
        _tg(v, f"⚠️ Не хватает баланса DPGame на заказ {_order_ref(row)}: нужно {price:g}, на балансе "
               f"{balance:g}. Пополните баланс — куплю сам.", critical=True, throttle_key="op_no_balance")
        _buying_timeout(v, row, now, f"не хватает баланса DPGame (нужно {price:g}, есть {balance:g})")
        return

    # Состояние purchasing — ДО запроса: падение процесса между POST и записью ответа не приведёт
    # ко второй покупке (tick увидит зависший purchasing и отдаст заказ менеджеру).
    db.op_update(oid, state="purchasing", state_ts=now)
    try:
        data = shop.purchase_operator(pid, fields)
    except ShopAPIError as e:
        row = db.op_get(oid)
        if e.code == "network_error" or (e.status is not None and e.status >= 500):
            _to_manager(v, row, f"покупка в DPGame: сбой ({e.code or e.status}), исход неизвестен. "
                                "Проверьте заказы в кабинете DPGame — повторно бот НЕ покупает")
        elif e.code == "insufficient_balance" or e.status == 403:
            db.op_update(oid, state="buying")            # state_ts не трогаем: таймаут buying идёт дальше
            _tg(v, f"⚠️ Не хватает баланса DPGame на заказ {_order_ref(row)}. Пополните баланс — куплю сам.",
                critical=True, throttle_key="op_no_balance")
        else:
            _to_manager(v, row, f"DPGame отказал в покупке: {e.code or e.status} {e.detail or ''}".strip())
        return
    except Exception as e:
        _to_manager(v, db.op_get(oid), f"покупка в DPGame: непредвиденная ошибка ({type(e).__name__}), "
                                       "исход неизвестен. Проверьте кабинет DPGame — повторно бот НЕ покупает")
        logger.debug("TRACEBACK", exc_info=True)
        return

    dp_order = data.get("order_id")
    if not dp_order:
        _to_manager(v, db.op_get(oid), "DPGame принял покупку, но не вернул номер заказа — проверьте кабинет")
        return
    status = str(((data.get("fulfillment") or {}).get("status")) or "queued").lower()
    try:
        cost = float((data.get("purchase") or {}).get("total_price"))
    except (TypeError, ValueError):
        cost = price
    db.op_update(oid, state="in_work", dp_order_id=str(dp_order), dp_status=status, code_req=None,
                 code_asked_ts=None, reminders=0, state_ts=now, unit_cost=cost)
    logger.info(f"$GREENОператор: заказ #{oid} — куплено в DPGame (заказ {dp_order}, {cost:g}), "
                f"статус {status}")


def _buying_timeout(v, row, now: int, why: str) -> None:
    if now - int(row["state_ts"] or now) >= BUYING_TIMEOUT:
        _to_manager(v, row, f"не удалось купить в DPGame за {BUYING_TIMEOUT // 60} мин: {why}")


def _poll(v, row, now: int) -> None:
    """Состояние in_work: один опрос заказа DPGame."""
    db = v.db
    oid = row["fp_order_id"]
    try:
        order = v.shop.get_order(row["dp_order_id"]) or {}
    except ShopAPIError as e:
        logger.warning(f"Оператор: заказ #{oid} — DPGame-заказ {row['dp_order_id']} не опросился: {e}")
        return
    ful = order.get("fulfillment") or {}
    status = str(ful.get("status") or order.get("fulfillment_status") or "").lower()
    top = str(order.get("status") or "").lower()

    if status == "cancelled" or (top in ORDER_DEAD_STATUSES and status != "completed"):
        why = str(ful.get("cancel_reason") or "").strip() or "без комментария"
        if ful.get("cancelled_by_timeout"):
            why = f"отменён по таймауту (покупатель не прислал код вовремя); комментарий: {why}"
        db.op_update(oid, dp_status=status or top)
        _to_manager(v, db.op_get(oid), f"заказ DPGame отменён — {why}. Деньги возвращены на баланс DPGame")
        return

    if status == "completed":
        _complete(v, row, ful, now)
        return

    if status == "awaiting_code":
        marker = f"{ful.get('code_requested_at') or ''}|{1 if ful.get('previous_code_rejected') else 0}"
        if marker != (row["code_req"] or "") or (row["dp_status"] or "") != "awaiting_code":
            db.op_update(oid, dp_status=status, code_req=marker, code_asked_ts=now, reminders=0)
            _say(v, row, "code_rejected" if ful.get("previous_code_rejected") else "need_code",
                 email=row["email"])
            return
        sched = _schedule("codeReminders")
        sent = int(row["reminders"] or 0)
        if sent < len(sched) and now - int(row["code_asked_ts"] or now) >= sched[sent]:
            db.op_update(oid, reminders=sent + 1)
            _say(v, row, "code_remind", email=row["email"])
        return

    if status and status != (row["dp_status"] or ""):
        db.op_update(oid, dp_status=status)


def _complete(v, row, ful: dict, now: int) -> None:
    db = v.db
    oid = row["fp_order_id"]
    done, total = int(row["done_units"] or 0) + 1, int(row["amount"] or 1)
    proofs = [str(u) for u in (ful.get("proofs") or []) if u]
    cost = f", закупка {row['unit_cost']:g}" if row["unit_cost"] is not None else ""
    if done < total:
        db.op_update(oid, done_units=done, state="buying", state_ts=now, dp_status=None, code_req=None,
                     code_asked_ts=None, reminders=0)
        _send_proofs(v, row, proofs)
        _say(v, row, "next_unit", n=done, total=total)
        _tg(v, f"Заказ {_order_ref(row)}: выполнено {done} из {total} (DPGame "
               f"<code>{_esc(row['dp_order_id'])}</code>{cost}).")
        return
    db.op_update(oid, done_units=done, state="done", state_ts=now, dp_status="completed")
    _send_proofs(v, row, proofs)
    _say(v, row, "done")
    _tg(v, f"✅ Заказ {_order_ref(row)} выполнен оператором DPGame "
           f"(<code>{_esc(row['dp_order_id'])}</code>{cost}).")


def _send_proofs(v, row, urls: list[str]) -> None:
    """Скриншоты-доказательства покупателю — только картинками (скачать -> загрузить на FunPay).
    Ссылки на сторонний ресурс в чат FunPay НЕ отправляются (риск блокировки): если картинкой не
    вышло или отправка выключена, ссылки уходят владельцу в Telegram."""
    if not urls:
        return
    base = getattr(v.shop, "base_url", "") or ""
    urls = [u if u.lower().startswith(("http://", "https://")) else f"{base}/{u.lstrip('/')}" for u in urls]
    failed = list(urls)
    if _num("sendProofImages") >= 1:
        failed = []
        for url in urls:
            try:
                resp = requests.get(url, timeout=30, proxies=getattr(v.shop, "proxies", None), stream=True)
                resp.raise_for_status()
                data = resp.raw.read(PROOF_MAX_BYTES + 1, decode_content=True)
                if not data or len(data) > PROOF_MAX_BYTES:
                    raise ValueError("пустой или слишком большой файл")
                image_id = v.account.upload_image(io.BytesIO(data))
                if not v.send_message(row["chat_id"], f"$photo={image_id}", row["buyer"]):
                    raise RuntimeError("сообщение с картинкой не отправлено")
            except Exception as e:
                logger.warning(f"Оператор: заказ #{row['fp_order_id']} — скриншот картинкой не отправлен "
                               f"({type(e).__name__}), ссылка уйдёт владельцу")
                logger.debug("TRACEBACK", exc_info=True)
                failed.append(url)
    if failed:
        why = ("не удалось отправить покупателю картинкой" if _num("sendProofImages") >= 1
               else "отправка покупателю выключена")
        _tg(v, f"🖼 Заказ {_order_ref(row)}: скриншоты выполнения — {why}. Ссылки в чат FunPay бот "
               f"не шлёт, при необходимости отправьте картинки вручную:\n"
               + "\n".join(_esc(u) for u in failed))


def _tick_row(v, row, now: int) -> None:
    db = v.db
    oid = row["fp_order_id"]
    state = row["state"]

    if state == "await_email":
        if row["hint_pending"] and now - int(row["last_buyer_ts"] or now) >= _num("quietBeforeHint"):
            db.op_update(oid, hint_pending=0)
            _say(v, row, "email_invalid" if int(row["hint_pending"]) == 2 else "email_not_found")
            return
        sched = _schedule("emailReminders")
        sent = int(row["reminders"] or 0)
        if sent < len(sched) and now - int(row["state_ts"] or now) >= sched[sent]:
            db.op_update(oid, reminders=sent + 1)
            _say(v, row, "email_remind")
            if sent + 1 == len(sched):
                _tg(v, f"Заказ {_order_ref(row)}: покупатель не прислал почту за {sched[sent] // 60} мин. "
                       "Напоминать больше не буду; пришлёт — продолжу сам.")
    elif state == "await_confirm":
        if not int(row["reminders"] or 0) and now - int(row["state_ts"] or now) >= _num("confirmReminder"):
            db.op_update(oid, reminders=1)
            _say(v, row, "confirm_remind", email=row["email"])
    elif state == "buying":
        _try_purchase(v, row, now)
    elif state == "purchasing":
        if now - int(row["state_ts"] or now) >= PURCHASING_STALE:
            _to_manager(v, row, "покупка в DPGame оборвалась (перезапуск/сбой во время запроса), исход "
                                "неизвестен. Проверьте кабинет DPGame — повторно бот НЕ покупает")
    elif state == "in_work":
        _poll(v, row, now)


def _tick_one(v, fp_order_id, now: int | None = None) -> None:
    try:
        with _LOCK:
            row = v.db.op_get(fp_order_id)
            if row is not None:
                _tick_row(v, row, int(time.time() if now is None else now))
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)


def tick(v, now: int | None = None) -> int:
    """Один проход по всем незавершённым операторским заказам. -> сколько заказов обработано."""
    db = getattr(v, "db", None)
    if db is None or getattr(v, "shop", None) is None:
        return 0
    rows = db.op_list_active()
    for r in rows:
        _tick_one(v, r["fp_order_id"], now)
    return len(rows)


def operator_loop(v) -> None:
    """Фоновый демон опроса. Останавливается при смене run_id (перезапуск вертекса)."""
    instance_id = getattr(v, "run_id", 0)
    _load_cfg()   # создать configs/operator.cfg с дефолтами, если его ещё нет
    logger.info(f"$CYANОператорские заказы DPGame: опрос каждые {int(_num('pollInterval'))} с.")
    time.sleep(20)
    while True:
        if getattr(v, "run_id", 0) != instance_id:
            return
        try:
            tick(v)
        except Exception:
            logger.debug("TRACEBACK", exc_info=True)
        time.sleep(max(5, int(_num("pollInterval"))))


def start(v) -> None:
    """POST_START: поднимает цикл опроса, если клиент магазина сконструирован ([Shop].enabled)."""
    if getattr(v, "shop", None) is None or getattr(v, "db", None) is None:
        return
    threading.Thread(target=operator_loop, args=(v,), daemon=True).start()


# ============================== автовыключение лотов ==============================
def refresh_operator_flag(v, row, position: dict) -> bool:
    """Синхронизирует shop_restock.operator с типом позиции магазина. -> актуальное значение."""
    is_op = str((position or {}).get("fulfillment_type") or "").lower() == "operator"
    if bool(row["operator"]) != is_op:
        v.db.set_shop_restock(row["lot_id"], operator=1 if is_op else 0)
        logger.info(f"Оператор: лот {row['lot_id']} теперь {'операторский' if is_op else 'обычный'} "
                    f"(позиция {row['position_id']})")
    return is_op


def _set_lot_active(v, lot_id, active: bool) -> bool | None:
    """Включает/выключает лот на FunPay под замком лота, с проверкой перечитыванием.
    -> True: состояние изменено; False: не вышло (повторим); None: лот уже был в нужном состоянии."""
    from Utils.shop_sync import _fields_complete
    db, acc = v.db, v.account
    if not db.acquire_lot_lock(lot_id, "restock", ttl=120):   # тот же поток, что и ресток
        return False
    try:
        lot = acc.get_lot_fields(int(lot_id))
        if lot is None or not _fields_complete(lot):
            return False
        if bool(lot.active) == active:
            return None
        lot.active = active
        acc.save_lot(lot)
        chk = acc.get_lot_fields(int(lot_id))
        return chk is not None and bool(chk.active) == active
    except Exception:
        logger.debug("TRACEBACK", exc_info=True)
        return False
    finally:
        db.release_lot_lock(lot_id, "restock")


def sync_operator_lots(v) -> tuple[int, int]:
    """Автовыключение операторских лотов: лот, который сейчас нельзя выполнить (позиция выключена или
    пропала в DPGame, не хватает баланса), выключается на FunPay, чтобы не копить пустые продажи, и
    включается обратно, когда причина ушла. Бот включает ТОЛЬКО то, что выключил сам (auto_off):
    лот, выключенный владельцем вручную, не трогает. -> (выключено, включено)."""
    from Utils.shop_sync import _position, _lot_ref
    db, shop = getattr(v, "db", None), getattr(v, "shop", None)
    if db is None or shop is None or getattr(v, "account", None) is None:
        return 0, 0
    rows = [r for r in db.list_shop_mapped() if r["operator"]]
    if not rows:
        return 0, 0
    try:
        balance = float(shop.get_me().get("balance") or 0) - _num("balanceReserve")
    except Exception as e:
        logger.warning(f"Оператор: баланс DPGame не получен ({e}) — автовыключение лотов пропущено")
        return 0, 0
    off, on = [], []
    for r in rows:
        lot_id, pid = r["lot_id"], r["position_id"]
        try:
            pos = _position(v, pid)
            price = float(pos.get("price") or 0)
        except ShopAPIError as e:
            if e.status != 404:
                continue                      # сеть/сбой магазина — не дёргаем лот туда-сюда
            pos, price = None, 0.0
        except Exception:
            continue
        if pos is None:
            reason = f"позиция {pid} не найдена в DPGame"
        elif pos.get("is_offline"):
            reason = f"позиция {pid} выключена оператором DPGame"
        elif price > 0 and balance < price:
            reason = f"не хватает баланса DPGame (нужно {price:g})"
        else:
            reason = None

        if reason and not r["auto_off"]:
            if db.is_lot_active(lot_id) is False:
                continue                      # уже выключен (вручную) — не наш, не трогаем
            res = _set_lot_active(v, lot_id, False)
            if res:
                db.set_shop_restock(lot_id, auto_off=1)
                off.append(f"• {_lot_ref(v, lot_id)} — {reason}")
        elif not reason and r["auto_off"]:
            res = _set_lot_active(v, lot_id, True)
            if res is not False:              # включили, либо владелец уже включил сам
                db.set_shop_restock(lot_id, auto_off=0)
                if res:
                    on.append(f"• {_lot_ref(v, lot_id)}")
    if off or on:
        parts = []
        if off:
            parts.append("🔴 Выключил лоты (выполнить сейчас нельзя):\n" + "\n".join(off))
        if on:
            parts.append("🟢 Включил обратно:\n" + "\n".join(on))
        _tg(v, "\n\n".join(parts))
    return len(off), len(on)
