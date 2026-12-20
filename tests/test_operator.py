# -*- coding: utf-8 -*-
"""
Тесты операторских лотов DPGame (Utils/operator_orders.py) на моках: сеть не трогается, деньги не
тратятся. Проверяется весь сценарий заказа: почта -> подтверждение -> покупка -> код -> скриншоты,
все ветки передачи менеджеру и автовыключение лотов.

Запуск: venv\\Scripts\\python.exe tests\\test_operator.py
"""
import os
import sys
import tempfile
import time
from types import SimpleNamespace as NS

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from Utils.db import Database
from Utils.shop_client import ShopAPIError
from Utils import operator_orders as op

FAILS = []
ME = 111            # id нашего аккаунта FunPay
BUYER_ID = 222
EMAIL = "ivan.petrov@gmail.com"

# Тесты не читают и не создают configs/operator.cfg: путь в несуществующую папку -> дефолты.
op.CFG_PATH = os.path.join(tempfile.gettempdir(), "vtx_no_such_dir", "operator.cfg")
op._spawn = lambda fn, *a: fn(*a)      # покупка после «да» — синхронно, без гонок в тестах


def check(name, cond):
    print(f"[{'OK ' if cond else '!! FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


def fresh_db(name):
    path = os.path.join(tempfile.gettempdir(), name)
    for s in ("", "-wal", "-shm"):
        if os.path.exists(path + s):
            os.remove(path + s)
    return Database(path)


class Shop:
    """Мок DPGame: операторские позиции, заказы с управляемым из теста статусом."""
    base_url = "https://shop.test"
    proxies = None

    def __init__(self, positions, balance=1000.0):
        self.positions = {int(k): dict(v) for k, v in positions.items()}
        self.balance = balance
        self.orders = {}
        self.purchases = []        # (position_id, fields)
        self.codes = []            # (order_id, code)
        self.purchase_error = None
        self.missing = set()
        self._n = 0

    def get_position(self, pid):
        pid = int(pid)
        if pid in self.missing or pid not in self.positions:
            raise ShopAPIError(404, "position_not_found", "no")
        return dict(self.positions[pid], id=pid)

    def get_me(self):
        return {"balance": str(self.balance)}

    def purchase_operator(self, pid, fields):
        self.purchases.append((int(pid), dict(fields)))
        if self.purchase_error is not None:
            raise self.purchase_error
        price = self.positions[int(pid)]["price"]
        self.balance -= price
        self._n += 1
        oid = f"DP-{self._n}"
        self.orders[oid] = {"order_id": oid, "status": "processing",
                            "fulfillment": {"task_id": f"T{self._n}", "status": "queued",
                                            "fields": dict(fields), "proofs": []}}
        return {"success": True, "order_id": oid, "purchase": {"id": self._n, "total_price": price},
                "fulfillment": dict(self.orders[oid]["fulfillment"])}

    def get_order(self, oid):
        if oid not in self.orders:
            raise ShopAPIError(404, "order_not_found", "no")
        o = self.orders[oid]
        return dict(o, fulfillment=dict(o["fulfillment"]), fulfillment_status=o["fulfillment"]["status"])

    def submit_code(self, oid, code):
        f = self.orders[oid]["fulfillment"]
        if f["status"] != "awaiting_code":
            raise ShopAPIError(400, "code_not_expected", "no")
        self.codes.append((oid, code))
        f["status"] = "code_submitted"
        return dict(f)

    # управление из теста
    def set(self, oid, status, **extra):
        self.orders[oid]["fulfillment"].update(status=status, **extra)


class Lot:
    def __init__(self, lot_id, active):
        self.lot_id = lot_id
        self.active = active
        self.fields = {"offer_id": str(lot_id), "csrf_token": "tok"}


class Account:
    id = ME

    def __init__(self, active=None):
        self.active = dict(active or {})   # lot_id -> bool
        self.saves = 0
        self.uploads = 0

    def get_chat_by_name(self, name, make_request=False):
        return NS(id=f"chat-{name}", name=name)

    def get_lot_fields(self, lot_id):
        return Lot(int(lot_id), self.active.get(int(lot_id), True))

    def save_lot(self, lot):
        self.saves += 1
        self.active[int(lot.lot_id)] = bool(lot.active)

    def upload_image(self, image):
        self.uploads += 1
        return 9000 + self.uploads


class TG:
    def __init__(self):
        self.sent = []

    def send_notification(self, text, notification_type=None, **kw):
        self.sent.append((notification_type, text))


class V:
    def __init__(self, db, shop, account=None):
        self.db, self.shop = db, shop
        self.account = account or Account()
        self.telegram = TG()
        self.out = []              # (chat_id, text) — что ушло покупателю

    def send_message(self, chat_id, text, chat_name=None, *a, **kw):
        self.out.append((chat_id, text))
        return [object()]

    def said(self, needle):
        return sum(1 for _, t in self.out if needle in t)

    def alerts(self, needle=""):
        from tg_bot.utils import NotificationTypes
        return sum(1 for nt, t in self.telegram.sent if nt == NotificationTypes.critical and needle in t)


OP_POS = {"name": "Brawl Stars 170 гемов", "price": 100.0, "fulfillment_type": "operator",
          "required_fields": [{"key": "account_email", "type": "email", "label_ru": "Почта", "label_en": "Email"}]}
TITLE = "Brawl Stars 170 гемов, донат на аккаунт"
LOT, POS = 5001, 77


def setup(name, positions=None, balance=1000.0, product_price="100"):
    db = fresh_db(name)
    db.upsert_lots([(LOT, 1, 0, TITLE), (5002, 1, 0, "Обычный лот с ключами")])
    db.set_shop_restock(LOT, position_id=POS, operator=1)
    db.set_shop_restock(5002, position_id=67)
    if product_price is not None:
        db.add_dumping_lot(LOT)
        db.set_dumping_field(LOT, "product_price", product_price)
    shop = Shop(positions or {POS: OP_POS, 67: {"name": "Ключ", "price": 1.0, "fulfillment_type": "auto"}},
                balance=balance)
    return db, shop, V(db, shop)


def new_order(v, oid="ORD1", description=TITLE, buyer="vasya", amount=1):
    op.on_new_order(v, NS(order=NS(id=oid, description=description, buyer_username=buyer, amount=amount,
                                   price=150.0)))


def buyer_says(v, text, buyer="vasya", author_id=BUYER_ID, by_bot=False, badge=None):
    op.on_new_message(v, NS(message=NS(text=text, chat_id=f"chat-{buyer}", chat_name=buyer, author=buyer,
                                       author_id=author_id, by_bot=by_bot, badge=badge)))


def to_in_work(v, oid="ORD1"):
    new_order(v, oid)
    buyer_says(v, f"моя почта {EMAIL}")
    buyer_says(v, "Да")


class Resp:
    def __init__(self, data):
        self.raw = NS(read=lambda n, decode_content=True: data)

    def raise_for_status(self):
        pass


def test_parsers():
    print("\n=== разбор сообщений покупателя ===")
    check("почта из текста с приветствием (пример владельца)",
          op.find_emails("Привет\nДа момент\nВот моя почта: Ivan.Petrov@Gmail.com") == [EMAIL])
    check("почта в конце предложения с точкой", op.find_emails("почта test_1+a@mail.ru.") == ["test_1+a@mail.ru"])
    check("два адреса -> оба, без повторов", op.find_emails("a@b.ru, A@B.RU или c@d.com") == ["a@b.ru", "c@d.com"])
    for bad in ("почта@почта", "ivan@gmail,com", "ivan @ gmail.com", "ivan собака gmail.com", "ivan@gmail"):
        check(f"«{bad}» -> не почта, но похоже на попытку",
              op.find_emails(bad) == [] and op.looks_like_email_attempt(bad))
    check("«Привет» / «Да момент» — не почта и не попытка",
          not op.looks_like_email_attempt("Привет") and not op.looks_like_email_attempt("Да момент"))
    for yes in ("Да", "да.", "ДА!", "дааа", "Да, верно", "ага", "верно", "всё верно", "+", "yes", "ок", "окей"):
        check(f"«{yes}» -> да", op.is_yes(yes) and not op.is_no(yes))
    for no in ("нет", "Нет, не та", "неверно", "не верно", "no", "-"):
        check(f"«{no}» -> нет", op.is_no(no) and not op.is_yes(no))
    for other in ("давай", "дайте минуту", "а сколько ждать?", "окно", ""):
        check(f"«{other}» -> ни да, ни нет", not op.is_yes(other) and not op.is_no(other))
    check("код: «123456»", op.find_code("123456") == "123456")
    check("код: «код 123 456»", op.find_code("вот код 123 456") == "123456")
    check("код: «123-456.»", op.find_code("123-456.") == "123456")
    check("код: из двух чисел берём шестизначное", op.find_code("заказ 2024, код 654321") == "654321")
    check("код: телефон (11 цифр) — не код", op.find_code("мой номер 89991234567") is None)
    check("код: нет цифр", op.find_code("сейчас пришлю") is None)


def test_happy_path():
    print("\n=== полный сценарий: почта -> да -> покупка -> код -> скриншоты ===")
    db, shop, v = setup("vtx_op_happy.db")
    t0 = int(time.time())
    new_order(v)
    row = db.op_get("ORD1")
    check("заказ заведён: ждём почту", row is not None and row["state"] == "await_email"
          and row["lot_id"] == LOT and row["position_id"] == POS)
    check("покупателю ушла просьба прислать почту", v.said("пришлите почту") == 1)
    new_order(v)
    check("повтор события заказа не дублирует", v.said("пришлите почту") == 1 and len(db.op_list_active()) == 1)

    buyer_says(v, "Привет")
    buyer_says(v, "Да момент")
    check("на «Привет» / «Да момент» бот сразу не отвечает", len(v.out) == 1 and not shop.purchases)
    op.tick(v, now=t0 + 30)
    check("пауза ещё не вышла — подсказки нет", v.said("Не вижу почту") == 0)
    op.tick(v, now=t0 + 70)
    op.tick(v, now=t0 + 100)
    check("после минуты тишины — ОДНА подсказка «не вижу почту»", v.said("Не вижу почту") == 1)

    buyer_says(v, "Вот моя почта: Ivan.Petrov@Gmail.com")
    row = db.op_get("ORD1")
    check("почта распознана, ждём подтверждения", row["state"] == "await_confirm" and row["email"] == EMAIL)
    check("вопрос «Ваша почта: …, верно?»", v.said(f"Ваша почта: {EMAIL}, верно?") == 1)
    check("до «да» покупки нет", not shop.purchases)

    buyer_says(v, "Да")
    row = db.op_get("ORD1")
    check("после «да» — одна покупка с почтой покупателя",
          shop.purchases == [(POS, {"account_email": EMAIL})])
    check("заказ в работе, номер DPGame и закупка записаны",
          row["state"] == "in_work" and row["dp_order_id"] == "DP-1" and row["unit_cost"] == 100.0)
    check("покупателю: заказ принят", v.said("передан в работу") == 1)

    n_out = len(v.out)
    op.tick(v, now=t0 + 200)
    check("оператор ещё не запросил код — покупателю ничего", len(v.out) == n_out)
    buyer_says(v, "123456")
    check("код до запроса оператора в DPGame не уходит", shop.codes == [])

    shop.set("DP-1", "awaiting_code", code_requested_at="2026-12-20T10:00:00Z")
    op.tick(v, now=t0 + 260)
    op.tick(v, now=t0 + 290)
    check("оператор запросил код -> ОДНА просьба покупателю", v.said("отправлен код для входа") == 1)
    op.tick(v, now=t0 + 260 + 310)
    op.tick(v, now=t0 + 260 + 340)
    check("через 5 минут — одно напоминание про код", v.said("жду код из письма") == 1)
    op.tick(v, now=t0 + 260 + 1210)
    check("через 20 минут — второе напоминание", v.said("жду код из письма") == 2)
    op.tick(v, now=t0 + 260 + 3000)
    check("больше напоминаний нет", v.said("жду код из письма") == 2)

    buyer_says(v, "сейчас")
    check("сообщение без цифр — код не отправлен", shop.codes == [])
    buyer_says(v, "вот код 123 456")
    check("код передан оператору без пробелов", shop.codes == [("DP-1", "123456")])
    check("покупателю: код передан", v.said("передал оператору") == 1)
    buyer_says(v, "123456")
    check("повторный код, когда его уже не ждут, не уходит", len(shop.codes) == 1)

    shop.set("DP-1", "completed", proofs=["https://shop.test/p/1.png", "/p/2.png"])
    fetched = []
    op.requests.get = lambda url, **kw: (fetched.append(url), Resp(b"PNGDATA"))[1]
    op.tick(v, now=t0 + 4000)
    row = db.op_get("ORD1")
    check("заказ выполнен", row["state"] == "done" and row["done_units"] == 1)
    check("оба скриншота скачаны (относительная ссылка дополнена адресом магазина)",
          fetched == ["https://shop.test/p/1.png", "https://shop.test/p/2.png"])
    check("скриншоты загружены на FunPay и отправлены картинками",
          v.account.uploads == 2 and v.said("$photo=") == 2)
    check("покупателю: выполнено, просьба подтвердить", v.said("подтвердите выполнение") == 1)
    check("владельцу: уведомление о выполнении с закупкой",
          any("выполнен оператором" in t and "закупка 100" in t for _, t in v.telegram.sent))
    check("критических алертов не было", v.alerts() == 0)
    n_out, n_buy = len(v.out), len(shop.purchases)
    buyer_says(v, "спасибо, да")
    op.tick(v, now=t0 + 9000)
    check("после выполнения бот молчит и ничего не покупает",
          len(v.out) == n_out and len(shop.purchases) == n_buy and op.tick(v) == 0)

    # скачать скриншот не удалось: ссылку покупателю НЕ шлём (FunPay блокирует за сторонние ссылки)
    db, shop, v = setup("vtx_op_happy2.db")
    to_in_work(v)
    shop.set("DP-1", "completed", proofs=["https://shop.test/p/1.png"])

    def boom(url, **kw):
        raise OSError("no network")
    op.requests.get = boom
    op.tick(v)
    check("скачать скриншот не вышло -> ссылка покупателю НЕ уходит, заказ всё равно выполнен",
          v.said("shop.test") == 0 and v.said("http") == 0 and db.op_get("ORD1")["state"] == "done"
          and v.said("подтвердите выполнение") == 1)
    check("ссылка на скриншот ушла владельцу в Telegram",
          sum("https://shop.test/p/1.png" in t and "вручную" in t for _, t in v.telegram.sent) == 1)

    db, shop, v = setup("vtx_op_happy3.db")
    to_in_work(v)
    shop.set("DP-1", "completed", proofs=["https://shop.test/p/1.png", "https://shop.test/p/2.png"])
    op.requests.get = lambda url, **kw: Resp(b"PNG")
    real_upload, calls = v.account.upload_image, []

    def flaky(image):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("FunPay upload failed")
        return real_upload(image)
    v.account.upload_image = flaky
    op.tick(v)
    check("один скриншот загрузился, второй нет -> покупателю одна картинка и ни одной ссылки",
          v.said("$photo=") == 1 and v.said("http") == 0)
    check("владельцу — ссылка только на незагруженный скриншот",
          any("p/2.png" in t and "p/1.png" not in t for _, t in v.telegram.sent))


def test_email_dialog():
    print("\n=== диалог о почте: ошибки, замена, «нет», напоминания ===")
    db, shop, v = setup("vtx_op_email.db")
    t0 = int(time.time())
    new_order(v)
    buyer_says(v, "ivan@gmail,com")
    op.tick(v, now=t0 + 70)
    check("адрес с ошибкой -> подсказка «похоже на почту, но ошибка»",
          v.said("в адресе ошибка") == 1 and v.said("Не вижу почту") == 0)
    buyer_says(v, "a@b.ru и c@d.com")
    check("два адреса -> просим один, состояние прежнее",
          v.said("несколько адресов") == 1 and db.op_get("ORD1")["state"] == "await_email")
    buyer_says(v, "old@mail.ru")
    buyer_says(v, "ой, нет, вот: new@mail.ru")
    check("другой адрес вместо «да» -> замена и новый вопрос",
          db.op_get("ORD1")["email"] == "new@mail.ru" and v.said("Ваша почта: new@mail.ru") == 1
          and not shop.purchases)
    buyer_says(v, "а сколько ждать?")
    check("посторонний вопрос на этапе подтверждения — покупки нет", not shop.purchases
          and db.op_get("ORD1")["state"] == "await_confirm")
    buyer_says(v, "нет")
    check("«нет» -> снова ждём почту, адрес сброшен",
          db.op_get("ORD1")["state"] == "await_email" and db.op_get("ORD1")["email"] is None)
    buyer_says(v, EMAIL)
    ts = int(db.op_get("ORD1")["state_ts"])
    op.tick(v, now=ts + 610)
    op.tick(v, now=ts + 900)
    check("не подтвердил за 10 минут -> одно напоминание про «да»", v.said("Жду подтверждения") == 1)
    buyer_says(v, "+")
    check("«+» принимается как «да»", len(shop.purchases) == 1 and db.op_get("ORD1")["state"] == "in_work")

    # покупатель оплатил и молчит
    db, shop, v = setup("vtx_op_silent.db")
    new_order(v)
    ts = int(db.op_get("ORD1")["state_ts"])
    op.tick(v, now=ts + 300)
    check("молчит 5 минут — напоминаний нет", v.said("Напоминаю") == 0)
    op.tick(v, now=ts + 610)
    op.tick(v, now=ts + 700)
    check("молчит 10 минут — одно напоминание", v.said("Напоминаю") == 1 and not v.telegram.sent)
    op.tick(v, now=ts + 3610)
    op.tick(v, now=ts + 9000)
    check("молчит час — второе напоминание и уведомление владельцу, дальше тишина",
          v.said("Напоминаю") == 2 and sum("не прислал почту" in t for _, t in v.telegram.sent) == 1)
    check("заказ остаётся открытым: пришлёт почту — продолжим", db.op_get("ORD1")["state"] == "await_email")
    buyer_says(v, EMAIL)
    buyer_says(v, "да")
    check("почта после напоминаний — заказ выполняется", db.op_get("ORD1")["state"] == "in_work")


def test_filters():
    print("\n=== чьи сообщения и какие заказы бот обрабатывает ===")
    db, shop, v = setup("vtx_op_filters.db")
    new_order(v, "ORDX", description="Обычный лот с ключами")
    check("заказ на обычный лот — не операторский", db.op_get("ORDX") is None and not v.out)
    new_order(v, "ORDY", description="Что-то совсем другое")
    check("заказ на неизвестный лот — не трогаем", db.op_get("ORDY") is None)
    buyer_says(v, EMAIL)
    check("сообщение в чате без операторского заказа — игнор", not v.out)

    new_order(v)
    n = len(v.out)
    buyer_says(v, EMAIL, author_id=ME)
    buyer_says(v, EMAIL, author_id=ME, by_bot=True)
    buyer_says(v, EMAIL, author_id=0)
    buyer_says(v, EMAIL, badge="поддержка")
    check("наши, системные и сообщения поддержки не считаются ответом покупателя",
          len(v.out) == n and db.op_get("ORD1")["state"] == "await_email")
    buyer_says(v, EMAIL, buyer="petya")
    check("сообщение из чужого чата не относится к заказу", db.op_get("ORD1")["state"] == "await_email")
    op.on_new_message(v, NS(message=NS(text=None, chat_id="chat-vasya", chat_name="vasya", author="vasya",
                                       author_id=BUYER_ID, by_bot=False, badge=None)))
    check("картинка без текста не ломает обработку", db.op_get("ORD1")["state"] == "await_email")

    # лот создан только что: в реестре его ещё нет, заказ опознаётся после обновления реестра
    db = fresh_db("vtx_op_newlot.db")
    db.upsert_lots([(5002, 1, 0, "Обычный лот с ключами")])
    db.set_shop_restock(LOT, position_id=POS, operator=1)
    v = V(db, Shop({POS: OP_POS}))
    fp_title = "💎 30 ГЕМОВ 💎🎮 Начисление при входе 🔐 Через Supercell ID 🌍 (179RUB, 1.99$, 1190 KZT)"
    v.updates = 0

    def update_lots():
        v.updates += 1
        v.tg_profile = NS(get_lots=lambda: [NS(id=LOT, title=fp_title, subcategory=None),
                                            NS(id=5002, title="Обычный лот с ключами", subcategory=None)])
        return True
    v.update_lots_and_categories = update_lots
    op._registry_retry_ts = 0.0
    new_order(v, description=fp_title + ", 30 гемов, С заходом в игру (Supercell ID)")
    check("лота нет в реестре -> лоты перечитаны с FunPay, заказ опознан как операторский",
          v.updates == 1 and db.op_get("ORD1") is not None and v.said("пришлите почту") == 1)
    new_order(v, "ORDZ", description="Совсем неизвестный товар")
    check("неопознанные заказы подряд не дёргают FunPay чаще раза в минуту",
          v.updates == 1 and db.op_get("ORDZ") is None)

    # неоднозначный лот
    db = fresh_db("vtx_op_ambig.db")
    db.upsert_lots([(LOT, 1, 0, "Донат гемы"), (5003, 1, 0, "Донат гемы")])
    db.set_shop_restock(LOT, position_id=POS, operator=1)
    v = V(db, Shop({POS: OP_POS}))
    new_order(v, description="Донат гемы")
    check("одинаковые названия лотов: заказ не ведём, владельцу критический алерт",
          db.op_get("ORD1") is None and v.alerts("не смог однозначно определить лот") == 1 and not v.out)

    # магазин выключен
    db, shop, v = setup("vtx_op_noshop.db")
    v.shop = None
    new_order(v)
    check("магазин выключен -> операторские заказы не заводятся", db.op_get("ORD1") is None and op.tick(v) == 0)


def test_code_and_cancel():
    print("\n=== код не подошёл, отмена, таймаут ===")
    db, shop, v = setup("vtx_op_code.db")
    to_in_work(v)
    shop.set("DP-1", "awaiting_code", code_requested_at="T1")
    op.tick(v)
    buyer_says(v, "111111")
    shop.set("DP-1", "awaiting_code", code_requested_at="T2", previous_code_rejected=True)
    op.tick(v)
    op.tick(v)
    check("код не подошёл -> одна просьба прислать НОВЫЙ код",
          v.said("Код не подошёл") == 1 and v.said("отправлен код для входа") == 1)
    buyer_says(v, "222222")
    check("второй код передан", shop.codes == [("DP-1", "111111"), ("DP-1", "222222")])

    shop.set("DP-1", "cancelled", cancel_reason="аккаунт не найден", cancelled_by_timeout=False)
    op.tick(v)
    row = db.op_get("ORD1")
    check("отмена оператором -> заказ у менеджера, причина сохранена",
          row["state"] == "manager" and "аккаунт не найден" in row["note"])
    check("покупателю: передано менеджеру", v.said("передан менеджеру") == 1)
    check("владельцу: критический алерт с причиной и почтой",
          v.alerts("аккаунт не найден") == 1 and v.alerts(EMAIL) == 1 and v.alerts("ничего не возвращает") == 1)
    n_out, n_tg = len(v.out), len(v.telegram.sent)
    buyer_says(v, "333333")
    op.tick(v)
    check("после передачи менеджеру бот в заказ не вмешивается",
          len(v.out) == n_out and len(v.telegram.sent) == n_tg and len(shop.codes) == 2
          and len(shop.purchases) == 1)

    db, shop, v = setup("vtx_op_timeout.db")
    to_in_work(v)
    shop.set("DP-1", "cancelled", cancel_reason=None, cancelled_by_timeout=True)
    op.tick(v)
    check("отмена по таймауту -> менеджеру с пометкой про таймаут и возврат на баланс DPGame",
          db.op_get("ORD1")["state"] == "manager" and v.alerts("по таймауту") == 1
          and v.alerts("возвращены на баланс DPGame") == 1)

    db, shop, v = setup("vtx_op_codefail.db")
    to_in_work(v)
    shop.set("DP-1", "awaiting_code", code_requested_at="T1")
    op.tick(v)

    def net_fail(oid, code):
        raise ShopAPIError(None, "network_error", "timeout")
    shop.submit_code = net_fail
    buyer_says(v, "444444")
    check("код не передался из-за сети -> алерт владельцу, сам код в алерте не светится",
          v.alerts("передать его в DPGame не удалось") == 1 and v.alerts("444444") == 0
          and db.op_get("ORD1")["state"] == "in_work")


def test_purchase_guards():
    print("\n=== защита при покупке: цена, баланс, сбои, двойное списание ===")
    db, shop, v = setup("vtx_op_price.db", positions={POS: dict(OP_POS, price=120.0)})
    to_in_work(v)
    check("магазин подорожал на 20 % против себестоимости лота -> не покупаем, менеджеру",
          not shop.purchases and db.op_get("ORD1")["state"] == "manager" and v.alerts("подорожала") == 1)

    db, shop, v = setup("vtx_op_price2.db", positions={POS: dict(OP_POS, price=102.0)})
    to_in_work(v)
    check("подорожание в пределах допуска 3 % — покупаем", len(shop.purchases) == 1)

    db, shop, v = setup("vtx_op_price3.db", product_price=None)
    to_in_work(v)
    check("себестоимость лота неизвестна — проверка цены не мешает покупке", len(shop.purchases) == 1)

    db, shop, v = setup("vtx_op_balance.db", balance=50.0)
    to_in_work(v)
    row = db.op_get("ORD1")
    check("не хватает баланса -> покупки нет, заказ ждёт, покупателю сказано «принято»",
          not shop.purchases and row["state"] == "buying" and v.said("передан в работу") == 1)
    check("владельцу: критический алерт про баланс", v.alerts("Не хватает баланса DPGame") == 1)
    op.tick(v, now=int(row["state_ts"]) + 60)
    check("повторный проход — алерт не дублируется, покупки нет",
          v.alerts("Не хватает баланса DPGame") == 1 and not shop.purchases)
    shop.balance = 500.0
    op.tick(v, now=int(row["state_ts"]) + 120)
    check("баланс пополнен -> куплено само", len(shop.purchases) == 1 and db.op_get("ORD1")["state"] == "in_work")

    db, shop, v = setup("vtx_op_balance2.db", balance=50.0)
    to_in_work(v)
    op.tick(v, now=int(db.op_get("ORD1")["state_ts"]) + op.BUYING_TIMEOUT + 5)
    check("баланса нет полчаса -> менеджеру", db.op_get("ORD1")["state"] == "manager" and not shop.purchases
          and v.said("передан менеджеру") == 1)

    db, shop, v = setup("vtx_op_offline.db", positions={POS: dict(OP_POS, is_offline=True)})
    to_in_work(v)
    check("позиция выключена оператором -> покупки нет, заказ ждёт", not shop.purchases
          and db.op_get("ORD1")["state"] == "buying")
    shop.positions[POS]["is_offline"] = False
    op.tick(v)
    check("позицию включили -> куплено", len(shop.purchases) == 1)

    db, shop, v = setup("vtx_op_netfail.db")
    shop.purchase_error = ShopAPIError(None, "network_error", "timeout")
    to_in_work(v)
    check("сетевой сбой на покупке -> исход неизвестен, менеджеру",
          db.op_get("ORD1")["state"] == "manager" and v.alerts("исход неизвестен") == 1)
    shop.purchase_error = None
    op.tick(v)
    buyer_says(v, "да")
    check("после неясного исхода бот НЕ покупает повторно", len(shop.purchases) == 1)

    db, shop, v = setup("vtx_op_5xx.db")
    shop.purchase_error = ShopAPIError(502, None, "bad gateway")
    to_in_work(v)
    check("5xx на покупке -> тоже неясный исход, менеджеру, без повтора",
          db.op_get("ORD1")["state"] == "manager" and len(shop.purchases) == 1)

    db, shop, v = setup("vtx_op_400.db")
    shop.purchase_error = ShopAPIError(400, "invalid_fields", "bad email")
    to_in_work(v)
    check("магазин отказал (400) -> менеджеру с текстом отказа",
          db.op_get("ORD1")["state"] == "manager" and v.alerts("invalid_fields") == 1)

    db, shop, v = setup("vtx_op_403.db")
    shop.purchase_error = ShopAPIError(403, "insufficient_balance", "no money")
    to_in_work(v)
    check("магазин ответил «нет баланса» на самой покупке -> заказ ждёт, а не теряется",
          db.op_get("ORD1")["state"] == "buying" and v.alerts("Не хватает баланса DPGame") == 1)

    db, shop, v = setup("vtx_op_stale.db")
    new_order(v)
    db.op_update("ORD1", state="purchasing", email=EMAIL, state_ts=int(time.time()) - 500)
    op.tick(v)
    check("покупка оборвалась посреди запроса (рестарт) -> менеджеру, повторной покупки нет",
          db.op_get("ORD1")["state"] == "manager" and not shop.purchases and v.alerts("оборвалась") == 1)

    db, shop, v = setup("vtx_op_field.db", positions={POS: dict(OP_POS, required_fields=[
        {"key": "account_email", "type": "email", "label_ru": "Почта", "label_en": "Email"},
        {"key": "player_tag", "type": "text", "label_ru": "Тег игрока", "label_en": "Tag"}])})
    to_in_work(v)
    check("позиция требует поле, которого бот не знает -> не покупаем, менеджеру",
          not shop.purchases and v.alerts("Тег игрока") == 1)

    db, shop, v = setup("vtx_op_gone.db")
    new_order(v)
    buyer_says(v, EMAIL)
    shop.missing.add(POS)
    buyer_says(v, "да")
    check("позиция пропала из магазина -> менеджеру", db.op_get("ORD1")["state"] == "manager"
          and not shop.purchases)


def test_refund_and_amount():
    print("\n=== возврат на FunPay и заказ на несколько штук ===")
    refunded = NS(order=NS(id="ORD1", status=NS(name="REFUNDED")))
    db, shop, v = setup("vtx_op_refund.db")
    new_order(v)
    buyer_says(v, EMAIL)
    op.on_order_status_changed(v, refunded)
    buyer_says(v, "да")
    op.tick(v)
    check("возврат на FunPay до покупки -> заказ закрыт, «да» после него ничего не покупает",
          db.op_get("ORD1")["state"] == "closed" and not shop.purchases and v.alerts() == 0)

    db, shop, v = setup("vtx_op_refund2.db")
    to_in_work(v)
    op.on_order_status_changed(v, refunded)
    check("возврат на FunPay, когда DPGame уже оплачен -> критический алерт владельцу",
          db.op_get("ORD1")["state"] == "manager" and v.alerts("возврат на FunPay") == 1)
    op.on_order_status_changed(v, NS(order=NS(id="ORD1", status=NS(name="CLOSED"))))
    op.on_order_status_changed(v, NS(order=NS(id="NOPE", status=NS(name="REFUNDED"))))
    check("прочие смены статуса и чужие заказы не мешают", db.op_get("ORD1")["state"] == "manager")

    db, shop, v = setup("vtx_op_amount.db")
    op.requests.get = lambda url, **kw: Resp(b"PNG")
    new_order(v, amount=2)
    buyer_says(v, EMAIL)
    buyer_says(v, "да")
    check("2 штуки: сначала покупается одна", len(shop.purchases) == 1)
    shop.set("DP-1", "completed", proofs=["https://shop.test/p/1.png"])
    op.tick(v)
    row = db.op_get("ORD1")
    check("первая выполнена -> заказ НЕ закрыт, покупателю «выполнено 1 из 2»",
          row["state"] == "buying" and row["done_units"] == 1 and v.said("Выполнено 1 из 2") == 1
          and v.said("подтвердите выполнение") == 0)
    op.tick(v)
    check("вторая покупается на ту же почту без повторного вопроса",
          shop.purchases == [(POS, {"account_email": EMAIL})] * 2 and v.said("Ваша почта") == 1
          and db.op_get("ORD1")["dp_order_id"] == "DP-2")
    shop.set("DP-2", "awaiting_code", code_requested_at="T9")
    op.tick(v)
    buyer_says(v, "555555")
    check("код для второй штуки уходит во второй заказ DPGame", shop.codes == [("DP-2", "555555")])
    shop.set("DP-2", "completed", proofs=[])
    op.tick(v)
    check("обе выполнены -> заказ закрыт, просьба подтвердить",
          db.op_get("ORD1")["state"] == "done" and db.op_get("ORD1")["done_units"] == 2
          and v.said("подтвердите выполнение") == 1)

    # два заказа одного покупателя: сообщения идут в самый старый незавершённый
    db, shop, v = setup("vtx_op_two.db")
    new_order(v, "ORD1")
    time.sleep(1.1)
    new_order(v, "ORD2")
    buyer_says(v, EMAIL)
    buyer_says(v, "да")
    check("два заказа в одном чате: почта и «да» относятся к первому",
          db.op_get("ORD1")["state"] == "in_work" and db.op_get("ORD2")["state"] == "await_email")


def test_auto_off():
    print("\n=== автовыключение лотов ===")
    from Utils import shop_sync

    def fresh(name, **kw):
        db, shop, v = setup(name, **kw)
        shop_sync._reset_position_cache(v)
        return db, shop, v

    db, shop, v = fresh("vtx_op_off1.db")
    check("всё доступно — лоты не трогаем", op.sync_operator_lots(v) == (0, 0) and v.account.saves == 0)

    shop.positions[POS]["is_offline"] = True
    shop_sync._reset_position_cache(v)
    check("позиция выключена оператором -> лот выключен на FunPay",
          op.sync_operator_lots(v) == (1, 0) and v.account.active[LOT] is False
          and db.get_shop_restock(LOT)["auto_off"] == 1)
    check("владельцу: уведомление с причиной", any("Выключил лоты" in t and "выключена оператором" in t
                                                    for _, t in v.telegram.sent))
    saves = v.account.saves
    shop_sync._reset_position_cache(v)
    check("повторный проход — лот уже выключен, лишних запросов и уведомлений нет",
          op.sync_operator_lots(v) == (0, 0) and v.account.saves == saves and len(v.telegram.sent) == 1)
    shop.positions[POS]["is_offline"] = False
    shop_sync._reset_position_cache(v)
    check("позицию включили -> лот включён обратно, отметка снята",
          op.sync_operator_lots(v) == (0, 1) and v.account.active[LOT] is True
          and db.get_shop_restock(LOT)["auto_off"] == 0)
    check("владельцу: уведомление о включении", any("Включил обратно" in t for _, t in v.telegram.sent))

    db, shop, v = fresh("vtx_op_off2.db", balance=50.0)
    check("не хватает баланса на одну покупку -> лот выключен",
          op.sync_operator_lots(v) == (1, 0) and v.account.active[LOT] is False)
    shop.balance = 500.0
    shop_sync._reset_position_cache(v)
    check("баланс пополнен -> лот включён", op.sync_operator_lots(v) == (0, 1) and v.account.active[LOT] is True)

    db, shop, v = fresh("vtx_op_off3.db")
    shop.missing.add(POS)
    check("позиция пропала из магазина -> лот выключен", op.sync_operator_lots(v) == (1, 0))

    # лот выключен владельцем вручную: бот его не «присваивает» и потом не включает
    db, shop, v = fresh("vtx_op_off4.db")
    db.upsert_lots([(5002, 1, 0, "Обычный лот с ключами")])       # LOT пропал из профиля -> active=0 в реестре
    v.account.active[LOT] = False
    shop.positions[POS]["is_offline"] = True
    shop_sync._reset_position_cache(v)
    check("лот уже выключен вручную -> бот не трогает и не помечает своим",
          op.sync_operator_lots(v) == (0, 0) and db.get_shop_restock(LOT)["auto_off"] == 0
          and v.account.saves == 0)
    shop.positions[POS]["is_offline"] = False
    shop_sync._reset_position_cache(v)
    check("причина ушла -> выключенный вручную лот остаётся выключенным",
          op.sync_operator_lots(v) == (0, 0) and v.account.active[LOT] is False)

    # реестр ещё считает лот активным, а на FunPay он уже выключен вручную
    db, shop, v = fresh("vtx_op_off5.db")
    v.account.active[LOT] = False
    shop.positions[POS]["is_offline"] = True
    shop_sync._reset_position_cache(v)
    check("реестр отстал: на FunPay лот уже выключен -> не помечаем своим",
          op.sync_operator_lots(v) == (0, 0) and db.get_shop_restock(LOT)["auto_off"] == 0)

    # владелец сам включил лот, который выключал бот
    db, shop, v = fresh("vtx_op_off6.db")
    db.set_shop_restock(LOT, auto_off=1)
    v.account.active[LOT] = True
    check("владелец включил сам -> отметка снята без лишнего сохранения и уведомления",
          op.sync_operator_lots(v) == (0, 0) and db.get_shop_restock(LOT)["auto_off"] == 0
          and v.account.saves == 0 and not v.telegram.sent)

    # сбой магазина — лоты не дёргаем
    db, shop, v = fresh("vtx_op_off7.db")
    shop.get_me = lambda: (_ for _ in ()).throw(ShopAPIError(None, "network_error", "x"))
    check("баланс не получен -> ничего не выключаем", op.sync_operator_lots(v) == (0, 0) and v.account.saves == 0)

    db, shop, v = fresh("vtx_op_off8.db")
    check("обычные (не операторские) лоты автовыключение не затрагивает",
          db.get_shop_restock(5002)["auto_off"] == 0 and op.sync_operator_lots(v) == (0, 0))


def test_panel_and_restock():
    print("\n=== панель и ресток ===")
    from tg_bot import shop_cp
    from Utils import shop_sync
    db, shop, v = setup("vtx_op_panel.db")
    db.set_shop_restock(6000, position_id=67, restock_enabled=1, min_stock=2, buy_restock=3)
    ok, text = shop_cp.bind_position(v, 6000, str(POS))
    row = db.get_shop_restock(6000)
    check("привязка операторской позиции: флаг выставлен, ресток выключен, понятный ответ",
          ok and row["operator"] == 1 and row["restock_enabled"] == 0 and "операторской" in text)
    check("ресток на операторском лоте включить нельзя", shop_cp.can_enable_restock(row)[0] is False)
    panel = shop_cp.format_shop_panel_text(v, 6000)
    check("панель: пометка «Операторская позиция», настроек рестока нет",
          "Операторская позиция" in panel and "Докупать за раз" not in panel)
    db.set_shop_restock(6000, auto_off=1)
    check("панель: видно, что лот выключен ботом", "выключен ботом" in shop_cp.format_shop_panel_text(v, 6000))
    ok, text = shop_cp.set_recipe(v, 6000, f"{POS}x1 + 67x1")
    check("операторскую позицию нельзя добавить в комбо-лот", ok is False and "операторская" in text)
    ok, _ = shop_cp.set_recipe(v, 6000, "67")
    check("перепривязка на обычную позицию снимает операторский флаг",
          ok and db.get_shop_restock(6000)["operator"] == 0)
    ok, _ = shop_cp.set_recipe(v, 6000, str(POS))
    check("состав из одной операторской позиции = обычная привязка операторского лота",
          ok and db.get_shop_restock(6000)["operator"] == 1 and db.get_shop_restock(6000)["recipe"] is None)

    # ресток операторские лоты не покупает, даже если тумблер остался включённым в старой строке
    db.set_shop_restock(LOT, restock_enabled=1, min_stock=2, buy_restock=3)
    shop.purchase = lambda *a, **k: (_ for _ in ()).throw(AssertionError("ресток не должен покупать"))
    v.account.get_lot_fields = lambda lot_id: (_ for _ in ()).throw(AssertionError("ресток не должен читать лот"))
    check("ресток пропускает операторский лот", shop_sync._restock_one(v, db.get_shop_restock(LOT)) == (False, False))

    # синк цены держит флаг актуальным
    db, shop, v = setup("vtx_op_flag.db")
    db.set_shop_restock(LOT, operator=0)
    shop_sync.sync_prices(v)
    check("синк цены: позиция оказалась операторской -> флаг выставлен, себестоимость записана",
          db.get_shop_restock(LOT)["operator"] == 1 and float(db.get_dumping_lot(LOT)["product_price"]) == 100.0)
    shop.positions[POS]["fulfillment_type"] = "auto"
    shop_sync.sync_prices(v)
    check("синк цены: позиция стала обычной -> флаг снят", db.get_shop_restock(LOT)["operator"] == 0)


def test_texts():
    print("\n=== тексты и настройки ===")
    check("перенос строки в тексте", "\n" in op._text("confirm_email", email="a@b.ru"))
    check("подстановка почты", "a@b.ru" in op._text("need_code", email="a@b.ru"))
    check("неизвестный ключ -> пусто (сообщение не шлём)", op._text("no_such_key") == "")
    check("расписание напоминаний из строки", op._schedule("emailReminders") == [600, 3600])

    d = os.path.join(tempfile.gettempdir(), "vtx_op_cfgdir")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "operator.cfg")
    if os.path.exists(path):
        os.remove(path)
    old = op.CFG_PATH
    try:
        op.CFG_PATH, op._cfg_cache = path, None
        op._load_cfg()
        check("файл настроек создаётся сам с текстами по умолчанию",
              os.path.exists(path) and "ask_email" in open(path, encoding="utf-8").read())
        with open(path, "w", encoding="utf-8") as f:
            f.write("[Settings]\nemailReminders = 60\n[Texts]\nask_email =\ndone = Готово, {broken\n")
        os.utime(path, (time.time() + 5, time.time() + 5))
        check("правка файла подхватывается без перезапуска", op._schedule("emailReminders") == [60])
        check("пустой текст -> сообщение не отправляется", op._text("ask_email") == "")
        check("битая {скобка} в тексте не роняет отправку", op._text("done") == "Готово, {broken")
        check("не заданные в файле тексты берутся по умолчанию", "верно" in op._text("confirm_email", email="x"))
    finally:
        op.CFG_PATH, op._cfg_cache = old, None


if __name__ == "__main__":
    test_parsers()
    test_happy_path()
    test_email_dialog()
    test_filters()
    test_code_and_cancel()
    test_purchase_guards()
    test_refund_and_amount()
    test_auto_off()
    test_panel_and_restock()
    test_texts()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
