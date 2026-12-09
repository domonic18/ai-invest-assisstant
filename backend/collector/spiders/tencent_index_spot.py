"""腾讯财经指数实时快照采集器（``index-spot`` 备用渠道）。

主渠道为新浪 akshare（``sina_index_spot``）。2026-12-09 新浪封禁生产机
出口 IP 事故后新增：qt.gtimg.cn 完整报价对指数同样适用，作为指数快照的
fallback 渠道。Redis 单键与载荷形状与主渠道一致（``market:index_spot``）。
"""

import json
from datetime import datetime, timezone
from typing import Any

import httpx

from app.core.constants import INDEX_CODES
from collector.core.base import BaseCollector
from collector.core.config import redis_url as default_redis_url
from collector.core.parsing import to_float, to_int

REDIS_KEY = "market:index_spot"

_QT_BASE_URL = "https://qt.gtimg.cn"

# 载荷 ``~`` 分隔字段：1 名称 / 3 现价 / 4 昨收 / 5 今开 / 30 时间
# / 31 涨跌额 / 32 涨跌% / 33 最高 / 34 最低 / 36 成交量(手) / 37 成交额(万)
_FIELD_NAME = 1
_FIELD_PRICE = 3
_FIELD_OPEN = 5
_FIELD_TIME = 30
_FIELD_CHANGE = 31
_FIELD_CHANGE_PCT = 32
_FIELD_HIGH = 33
_FIELD_LOW = 34
_FIELD_VOLUME = 36
_FIELD_AMOUNT = 37
_FIELD_MIN_LENGTH = 38
_LOT_SIZE = 100


def parse_tencent_quote_line(line: str) -> dict[str, Any] | None:
    """解析一行 ``v_sh000001="..."`` 载荷；坏行返回 None。"""
    if "=" not in line or '"' not in line:
        return None
    _var, payload = line.split("=", 1)
    parts = payload.strip().strip(';').strip('"').split("~")
    if len(parts) < _FIELD_MIN_LENGTH:
        return None
    try:
        price = float(parts[_FIELD_PRICE])
    except ValueError:
        return None
    if price <= 0:
        return None
    try:
        quote_time = datetime.strptime(parts[_FIELD_TIME], "%Y%m%d%H%M%S")
    except ValueError:
        quote_time = None
    return {
        "name": parts[_FIELD_NAME],
        "price": price,
        "prev_close": parts[4],
        "open": parts[_FIELD_OPEN],
        "high": parts[_FIELD_HIGH],
        "low": parts[_FIELD_LOW],
        "change": parts[_FIELD_CHANGE],
        "change_pct": parts[_FIELD_CHANGE_PCT],
        "volume": parts[_FIELD_VOLUME],
        "amount": parts[_FIELD_AMOUNT],
        "quote_time": quote_time,
    }


class TencentIndexSpotCollector(BaseCollector):
    """腾讯财经指数实时快照采集器（写 Redis，不落库）。"""

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self._redis_url = config.get("redis_url") or default_redis_url
        self.base_url = (config.get("base_url") or _QT_BASE_URL).rstrip("/")
        self.ttl_seconds = int(config.get("ttl_seconds", 24 * 3600))

    async def collect(
        self, symbols: list[str] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        codes = symbols or list(INDEX_CODES)
        url = f"{self.base_url}/q={','.join(codes)}"
        response = httpx.get(url, timeout=15.0)
        response.encoding = "GB18030"

        raw: list[dict[str, Any]] = []
        for line in response.text.splitlines():
            if "=" not in line:
                continue
            var = line.split("=", 1)[0].strip()
            symbol = var.split("_")[-1]
            if symbol not in codes:
                continue
            parsed = parse_tencent_quote_line(line)
            if parsed is None:
                continue
            parsed["code"] = symbol
            raw.append(parsed)
        return raw

    async def transform(self, raw: dict[str, Any]) -> dict[str, Any]:
        quote_time = raw.get("quote_time")
        amount_wan = to_float(raw.get("amount"))
        volume = to_int(raw.get("volume"))
        return {
            "code": str(raw["code"]),
            "name": str(raw.get("name", "")),
            "price": to_float(raw.get("price")),
            "change": to_float(raw.get("change")),
            "change_pct": to_float(raw.get("change_pct")),
            "volume": None if volume is None else volume * _LOT_SIZE,
            "amount": None if amount_wan is None else amount_wan * 10000,
            "quote_time": (
                quote_time.strftime("%Y-%m-%d %H:%M:%S")
                if isinstance(quote_time, datetime)
                else ""
            ),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    async def validate(self, item: dict[str, Any]) -> bool:
        price = item.get("price")
        return item.get("code") is not None and price is not None and price > 0

    async def store(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0

        from redis.asyncio import from_url

        redis = from_url(self._redis_url)
        try:
            await redis.setex(
                REDIS_KEY, self.ttl_seconds, json.dumps(items, ensure_ascii=False)
            )
        finally:
            await redis.close()
        return len(items)
