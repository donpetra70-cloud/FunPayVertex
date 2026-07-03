"""
Сопоставление «заказ FunPay -> ID лота (оффера)».

FunPay не отдаёт ID лота в данных заказа. Описание заказа = название оффера
плюс выбранные покупателем опции. Поэтому ID лота определяется сопоставлением
описания заказа с реестром лотов продавца по названию.

Алгоритм устойчив к неоднозначности вида «60 UC» ⊂ «660 UC»: среди всех лотов,
чьё название встречается в описании заказа, выбирается лот с САМЫМ ДЛИННЫМ
(наиболее конкретным) названием.
"""
from __future__ import annotations

import re
from typing import Iterable

_WS_RE = re.compile(r"\s+")

# Минимальная длина названия лота, чтобы вообще считать его кандидатом
# (защита от мусорных совпадений по 1-2 символам).
MIN_TITLE_LEN = 3


def normalize(text: str | None) -> str:
    """Приводит строку к каноничному виду для сравнения: trim + схлопывание пробелов + lower."""
    if not text:
        return ""
    return _WS_RE.sub(" ", str(text).strip().lower())


def match_lot(description: str, candidates: Iterable[tuple[int, str]]) -> dict:
    """
    Определяет ID лота по описанию заказа с детекцией неоднозначности.

    FunPay может добавлять лишний текст в начало («Xbox, Apex Legends, …название…»)
    или различать лоты суффиксом («…, Россия» / «…, Другие страны»). Поиск названия
    как подстроки в любом месте описания устойчив к префиксу; различение по суффиксу
    работает, только если название в реестре содержит этот суффикс. Если два лота
    совпадают одинаково хорошо и различить их нельзя — помечаем как ambiguous.

    :param description: описание заказа (название оффера + опции + возможный мусор).
    :param candidates: реестр лотов — итерабельный из (lot_id, title).

    :return: dict с ключами:
        - lot_id (int|None): лучший найденный ID лота;
        - title (str|None): название найденного лота;
        - ambiguous (bool): True, если несколько лотов совпали одинаково и различить
          их по названию невозможно (нужна ручная проверка);
        - tied_ids (list[int]): ID одинаково совпавших лотов (при неоднозначности >1).
    """
    empty = {"lot_id": None, "title": None, "ambiguous": False, "tied_ids": []}
    d = normalize(description)
    if not d:
        return empty

    scored: list[tuple[int, int, int, str]] = []  # (score, title_len, lot_id, title)
    for lot_id, title in candidates:
        t = normalize(title)
        if len(t) < MIN_TITLE_LEN:
            continue

        if t == d:
            score = 10_000                 # точное совпадение — лучший случай
        elif t in d:
            score = 1_000                  # название лота — часть описания заказа (обычный случай)
        elif d in t:
            score = 500                    # описание заказа — часть названия лота (редко)
        else:
            continue

        scored.append((score, len(t), int(lot_id), str(title)))

    if not scored:
        return empty

    scored.sort(reverse=True)
    best = scored[0]
    # Неоднозначность: есть другой лот с тем же score и той же длиной названия,
    # но другим ID — по названию их различить невозможно.
    tied_ids = sorted({s[2] for s in scored if s[0] == best[0] and s[1] == best[1]})
    return {
        "lot_id": best[2],
        "title": best[3],
        "ambiguous": len(tied_ids) > 1,
        "tied_ids": tied_ids,
    }


def resolve_lot(description: str, candidates: Iterable[tuple[int, str]]) -> tuple[int | None, str | None]:
    """Упрощённая обёртка над match_lot: возвращает (lot_id, title) лучшего совпадения."""
    r = match_lot(description, candidates)
    return r["lot_id"], r["title"]
