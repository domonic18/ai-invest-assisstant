"""腾讯财经 A 股实时行情采集器（``quote`` 备用渠道）。

主渠道为新浪 akshare 全市场快照（``sina_quote``）。2026-12-09 新浪封禁
生产机出口 IP 事故后新增：qt.gtimg.cn 完整报价接口无鉴权、数据中心直连
可用，作为行情快照的 fallback 渠道。Redis 键与载荷形状与主渠道一致
（``quote:{code}`` + ``quote:eod:{code}``），消费方无感切换。
"""

import json
from datetime import datetime, timezone
from typing import Any

import httpx

from collector.core.async_helpers import run_in_thread
from collector.core.base import BaseCollector
from collector.core.config import redis_url as default_redis_url
from collector.core.parsing import clean_stock_code, to_float

_EOD_TTL_SECONDS = 4 * 86400

_QT_BASE_URL = "https://qt.gtimg.cn"

# 载荷 ``~`` 分隔字段（0 起算）：1 名称 / 3 现价 / 4 昨收 / 5 今开 / 9 买一价
# / 19 卖一价 / 30 时间 yyyymmddHHMMSS / 31 涨跌额 / 32 涨跌% / 33 最高
# / 34 最低 / 36 成交量(手) / 37 成交额(万)
_FIELD_NAME = 1
_FIELD_PRICE = 3
_FIELD_PREV_CLOSE = 4
_FIELD_OPEN = 5
_FIELD_BID = 9
_FIELD_ASK = 19
_FIELD_TIME = 30
_FIELD_CHANGE = 31
_FIELD_CHANGE_PCT = 32
_FIELD_HIGH = 33
_FIELD_LOW = 34
_FIELD_VOLUME = 36
_FIELD_AMOUNT = 37
_FIELD_MIN_LENGTH = 38
_LOT_SIZE = 100


def _to_cn_symbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def parse_tencent_quote_line(line: str) -> dict[str, Any] | None:
    """解析一行 ``v_sz002338="51~..."`` 载荷为原始行情行；坏行返回 None。"""
    if "=" not in line or '"' not in line:
        return None
    _var, payload = line.split("=", 1)
    parts = payload.strip().strip(';').strip('"').split("~")
    if len(parts) < _FIELD_MIN_LENGTH:
        return None
    try:
        price = float(parts[_FIELD_PRICE])
        prev_close = float(parts[_FIELD_PREV_CLOSE])
        volume_lot = float(parts[_FIELD_VOLUME])
        amount_wan = float(parts[_FIELD_AMOUNT])
    except ValueError:
        return None
    if price <= 0 or prev_close <= 0:
        return None
    raw_time = parts[_FIELD_TIME]
    try:
        quote_time = datetime.strptime(raw_time, "%Y%m%d%H%M%S")
    except ValueError:
        quote_time = None
    return {
        "name": parts[_FIELD_NAME],
        "price": price,
        "prev_close": prev_close,
        "open": parts[_FIELD_OPEN],
        "high": parts[_FIELD_HIGH],
        "low": parts[_FIELD_LOW],
        "bid": parts[_FIELD_BID],
        "ask": parts[_FIELD_ASK],
        "change": parts[_FIELD_CHANGE],
        "change_pct": parts[_FIELD_CHANGE_PCT],
        "volume": volume_lot * _LOT_SIZE,
        "amount": amount_wan * 10000,
        "quote_time": quote_time,
    }


class TencentQuoteCollector(BaseCollector):
    """腾讯财经 A 股实时行情采集器（写 Redis，不落库）。"""

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self._redis_url = config.get("redis_url") or default_redis_url
        self.base_url = (config.get("base_url") or _QT_BASE_URL).rstrip("/")
        self.ttl_seconds = int(config.get("ttl_seconds", 300))
        self.eod_ttl_seconds = int(
            config.get("eod_ttl_seconds", _EOD_TTL_SECONDS)
        )

    async def collect(
        self, symbols: list[str] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        # quote 任务缺省跑全市场；腾讯接口按批量 symbol 拉取，缺省时与
        # 新浪主渠道一样整表供给（symbols 为 None 即全量，不筛选）
        codes = (
            [clean_stock_code(code) for code in symbols]
            if symbols
            else await run_in_thread(self._fetch_all_codes)
        )
        if not codes:
            return []
        # 单请求批量上限 ~60 个 symbol（URL 长度与响应体考量），分批拉取
        raw: list[dict[str, Any]] = []
        chunk_size = 60
        for start in range(0, len(codes), chunk_size):
            chunk = codes[start : start + chunk_size]
            url = f"{self.base_url}/q={','.join(_to_cn_symbol(c) for c in chunk)}"
            response = await run_in_thread(_get_text, url)
            for line in response.splitlines():
                parsed = parse_tencent_quote_line(line)
                if parsed is None:
                    continue
                code = clean_stock_code(_code_from_line(line))
                if code is None:
                    continue
                parsed["stock_code"] = code
                raw.append(parsed)
        return raw

    def _fetch_all_codes(self) -> list[str]:
        """全市场代码表：复用腾讯自身列表接口，避免依赖新浪。"""
        import akshare as ak  # type: ignore[import-untyped]

        df = ak.stock_info_a_code_name()
        return [str(row["code"]) for _, row in df.iterrows()]

    async def transform(self, raw: dict[str, Any]) -> dict[str, Any]:
        quote_time = raw.get("quote_time")
        return {
            "stock_code": str(raw["stock_code"]),
            "stock_name": str(raw.get("name", "")),
            "price": to_float(raw.get("price")),
            "change": to_float(raw.get("change")),
            "change_pct": to_float(raw.get("change_pct")),
            "bid": to_float(raw.get("bid")),
            "ask": to_float(raw.get("ask")),
            "prev_close": to_float(raw.get("prev_close")),
            "open": to_float(raw.get("open")),
            "high": to_float(raw.get("high")),
            "low": to_float(raw.get("low")),
            "volume": to_float(raw.get("volume")),
            "amount": to_float(raw.get("amount")),
            "timestamp": (
                quote_time.isoformat() if isinstance(quote_time, datetime) else ""
            ),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    async def validate(self, item: dict[str, Any]) -> bool:
        price = item.get("price")
        return (
            item.get("stock_code") is not None
            and price is not None
            and price > 0
        )

    async def store(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0

        from redis.asyncio import from_url

        redis = from_url(self._redis_url)
        try:
            for item in items:
                code = item["stock_code"]
                payload = json.dumps(item, ensure_ascii=False)
                await redis.setex(f"quote:{code}", self.ttl_seconds, payload)
                await redis.setex(
                    f"quote:eod:{code}", self.eod_ttl_seconds, payload
                )
        finally:
            await redis.close()

        return len(items)


def _code_from_line(line: str) -> str:
    """从 ``v_sz002338=...`` 行取 6 位代码。"""
    var = line.split("=", 1)[0].strip()
    return var.split("_")[-1].lstrip("shz")


def _get_text(url: str) -> str:
    response = httpx.get(url, timeout=15.0)
    response.encoding = "GB18030"
    return response.text
