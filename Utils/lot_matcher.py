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


def resolve_lot(description: str, candidates: Iterable[tuple[int, str]]) -> tuple[int | None, str | None]:
    """
    Определяет ID лота по описанию заказа.

    :param description: описание заказа (название оффера + опции).
    :param candidates: реестр лотов — итерабельный из (lot_id, title).

    :return: (lot_id, title) наилучшего совпадения либо (None, None), если не найдено.
    """
    d = normalize(description)
    if not d:
        return None, None

    best: tuple[int, int, int, str] | None = None  # (score, title_len, lot_id, title)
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

        candidate = (score, len(t), int(lot_id), str(title))
        if best is None or candidate > best:
            best = candidate

    if best is None:
        return None, None
    return best[2], best[3]
