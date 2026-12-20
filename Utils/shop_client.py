# -*- coding: utf-8 -*-
"""REST-клиент магазина DPGame (wholesale.dpgame.shop) для Фазы 3 (авто-ресток + порог цены).

Спека: OpenAPI 3.1 (api.json). Авторизация — заголовок ``X-API-Key: <token>``.
Нужные Фазе 3 эндпоинты:
  * GET  /api/profile/me                     -> баланс/тариф (проверка перед покупкой + алерт)
  * GET  /api/store/positions/{position_id}  -> цена (наша закупка) + products_available (сток магазина)
  * GET  /api/store/catalog?q=...            -> поиск позиций (для маппинга lot_id -> position_id в панели)
  * POST /api/store/positions/purchase       -> КУПИТЬ и получить ключи (ТРАТИТ баланс!) -> products: [коды]
  * GET  /api/store/purchases/{purchase_id}  -> восстановление кодов оплаченной покупки (идемпотентность)
  * GET  /api/orders/{order_id}              -> заказ «под заказ»: статус + коды, когда поставщик их выдал

ВНИМАНИЕ: purchase() списывает деньги. В инкременте №1 он НИКУДА не подключён (ни один цикл его не
зовёт) — это только строительный блок. Реальные покупки появятся в Части A с буфером «оплаченные
ключи не теряются» (таблицы shop_keys/shop_restock в Utils/db.py).

Клиент самодостаточен и не зависит от объекта Vertex — принимает base_url/token/proxies напрямую,
поэтому легко тестируется на моках (параметр session).
"""
from __future__ import annotations

import logging
import time
from typing import Any

import requests

logger = logging.getLogger("FPV.shop")


class ShopAPIError(Exception):
    """Ошибка уровня API магазина (не сетевая): HTTP >= 400 или success=false в теле ответа.
    ``code`` — машиночитаемый код магазина (напр. 'insufficient_balance', 'insufficient_products')."""

    def __init__(self, status: int | None, code: str | None, detail: str | None):
        self.status = status
        self.code = code
        self.detail = detail
        super().__init__(f"[{status}] {code or '?'}: {detail or ''}")


class ShopClient:
    def __init__(self, base_url: str, token: str, proxies: dict | None = None,
                 timeout: int = 30, attempts: int = 3, session=None):
        self.base_url = (base_url or "").rstrip("/")
        self.token = token or ""
        self.proxies = proxies or None
        self.timeout = timeout
        self.attempts = max(1, attempts)
        self._session = session or requests.Session()

    # ------------------------------------------------------------------ core
    def _request(self, method: str, path: str, params: dict | None = None,
                 json_body: dict | None = None, retry: bool = True) -> dict[str, Any]:
        """Один REST-вызов с ретраями ТОЛЬКО на сетевых сбоях. Прикладные ошибки (success=false /
        HTTP>=400) НЕ ретраятся — сразу поднимаем ShopAPIError, чтобы вызывающий мог разобрать код
        (напр. insufficient_balance).

        retry=False — ровно одна попытка. Обязателен для POST /purchase: сетевой сбой ПОСЛЕ того,
        как сервер уже провёл покупку (потерянный ответ), при повторе купил бы второй раз. Такие
        покупки восстанавливает сверка по журналу интентов (shop_sync._reconcile_intents)."""
        url = f"{self.base_url}{path}"
        headers = {"X-API-Key": self.token, "Content-Type": "application/json"}
        last_exc: Exception | None = None

        attempts = self.attempts if retry else 1
        for attempt in range(attempts):
            try:
                resp = self._session.request(method, url, headers=headers, params=params,
                                             json=json_body, timeout=self.timeout, proxies=self.proxies)
            except requests.RequestException as exc:
                last_exc = exc
                logger.warning(f"Магазин: сетевая ошибка {method} {path} "
                               f"(попытка {attempt + 1}/{attempts}): {exc}")
                if attempt + 1 < attempts:
                    time.sleep(2)
                continue

            try:
                data = resp.json()
            except ValueError:
                data = {}

            if resp.status_code >= 400 or data.get("success") is False:
                raise ShopAPIError(resp.status_code, data.get("code"), data.get("detail"))
            return data

        # Сетевые попытки исчерпаны.
        raise ShopAPIError(None, "network_error", str(last_exc) if last_exc else "network error")

    # --------------------------------------------------------------- methods
    def get_me(self) -> dict[str, Any]:
        """Профиль текущего пользователя. Возвращает объект user (в т.ч. balance: str)."""
        return self._request("GET", "/api/profile/me").get("user", {})

    def get_position(self, position_id: int) -> dict[str, Any]:
        """Позиция магазина: price (наша закупка) + products_available (сток магазина)."""
        return self._request("GET", f"/api/store/positions/{int(position_id)}").get("position", {})

    def search_catalog(self, q: str, limit: int = 25, offset: int = 0) -> list[dict[str, Any]]:
        """Поиск позиций по названию (для привязки lot_id -> position_id в панели)."""
        data = self._request("GET", "/api/store/catalog",
                             params={"q": q, "limit": limit, "offset": offset})
        return data.get("positions", [])

    def purchase(self, position_id: int, quantity: int = 1) -> dict[str, Any]:
        """КУПИТЬ quantity штук позиции. ТРАТИТ баланс. Возвращает объект purchase с products: [коды].
        Может поднять ShopAPIError с code in {insufficient_products, insufficient_balance, ...}.
        Сетевые сбои НЕ ретраятся (retry=False): потерянный ответ на уже проведённую покупку при
        повторе списал бы деньги дважды — восстановление делает сверка интентов, не повтор.

        Позиции «под заказ» (stock_source=external_on_demand): магазин выкупает код у поставщика
        УЖЕ ПОСЛЕ оплаты — в ответе products пуст, а на верхнем уровне есть order_id; заказ висит в
        processing, пока код не придёт (см. get_order). order_id пробрасываем в возвращаемый объект
        как purchase["order_id"], чтобы ресток мог дождаться кодов."""
        data = self._request("POST", "/api/store/positions/purchase",
                             json_body={"position_id": int(position_id), "quantity": int(quantity)},
                             retry=False)
        purchase = data.get("purchase", {}) or {}
        if data.get("order_id") and isinstance(purchase, dict):
            purchase = dict(purchase)
            purchase["order_id"] = str(data["order_id"])
        return purchase

    def purchase_operator(self, position_id: int, fields: dict[str, str]) -> dict[str, Any]:
        """КУПИТЬ операторскую позицию (fulfillment_type=operator: донат в игру выполняет человек).
        ТРАТИТ баланс. Всегда 1 штука; fields — данные покупателя по ключам required_fields позиции
        (напр. {"account_email": "..."}). Ключей в ответе нет: возвращается ВЕСЬ ответ — order_id и
        блок fulfillment (status: queued | in_progress | awaiting_code | ...). Дальше заказ ведётся
        через get_order / submit_code. Как и purchase(), сетевые сбои НЕ ретраятся: повтор после
        потерянного ответа списал бы деньги дважды."""
        return self._request("POST", "/api/store/positions/purchase",
                             json_body={"position_id": int(position_id), "quantity": 1,
                                        "fields": dict(fields)},
                             retry=False)

    def submit_code(self, order_id: str, code: str) -> dict[str, Any]:
        """Передаёт оператору одноразовый код входа (разрешено, только пока заказ в awaiting_code;
        иначе ShopAPIError 400). Возвращает обновлённый блок fulfillment."""
        data = self._request("POST", f"/api/orders/{requests.utils.quote(str(order_id), safe='')}/code",
                             json_body={"code": str(code)})
        return data.get("fulfillment", {}) or {}

    def get_order(self, order_id: str) -> dict[str, Any]:
        """Заказ магазина (покупки «под заказ»): status (processing -> completed / failed) и
        items[].products — коды, которые появляются, когда поставщик их выдал. При failed магазин
        возвращает деньги на баланс. Возвращает весь объект ответа (order_id, status, items, ...)."""
        return self._request("GET", f"/api/orders/{requests.utils.quote(str(order_id), safe='')}")

    def get_purchase(self, purchase_id: int) -> dict[str, Any]:
        """Детали покупки, включая выданные коды products: [str] — для восстановления при сбое."""
        return self._request("GET", f"/api/store/purchases/{int(purchase_id)}").get("purchase", {})

    def list_purchases(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        """История покупок (без кодов): id, position{id,...}, quantity, total_price, created_at.
        Нужна сверке интентов: найти покупку, ответ на которую потерялся, и добрать её коды."""
        data = self._request("GET", "/api/store/purchases",
                             params={"limit": limit, "offset": offset})
        return data.get("purchases", [])
