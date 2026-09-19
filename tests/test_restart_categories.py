# -*- coding: utf-8 -*-
"""
Тесты двух механизмов, из-за отсутствия которых демпер не видел лоты новой категории FunPay:
1) отложенный перезапуск демпера по метке meta 'dumper_restart_requested' (кладёт /restart в TG);
2) дозагрузка категорий с главной FunPay при незнакомой подкатегории в профиле (Account.refresh_categories).

Запуск: venv\\Scripts\\python.exe tests\\test_restart_categories.py
"""
import os
import sys
import time
import tempfile
import types as pytypes

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from Utils.db import Database
from FunPayAPI.account import Account
from FunPayAPI.common.enums import SubCategoryTypes

FAILS = []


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


# ------------------------------------------------------------------ 1. отложенный перезапуск
def test_restart():
    import dumper
    from Utils import vertex_tools

    calls = []
    orig = vertex_tools.restart_program
    vertex_tools.restart_program = lambda: calls.append(time.time())
    try:
        db = fresh_db("vtx_test_restart.db")
        vertex = pytypes.SimpleNamespace(db=db)

        dumper.restart_if_requested(vertex)
        check("нет метки — нет перезапуска", calls == [])

        db.set_meta(dumper.RESTART_META_KEY, str(dumper.DUMPER_START_TS - 10))
        dumper.restart_if_requested(vertex)
        check("метка старше старта демпера — игнорируется", calls == [])

        db.set_meta(dumper.RESTART_META_KEY, str(time.time() + 1))
        dumper.restart_if_requested(vertex)
        check("метка новее старта — перезапуск", len(calls) == 1)
        check("метка погашена после перезапуска", db.get_meta(dumper.RESTART_META_KEY) == "0")

        dumper.restart_if_requested(vertex)
        check("повторная проверка не перезапускает снова", len(calls) == 1)

        db.set_meta(dumper.RESTART_META_KEY, "мусор")
        dumper.restart_if_requested(vertex)
        check("битая метка не роняет демпер", len(calls) == 1)

        dumper.restart_if_requested(pytypes.SimpleNamespace(db=None))
        check("без БД — тихий выход", len(calls) == 1)
    finally:
        vertex_tools.restart_program = orig


# ------------------------------------------------------------------ 2. дозагрузка категорий
MAIN_PAGE_V1 = """
<div class="promo-game-list"></div>
<div class="promo-game-list">
  <div class="promo-game-item">
    <div class="game-title" data-id="100"><a href="#">Apex Legends</a></div>
    <ul class="list-inline" data-id="100">
      <li><a href="https://funpay.com/lots/954/">Монеты</a></li>
    </ul>
  </div>
</div>
"""

MAIN_PAGE_V2 = """
<div class="promo-game-list"></div>
<div class="promo-game-list">
  <div class="promo-game-item">
    <div class="game-title" data-id="100"><a href="#">Apex Legends</a></div>
    <ul class="list-inline" data-id="100">
      <li><a href="https://funpay.com/lots/954/">Монеты</a></li>
    </ul>
  </div>
  <div class="promo-game-item">
    <div class="game-title" data-id="200"><a href="#">EA SPORTS FC 27</a></div>
    <ul class="list-inline" data-id="200">
      <li><a href="https://funpay.com/lots/3900/">Points</a></li>
      <li><a href="https://funpay.com/chips/3901/">Монеты</a></li>
    </ul>
  </div>
</div>
"""


class FakeResponse:
    def __init__(self, html):
        self.content = html.encode()


def test_categories():
    acc = Account("x" * 32)
    pages = {"html": MAIN_PAGE_V1}
    requests_made = []

    def fake_method(request_method, api_method, headers, payload, *a, **kw):
        requests_made.append(api_method)
        return FakeResponse(pages["html"])

    acc.method = fake_method
    acc._Account__setup_categories(MAIN_PAGE_V1)      # как при первом Account.get()
    apex = acc.get_subcategory(SubCategoryTypes.COMMON, 954)
    check("стартовый кэш: Apex/Монеты известна", apex is not None)
    check("стартовый кэш: FC 27 неизвестна", acc.get_subcategory(SubCategoryTypes.COMMON, 3900) is None)

    pages["html"] = MAIN_PAGE_V2
    check("refresh_categories выполняет запрос", acc.refresh_categories() is True and requests_made == ["https://funpay.com"])
    fc = acc.get_subcategory(SubCategoryTypes.COMMON, 3900)
    check("после дозагрузки FC 27/Points известна", fc is not None and fc.category.name == "EA SPORTS FC 27")
    check("валютная подкатегория тоже подхвачена", acc.get_subcategory(SubCategoryTypes.CURRENCY, 3901) is not None)
    check("старый объект подкатегории не пересоздан", acc.get_subcategory(SubCategoryTypes.COMMON, 954) is apex)
    check("категории без дублей", len(acc.categories) == 2 and len(acc.subcategories) == 3)
    check("у Apex одна подкатегория (нет дубля)", len(acc.get_category(100).get_subcategories()) == 1)

    check("повторный вызов внутри паузы — без запроса", acc.refresh_categories() is False and len(requests_made) == 1)
    check("force игнорирует паузу", acc.refresh_categories(force=True) is True and len(requests_made) == 2)
    check("повторная загрузка той же страницы не плодит дубли", len(acc.subcategories) == 3)

    def broken(*a, **kw):
        raise RuntimeError("network down")
    acc.method = broken
    check("ошибка сети — False, без исключения", acc.refresh_categories(force=True) is False)


if __name__ == "__main__":
    test_restart()
    test_categories()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
