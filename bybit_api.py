from logging import getLogger

from cachetools import TTLCache
import requests


logger = getLogger(__name__)


class BybitAPI:
    def __init__(self, user_id: int | None = None, cache_time: int = 600, additional_precent: float = 0.0) -> None:
        self.user_id = user_id
        self.additional_precent = additional_precent
        self.multiplier = 1.0 + (additional_precent / 100)
        self._rate_ttl = TTLCache(maxsize=1, ttl=cache_time)
        self._base_url = "https://api2.bybit.com/fiat/otc/item/online"


    def get_rate(self) -> float | None:
        if (cached_rate := self._rate_ttl.get("rate")) is not None:
            return cached_rate

        try:
            rate = self._parse_bybit_rate()
        except Exception as exc:
            logger.error("Ошибка при получении курса ByBit  : %s", exc)
            logger.debug("TRACEBACK", exc_info=True)
            return None

        self._rate_ttl["rate"] = rate
        return rate


    def _parse_bybit_rate(self) -> float:
        params = {
            "amount": "200000",
            "authMaker": False,
            "canTrade": True if self.user_id else False,
            "currencyId": "RUB",
            "itemRegion": 1,
            "payment": ["581", "582"],
            "side": "0",
            "size": "10",
            "tokenId": "USDT",
            "userId": self.user_id or ""
        }
        response = requests.post(self._base_url, json=params, timeout=30)
        response.raise_for_status()
        data = response.json()

        avg_rate = sum([float(item['price']) for item in data['result']['items']]) / len(data['result']['items'])
        return avg_rate * self.multiplier