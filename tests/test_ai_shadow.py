# -*- coding: utf-8 -*-
"""
Тесты теневого ИИ-ответчика (Utils/ai_shadow.py) на моках: к Claude и Telegram запросов нет.
Главное, что проверяется: покупателю в FunPay не уходит ничего, черновик получает только владелец,
текст покупателя идёт в модель как данные, а ключи товара в запрос не попадают.

Запуск: venv\\Scripts\\python.exe tests\\test_ai_shadow.py
"""
import os
import shutil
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

from FunPayAPI import types
from Utils.db import Database
from Utils import ai_shadow as ai

FAILS = []
ME, BUYER = 111, 222
CFG_DIR = os.path.join(tempfile.gettempdir(), "vtx_ai_cfg")


def check(name, cond):
    print(f"[{'OK ' if cond else '!! FAIL'}] {name}")
    if not cond:
        FAILS.append(name)


_db_n = 0


def fresh_db(name):
    """Каждый раз новый файл: на Windows БД прошлого под-теста ещё может быть открыта."""
    global _db_n
    _db_n += 1
    path = os.path.join(tempfile.gettempdir(), f"{os.getpid()}_{_db_n}_{name}")
    return Database(path)


class Env:
    """Чистое состояние модуля + свои файлы настроек + перехват модели, отчётов и таймеров."""

    def __init__(self, cfg="", knowledge=None, answer=None, enabled=True):
        shutil.rmtree(CFG_DIR, ignore_errors=True)
        os.makedirs(CFG_DIR)
        ai.CFG_PATH = os.path.join(CFG_DIR, "ai.cfg")
        ai.KNOWLEDGE_PATH = os.path.join(CFG_DIR, "ai_knowledge.txt")
        ai._cfg_cache = ai._knowledge_cache = None
        for d in (ai._history, ai._pending, ai._owner_ts, ai._timers, ai._chat_calls, ai._order_ts,
                  ai._error_ts, ai._clients, ai._bots):
            d.clear()
        ai._day.update(date="", calls=0, cost=0.0)
        with open(ai.CFG_PATH, "w", encoding="utf-8") as f:
            f.write(f"[AI]\nenabled = {int(enabled)}\napiKey = test-key\n[Report]\nbotToken = t\nchatId = 1\n"
                    + cfg)
        if knowledge is not None:
            with open(ai.KNOWLEDGE_PATH, "w", encoding="utf-8") as f:
                f.write(knowledge)
        self.reports, self.asked, self.deferred = [], [], []
        self.answer = answer or "<decision>reply</decision><reply>Здравствуйте! Да, на связи.</reply>" \
                                "<reason>приветствие</reason>"
        ai._send_report = lambda text: (self.reports.append(text), True)[1]
        ai._ask_model = self._ask
        ai._defer = lambda delay, fn, *a: self.deferred.append((fn, a))

    def _ask(self, system, prompt):
        self.asked.append((system, prompt))
        if isinstance(self.answer, Exception):
            raise self.answer
        if isinstance(self.answer, dict):
            return self.answer
        return {"text": self.answer, "stop_reason": "end_turn", "input_tokens": 1000, "output_tokens": 100}

    def run(self):
        """Сработали таймеры тишины: по одному запуску на чат (как настоящий таймер с перезапуском)."""
        last = {}
        for fn, a in self.deferred:
            last[a[1]] = (fn, a)
        self.deferred.clear()
        for fn, a in last.values():
            fn(*a)


class Account:
    id = ME

    def __init__(self, looking=None, lots=None):
        self.looking = looking          # (href, текст) лота в шапке чата
        self.lots = lots or {}
        self.requests = []

    def method(self, method, url, headers, payload, raise_not_200=False):
        self.requests.append(url)
        panel = ""
        if self.looking:
            panel = f'<div class="param-item chat-panel"><a href="{self.looking[0]}">{self.looking[1]}</a></div>'
        return NS(content=f"<html><body>{panel}</body></html>".encode())

    def get_lot_fields(self, lot_id):
        form = self.lots.get(int(lot_id))
        return types.LotFields(int(lot_id), {}, 2.5, 0.0, "USD", dict(form)) if form else None


class Sub:
    """Подкатегория FunPay (ключ словаря лотов в профиле)."""
    def __init__(self, name, category):
        self.name, self.category = name, NS(name=category)


def make_v(name="vtx_ai.db", account=None, profile=None):
    v = NS(db=fresh_db(name), account=account or Account(), tg_profile=profile)

    def no_funpay(*a, **k):
        raise AssertionError("ИИ-модуль не должен писать в FunPay")
    v.send_message = no_funpay
    v.account.send_message = no_funpay
    return v


def say(v, text, author_id=BUYER, chat="chat-1", name="vasya", by_bot=False, badge=None):
    ai.on_new_message(v, NS(message=NS(text=text, chat_id=chat, chat_name=name, author=name,
                                       author_id=author_id, by_bot=by_bot, badge=badge)))


def test_parse():
    print("\n=== разбор ответа модели ===")
    a = ai.parse_answer("<decision>reply</decision>\n<reply>Да, в наличии!</reply>\n<reason>типовой</reason>")
    check("reply", a == {"decision": "reply", "reply": "Да, в наличии!", "reason": "типовой"})
    a = ai.parse_answer("<decision> HUMAN </decision><reply>Уточню у менеджера</reply><reason>возврат</reason>")
    check("human, регистр и пробелы не важны", a["decision"] == "human" and a["reply"] == "Уточню у менеджера")
    a = ai.parse_answer("<decision>skip</decision><reply></reply><reason>не требует ответа</reason>")
    check("skip с пустым ответом", a["decision"] == "skip" and a["reply"] == "")
    a = ai.parse_answer("Просто текст без тегов")
    check("не по формату -> unknown, текст сохранён", a["decision"] == "unknown" and a["reply"] == "Просто текст без тегов")
    check("неизвестное решение -> unknown", ai.parse_answer("<decision>refund</decision>")["decision"] == "unknown")
    check("пустой ответ не роняет разбор", ai.parse_answer("")["decision"] == "unknown")


def test_flow():
    print("\n=== сообщение покупателя -> черновик владельцу ===")
    env = Env(knowledge="# комментарий владельца\nКлючи выдаём автоматически.\n")
    v = make_v()
    say(v, "Ало")
    say(v, "продавец на месте?")
    check("до паузы тишины модель не вызывается", not env.asked and len(env.deferred) == 2)
    env.run()
    check("два сообщения подряд -> один запрос к модели", len(env.asked) == 1)
    system, prompt = env.asked[0]
    check("оба сообщения в переписке", "Покупатель: Ало" in prompt and "Покупатель: продавец на месте?" in prompt)
    check("текст покупателя идёт только в user-сообщение, не в системный промпт",
          "продавец на месте?" not in system and "<переписка>" in prompt)
    check("знания владельца — в системном промпте, комментарии отброшены",
          "Ключи выдаём автоматически." in system and "комментарий владельца" not in system)
    check("владельцу ушёл один отчёт", len(env.reports) == 1)
    r = env.reports[0]
    check("в отчёте: чат, сообщения, решение, черновик, причина, расход",
          "vasya" in r and "› Ало" in r and "› продавец на месте?" in r and "Ответил бы сам" in r
          and "Здравствуйте! Да, на связи." in r and "приветствие" in r and "1000 + 100" in r)
    check("оценка расхода посчитана ($0.10/$0.50 за млн)", "$0.00015" in r)

    env.answer = "<decision>human</decision><reply>Сейчас уточню у менеджера.</reply><reason>просит возврат</reason>"
    say(v, "верните деньги")
    env.run()
    check("передача человеку видна в отчёте", "Передал бы человеку" in env.reports[-1]
          and "просит возврат" in env.reports[-1])
    check("в следующем запросе видна вся переписка", "Покупатель: Ало" in env.asked[-1][1]
          and "Покупатель: верните деньги" in env.asked[-1][1])
    check("в отчёте только новые сообщения покупателя", "› Ало" not in env.reports[-1])

    env.answer = "<decision>skip</decision><reply></reply><reason>просто «ок»</reason>"
    say(v, "ок")
    env.run()
    check("«промолчал бы» тоже показывается владельцу", "Промолчал бы" in env.reports[-1])

    env.answer = "Здравствуйте!"
    say(v, "привет")
    env.run()
    check("ответ не по формату показан как есть", "не по формату" in env.reports[-1]
          and "Здравствуйте!" in env.reports[-1])


def test_filters():
    print("\n=== когда черновик НЕ готовится ===")
    env = Env(enabled=False)
    v = make_v()
    say(v, "привет")
    env.run()
    check("модуль выключен -> ничего не происходит", not env.asked and not env.deferred and not env.reports)

    env = Env()
    v = make_v()
    say(v, "Здравствуйте, чем помочь?", author_id=ME)
    say(v, "Покупатель vasya оплатил заказ #ABCDEFGH.", author_id=0)
    say(v, "автоответ", author_id=ME, by_bot=True)
    say(v, "арбитраж", badge="поддержка")
    ai.on_new_message(v, NS(message=NS(text=None, chat_id="chat-1", chat_name="vasya", author="vasya",
                                       author_id=BUYER, by_bot=False, badge=None)))
    env.run()
    check("наши, системные, сообщения поддержки и картинки модель не вызывают", not env.asked)

    env = Env()
    v = make_v()
    say(v, "есть в наличии?")
    say(v, "Да, есть", author_id=ME)                 # владелец ответил сам до срабатывания таймера
    env.run()
    check("владелец ответил сам -> черновик не готовится", not env.asked)
    say(v, "а скидка будет?")
    env.run()
    check("владелец недавно писал в чат -> ИИ не вмешивается", not env.asked)
    ai._owner_ts["chat-1"] = time.time() - 3600
    say(v, "ау")
    env.run()
    check("владелец молчит дольше порога -> черновик готовится", len(env.asked) == 1)
    check("ответ владельца виден модели как реплика продавца", "Продавец: Да, есть" in env.asked[0][1])

    env = Env()
    v = make_v()
    say(v, "ау", chat="chat-2", name="petya")
    env.run()
    say(v, "Есть вопрос", author_id=ME, by_bot=True, chat="chat-2", name="petya")
    say(v, "да?", chat="chat-2", name="petya")
    env.run()
    check("автоответ бота не считается ответом владельца", len(env.asked) == 2
          and "Продавец (автоответ): Есть вопрос" in env.asked[1][1])


def test_after_order():
    print("\n=== чат после оплаты заказа ===")
    env = Env()
    v = make_v()
    ai.on_new_order(v, NS(order=NS(buyer_username="vasya")))
    say(v, "name@gmail.com")
    say(v, "когда будет?")
    env.run()
    check("заказ оплачен -> в этом чате черновики не готовятся", not env.asked and not env.deferred)
    say(v, "привет, можно купить?", chat="chat-9", name="kolya")
    env.run()
    check("другие чаты это не затрагивает", len(env.asked) == 1)

    env = Env()
    v = make_v()
    say(v, "ало")
    say(v, "Покупатель vasya оплатил заказ #ABCDEFGH. vasya, не забудьте потом нажать кнопку.", author_id=0)
    env.run()
    say(v, "вот почта a@b.ru")
    env.run()
    check("оплата видна по системному сообщению FunPay (событие заказа могло не дойти)", not env.asked)

    ai._order_ts["vasya"] = time.time() - 25 * 3600
    say(v, "здравствуйте, ещё вопрос")
    env.run()
    check("через сутки после заказа черновики снова готовятся", len(env.asked) == 1)

    env = Env(cfg="[Context]\nafterOrderQuietHours = 0\n")
    v = make_v()
    ai.on_new_order(v, NS(order=NS(buyer_username="vasya")))
    say(v, "когда будет?")
    env.run()
    check("afterOrderQuietHours = 0 -> готовить всегда", len(env.asked) == 1)

    # операторский заказ: модель знает, на каком он этапе
    env = Env(cfg="[Context]\nafterOrderQuietHours = 0\n")
    v = make_v("vtx_ai_op.db")
    v.db.op_create("ORD1", 5001, 77, "chat-1", "vasya", 1)
    say(v, "что дальше?")
    env.run()
    check("этап операторского заказа передан модели", "ждём от покупателя почту" in env.asked[0][1])


def test_lot_context():
    print("\n=== сведения о лотах ===")
    sub = Sub("Гемы", "Brawl Stars")
    shorts = {5001: NS(id=5001, title="💎 30 ГЕМОВ 💎", price=1.99, currency="USD"),
              5002: NS(id=5002, title="💎 80 ГЕМОВ 💎", price=4.99, currency="USD")}
    profile = NS(get_sorted_lots=lambda mode: {sub: shorts}, get_lot=lambda lot_id: shorts.get(int(lot_id)))
    form = {"active": "on", "offer_id": "5001", "csrf_token": "tok", "price": "1.99", "auto_delivery": "on",
            "fields[summary][ru]": "💎 30 ГЕМОВ 💎 Начисление при входе",
            "fields[desc][ru]": "Нужна почта Supercell ID. Выполнение до 30 минут.",
            "secrets": "SECRET-KEY-AAA\nSECRET-KEY-BBB"}
    acc = Account(looking=("https://funpay.com/lots/offer?id=5001", "30 гемов"), lots={5001: form})
    env = Env()
    v = make_v("vtx_ai_lot.db", account=acc, profile=profile)
    say(v, "есть в наличии?")
    env.run()
    system, prompt = env.asked[0]
    check("список лотов магазина с ценами — в системном промпте",
          "[Brawl Stars — Гемы]" in system and "💎 80 ГЕМОВ 💎 — 4.99 USD" in system)
    check("лот, который смотрит покупатель: название, цена, наличие, описание",
          "Лот, который смотрит покупатель" in prompt and "Начисление при входе" in prompt
          and "1.99 USD" in prompt and "осталось 2 шт." in prompt and "Выполнение до 30 минут." in prompt)
    check("ключи товара в запрос к модели НЕ попадают",
          "SECRET-KEY" not in prompt and "SECRET-KEY" not in system)
    check("в отчёте владельцу видно, какой лот смотрит покупатель",
          "Смотрит: 💎 30 ГЕМОВ 💎 Начисление при входе (1.99 USD)" in env.reports[0])
    check("на лот в шапке чата — один лёгкий запрос к FunPay", acc.requests == ["chat/?node=chat-1"])

    form["secrets"] = ""
    v.db.lot_snapshot_drop(5001)
    say(v, "а сейчас?")
    env.run()
    check("ключи кончились -> модель знает, что товара нет", "товар закончился" in env.asked[-1][1])

    acc.looking = None
    say(v, "ау")
    env.run()
    check("покупатель не смотрит лот -> блока нет, запрос всё равно уходит",
          "Лот, который смотрит покупатель" not in env.asked[-1][1])

    acc.looking = ("https://funpay.com/lots/offer?id=9999", "Чужой лот")
    say(v, "ау?")
    env.run()
    check("лота нет в нашем профиле -> известно только название",
          "Название: Чужой лот" in env.asked[-1][1] and "Описание" not in env.asked[-1][1])

    def boom(*a, **k):
        raise OSError("funpay down")
    acc.method = boom
    say(v, "алло")
    env.run()
    check("FunPay недоступен -> черновик готовится без сведений о лоте", "Покупатель: алло" in env.asked[-1][1])

    env = Env(cfg="[Context]\nviewedLot = 0\ncatalogMaxChars = 0\n")
    acc = Account(looking=("https://funpay.com/lots/offer?id=5001", "30 гемов"), lots={5001: form})
    v = make_v("vtx_ai_lot2.db", account=acc, profile=profile)
    say(v, "привет")
    env.run()
    check("оба источника можно выключить в настройках",
          not acc.requests and "Лоты магазина (название — цена)" not in env.asked[0][0])

    env = Env(cfg="[Context]\ncatalogMaxChars = 120\n")
    many = {i: NS(id=i, title=f"Лот номер {i}", price=1.0, currency="USD") for i in range(50)}
    sub2 = Sub("Прочее", "Игра")
    big = NS(get_sorted_lots=lambda mode: {sub: shorts, sub2: many}, get_lot=lambda i: None)
    text = ai.catalog(NS(tg_profile=big))
    check("длинный список лотов обрезается с пометкой", "показано 2 из 52" in text and "Лот номер 3" not in text)


def test_limits_and_errors():
    print("\n=== лимиты и ошибки ===")
    env = Env(cfg="[Limits]\nperChatPerHour = 2\ndailyLimit = 3\n")
    v = make_v()
    for i in range(4):
        say(v, f"вопрос {i}")
        env.run()
    check("не больше 2 черновиков на чат в час", len(env.asked) == 2)
    say(v, "вопрос", chat="chat-2", name="petya")
    env.run()
    say(v, "вопрос", chat="chat-3", name="kolya")
    env.run()
    say(v, "вопрос", chat="chat-4", name="olya")
    env.run()
    check("суточный лимит останавливает запросы и один раз сообщает владельцу",
          len(env.asked) == 3 and sum("суточный лимит" in r for r in env.reports) == 1)

    env = Env(answer=RuntimeError("401 invalid x-api-key"))
    v = make_v()
    say(v, "привет")
    env.run()
    say(v, "ау")
    env.run()
    check("ошибка API: владельцу одно сообщение, без повторов", sum("не удался" in r for r in env.reports) == 1)
    check("ключ API в сообщение об ошибке не попадает", all("test-key" not in r for r in env.reports))

    env = Env(answer=ImportError("No module named 'anthropic'"))
    v = make_v()
    say(v, "привет")
    env.run()
    check("пакет anthropic не установлен -> понятное сообщение владельцу",
          any("pip install anthropic" in r for r in env.reports))

    env = Env(answer={"text": "", "stop_reason": "refusal", "input_tokens": 50, "output_tokens": 0})
    v = make_v()
    say(v, "что-то странное")
    env.run()
    check("отказ модели -> «передал бы человеку»", "Передал бы человеку" in env.reports[-1]
          and "отказалась" in env.reports[-1])

    env = Env(answer={"text": "<decision>reply</decision><reply>Да", "stop_reason": "max_tokens",
                      "input_tokens": 50, "output_tokens": 1024})
    v = make_v()
    say(v, "привет")
    env.run()
    check("обрезанный ответ помечен", "обрезан" in env.reports[-1])

    env = Env()
    with open(ai.CFG_PATH, "w", encoding="utf-8") as f:
        f.write("[AI]\nenabled = 1\napiKey =\n[Report]\nbotToken = t\nchatId = 1\n")
    ai._cfg_cache = None
    v = make_v()
    say(v, "привет")
    env.run()
    check("нет ключа API -> модель не вызывается, владельцу подсказка",
          not env.asked and any("apiKey" in r for r in env.reports))


def test_real_request_shape():
    print("\n=== запрос к Claude: без инструментов, только текст ===")
    env = Env()
    import importlib
    importlib.reload(ai)                     # вернуть настоящие _ask_model/_send_report
    ai.CFG_PATH, ai.KNOWLEDGE_PATH = os.path.join(CFG_DIR, "ai.cfg"), os.path.join(CFG_DIR, "ai_knowledge.txt")
    calls = []

    class Messages:
        def create(self, **kw):
            calls.append(kw)
            return NS(content=[NS(type="thinking", thinking=""), NS(type="text", text="<decision>skip</decision>")],
                      stop_reason="end_turn", usage=NS(input_tokens=10, output_tokens=5))
    ai._clients["test-key"] = NS(messages=Messages())
    res = ai._ask_model("SYSTEM", "PROMPT")
    kw = calls[0]
    check("в запросе нет инструментов и посторонних параметров",
          set(kw) == {"model", "max_tokens", "system", "messages", "output_config"})
    check("модель и глубина — из настроек", kw["model"] == "claude-haiku-5-5"
          and kw["output_config"] == {"effort": "low"} and kw["max_tokens"] == 1024)
    check("правила — в system, переписка — единственным сообщением пользователя",
          kw["system"] == "SYSTEM" and kw["messages"] == [{"role": "user", "content": "PROMPT"}])
    check("из ответа берётся только текст, размышление отброшено",
          res == {"text": "<decision>skip</decision>", "stop_reason": "end_turn",
                  "input_tokens": 10, "output_tokens": 5})

    class OldMessages:
        def create(self, **kw):
            if "output_config" in kw:
                raise TypeError("unexpected keyword argument 'output_config'")
            calls.append(kw)
            return NS(content=[NS(type="text", text="ok")], stop_reason="end_turn",
                      usage=NS(input_tokens=1, output_tokens=1))
    ai._clients["test-key"] = NS(messages=OldMessages())
    check("старая версия пакета без output_config тоже работает", ai._ask_model("S", "P")["text"] == "ok")

    import anthropic
    import inspect
    params = inspect.signature(anthropic.Anthropic(api_key="x").messages.create).parameters
    check("установленный пакет anthropic принимает эти параметры",
          all(p in params for p in ("model", "max_tokens", "system", "messages", "output_config")))

    src = open(os.path.join(ROOT, "Utils", "ai_shadow.py"), encoding="utf-8").read()
    check("в модуле нет вызовов отправки в FunPay, выдачи, возвратов и сохранения лотов",
          not any(x in src for x in ("send_message(row", "v.send_message", "account.send_message",
                                     "save_lot", "refund", "purchase(")))
    del env


def test_files():
    print("\n=== файлы настроек ===")
    shutil.rmtree(CFG_DIR, ignore_errors=True)
    os.makedirs(CFG_DIR)
    ai.CFG_PATH, ai.KNOWLEDGE_PATH = os.path.join(CFG_DIR, "ai.cfg"), os.path.join(CFG_DIR, "ai_knowledge.txt")
    ai._cfg_cache = ai._knowledge_cache = None
    ai.start(NS())
    cfg_text = open(ai.CFG_PATH, encoding="utf-8").read()
    check("файлы создаются при первом запуске", os.path.exists(ai.KNOWLEDGE_PATH) and "[AI]" in cfg_text)
    check("по умолчанию модуль выключен, ключей в шаблоне нет",
          ai.enabled() is False and "apiKey =\n" in cfg_text and "botToken =\n" in cfg_text)
    check("шаблон знаний состоит из комментариев -> модели уходит пусто", ai._knowledge() == "")
    with open(ai.CFG_PATH, "w", encoding="utf-8") as f:
        f.write("[AI]\nenabled = 1\n")
    os.utime(ai.CFG_PATH, (time.time() + 5, time.time() + 5))
    check("правка файла подхватывается без перезапуска", ai.enabled() is True)
    check("не заданные в файле настройки берутся по умолчанию", ai._get("AI", "model") == "claude-haiku-5-5")


if __name__ == "__main__":
    test_parse()
    test_flow()
    test_filters()
    test_after_order()
    test_lot_context()
    test_limits_and_errors()
    test_real_request_shape()
    test_files()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
