# -*- coding: utf-8 -*-
"""
Тесты переноса настроек автодемпинга в БД (шим DumpingSettings поверх dumping_settings).
Проверяют, что шим повторяет поведение configparser в тех местах, как его зовёт код панели/демпера.

Запуск: venv\\Scripts\\python.exe tests\\test_dumping.py
"""
import os
import sys
import tempfile
import configparser

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from Utils.db import Database, DumpingSettings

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


def new_cfg():
    c = configparser.ConfigParser(delimiters=(":",), interpolation=None)
    c.optionxform = str
    return c


def sample_cfg():
    c = new_cfg()
    c.add_section("53408453")
    for k, v in [("name", "Лот A"), ("enabled", "1"), ("only_online", "1"), ("only_autodelivery", "0"),
                 ("dumping_percent", "0.1"), ("max_limit", ""), ("min_limit", ""), ("lots_filter", ""),
                 ("product_price", "7.8"), ("markup", "1.0"), ("static", "0"),
                 ("fakePrice", "0"), ("realPrice", "")]:   # мёртвые поля — должны быть отброшены
        c.set("53408453", k, v)
    c.add_section("53408789")
    for k, v in [("name", "Лот B"), ("enabled", "0"), ("only_online", "0"), ("only_autodelivery", "0"),
                 ("dumping_percent", "0.1"), ("max_limit", "85"), ("min_limit", ""), ("lots_filter", "EA"),
                 ("product_price", "20.25"), ("markup", "1.0"), ("static", "1")]:
        c.set("53408789", k, v)
    return c


def test():
    db = fresh_db("vtx_test_dump.db")
    cfg = sample_cfg()

    # --- миграция ---
    n = db.import_dumping_from_config(cfg)
    check("импорт: 2 секции", n == 2 and db.dumping_count() == 2)
    check("импорт идемпотентен (флаг meta)", db.import_dumping_from_config(cfg) == 0 and db.dumping_count() == 2)
    check("мёртвые fakePrice/realPrice не переносятся", "fakePrice" not in db.get_dumping_lot(53408453).keys())

    d = DumpingSettings(db)

    # --- чтение (как configparser) ---
    check("sections() = оба лота", set(d.sections()) == {"53408453", "53408789"})
    check("get bool enabled -> '1'", d.get("53408453", "enabled") == "1")
    check("get bool static -> '0'", d.get("53408453", "static") == "0")
    check("get text product_price", d.get("53408453", "product_price") == "7.8")
    check("get пустое -> ''", d.get("53408453", "max_limit") == "")
    check("get text max_limit '85'", d.get("53408789", "max_limit") == "85")
    check("getboolean enabled True", d.getboolean("53408453", "enabled") is True)
    check("getboolean static False", d.getboolean("53408453", "static") is False)
    check("getboolean static B True", d.getboolean("53408789", "static") is True)
    check("getfloat product_price", abs(d.getfloat("53408453", "product_price") - 7.8) < 1e-9)

    # missing row -> NoSectionError (демпер это ловит)
    try:
        d.get("99999999", "enabled"); check("get отсутствующего -> NoSectionError", False)
    except configparser.NoSectionError:
        check("get отсутствующего -> NoSectionError", True)
    # fallback только на отсутствующей строке (паттерн codes_activator)
    check("getboolean missing fallback", d.getboolean("99999999", "enabled", fallback=False) is False)
    check("getfloat missing fallback", d.getfloat("99999999", "product_price", fallback=0.0) == 0.0)

    # section proxy (keyboards.dumping_lot_panel: `s in d[lot]` + d.getboolean)
    sec = d["53408453"]
    check("section: 'enabled' in section", "enabled" in sec)
    check("section: 'nope' not in section", "nope" not in sec)
    check("section отсутствующего лота: ключа нет", "enabled" not in d["99999999"])

    # --- запись (живая, для проверки исчезновения гонки/устаревания) ---
    d.set("53408453", "enabled", "0")
    check("set enabled -> живое чтение '0'", d.get("53408453", "enabled") == "0")
    d.set("53408453", "dumping_percent", "5.5")
    check("set dumping_percent живое", d.get("53408453", "dumping_percent") == "5.5")
    try:
        d.set("99999999", "enabled", "1"); check("set отсутствующего -> NoSectionError", False)
    except configparser.NoSectionError:
        check("set отсутствующего -> NoSectionError", True)

    # add_section (панель add_lot) + полнота строки
    d.add_section("70000001")
    check("add_section создаёт строку", d.has_section("70000001"))
    check("add_section дефолт enabled=1", d.get("70000001", "enabled") == "1")
    full = ("name", "enabled", "only_online", "only_autodelivery", "static", "dumping_percent",
            "max_limit", "min_limit", "lots_filter", "product_price", "markup")
    check("add_section: все поля на месте", all(k in d["70000001"] for k in full))

    # частичное добавление (codes_activator toggle_adump) больше не даёт неполную секцию
    d.add_section("70000002"); d.set("70000002", "enabled", "1"); d.set("70000002", "product_price", "3.0")
    check("частичное добавление: схема полная", all(k in d["70000002"] for k in ("max_limit", "min_limit", "markup", "static")))

    # remove_section
    check("remove_section True", d.remove_section("70000002") is True)
    check("remove_section: строки нет", not d.has_section("70000002"))
    check("remove_section отсутствующего False", d.remove_section("70000002") is False)

    # авто-регистрация новых лотов (enabled=0)
    added = db.register_missing_dumping_lots([(53408453, "уже есть"), (88888888, "новый лот")], enabled=0)
    check("register_missing добавил только новый", added == 1 and d.has_section("88888888"))
    check("авто-регистрация: новый лот enabled=0", d.get("88888888", "enabled") == "0")
    check("register_missing идемпотентен", db.register_missing_dumping_lots([(88888888, "x")]) == 0)

    # replace_all (загрузка конфига файлом)
    cfg2 = new_cfg()
    cfg2.add_section("11111111")
    for k, v in [("name", "X"), ("enabled", "1"), ("only_online", "0"), ("only_autodelivery", "0"),
                 ("dumping_percent", "1.0"), ("max_limit", ""), ("min_limit", ""), ("lots_filter", ""),
                 ("product_price", ""), ("markup", ""), ("static", "0")]:
        cfg2.set("11111111", k, v)
    d.replace_all(cfg2)
    check("replace_all заменил всё", d.sections() == ["11111111"])


if __name__ == "__main__":
    test()
    print("\n" + ("ВСЕ ТЕСТЫ ПРОЙДЕНЫ ✅" if not FAILS else f"ПРОВАЛЫ ({len(FAILS)}): {FAILS}"))
    sys.exit(1 if FAILS else 0)
