# -*- coding: utf-8 -*-
"""REST-клиент магазина DPGame (wholesale.dpgame.shop) для Фазы 3 (авто-ресток + порог цены).

Спека: OpenAPI 3.1 (api.json). Авторизация — заголовок ``X-API-Key: <token>``.
Нужные Фазе 3 эндпоинты:
  * GET  /api/profile/me                     -> баланс/тариф (проверка перед покупкой + алерт)
  * GET  /api/store/positions/{position_id}  -> цена (наша закупка) + products_available (сток магазина)
  * GET  /api/store/catalog?q=...            -> поиск позиций (для маппинга lot_id -> position_id в панели)
  * POST /api/store/positions/purchase       -> КУПИТЬ и получить ключи (ТРАТИТ баланс!) -> products: [коды]
  * GET  /api/store/purchases/{purchase_id}  -> восстановление кодов оплаченной покупки (идемпотентность)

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
                 json_body: dict | None = None) -> dict[str, Any]:
        """Один REST-вызов с ретраями ТОЛЬКО на сетевых сбоях. Прикладные ошибки (success=false /
        HTTP>=400) НЕ ретраятся — сразу поднимаем ShopAPIError, чтобы вызывающий мог разобрать код
        (напр. insufficient_balance). Никаких повторов POST /purchase — чтобы не купить дважды."""
        url = f"{self.base_url}{path}"
        headers = {"X-API-Key": self.token, "Content-Type": "application/json"}
        last_exc: Exception | None = None

        for attempt in range(self.attempts):
            try:
                resp = self._session.request(method, url, headers=headers, params=params,
                                             json=json_body, timeout=self.timeout, proxies=self.proxies)
            except requests.RequestException as exc:
                last_exc = exc
                logger.warning("Магазин: сетевая ошибка %s %s (попытка %s/%s): %s",
                               method, path, attempt + 1, self.attempts, exc)
                if attempt + 1 < self.attempts:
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
        НЕ вызывается в инкременте №1 — только строительный блок для Части A."""
        data = self._request("POST", "/api/store/positions/purchase",
                             json_body={"position_id": int(position_id), "quantity": int(quantity)})
        return data.get("purchase", {})

    def get_purchase(self, purchase_id: int) -> dict[str, Any]:
        """Детали покупки, включая выданные коды products: [str] — для восстановления при сбое."""
        return self._request("GET", f"/api/store/purchases/{int(purchase_id)}").get("purchase", {})
