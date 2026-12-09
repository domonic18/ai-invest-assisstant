"""腾讯财经指数分钟线采集器（``index-minute`` 备用渠道）。

主渠道为新浪 akshare（``sina_index_minute``）。2026-12-09 新浪封禁生产机
出口 IP 事故后新增：腾讯 minute/query 分时接口对指数适用且带**累计**成交量
（手）与累计成交额（元），差分即每分钟量额——两市量能对比读指数分钟线的
``amount``，mkline 无 amount 无法满足该消费方，故本渠道以 minute/query 为源。

分钟 bar 仅分时价：open/high/low/close 均取该分钟价（指数分钟消费方——
分时图/两市量能/尾盘 gate 的指数状态——只用 close，尾部探测的当日低点
``min(closes)`` 亦基于收盘序列，近似可接受）；主渠道恢复后其 OHLC 行按同
主键 upsert 覆盖校正。接口只返回当日分时，不支持历史回补（目标日非当日
时返回空，交主渠道处理）。
"""

from datetime import date, datetime
from typing import Any, ClassVar

import httpx

from app.core.constants import INDEX_CODES, TURNOVER_COMPARE_CODES
from collector.core.base import PostgresCollector
from collector.core.parsing import to_float, to_int
from collector.spiders.stock_minute_base import CN_TZ

_DEFAULT_BASE_URL = "https://web.ifzq.gtimg.cn"
_MINUTE_PATH = "/appstock/app/minute/query"
_LOT_SIZE = 100
_ROW_FIELD_COUNT = 4  # "HHMM price cum_vol(手) cum_amount(元)"


def parse_minute_rows(
    payload_rows: list[str], target: date
) -> list[dict[str, Any]]:
    """累计量额差分为逐分钟行；零增量行（收盘后补位）跳过。"""
    raw: list[dict[str, Any]] = []
    prev_vol = 0.0
    prev_amount = 0.0
    for row in payload_rows:
        fields = str(row).split(" ")
        if len(fields) < _ROW_FIELD_COUNT:
            continue
        hhmm, price, cum_vol, cum_amount = fields[0], fields[1], fields[2], fields[3]
        try:
            vol = float(cum_vol)
            amount = float(cum_amount)
            close = float(price)
        except ValueError:
            continue
        if close <= 0:
            continue
        vol_delta = vol - prev_vol
        amount_delta = amount - prev_amount
        prev_vol, prev_amount = vol, amount
        if vol_delta <= 0 and amount_delta <= 0:
            continue
        trade_time = datetime.strptime(f"{target.isoformat()} {hhmm}", "%Y-%m-%d %H%M")
        raw.append(
            {
                "trade_time": trade_time.replace(tzinfo=CN_TZ),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": round(vol_delta * _LOT_SIZE),
                "amount": amount_delta,
            }
        )
    return raw


class TencentIndexMinuteCollector(PostgresCollector):
    """腾讯财经指数分钟线采集器，写入 quote_kline_stock_minute。"""

    table = "quote_kline_stock_minute"
    conflict_key = "stock_code, trade_time"
    # 首写的当分钟 bar 是进行中的快照，值不完整，须随后续抓取刷新
    update_columns: ClassVar[list[str]] = [
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
    ]
    update_skip_null = True
    normalize = False
    key_fields: ClassVar[list[str]] = ["stock_code", "trade_time"]
    required_fields: ClassVar[list[str]] = ["stock_code", "trade_time", "close"]

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        self.base_url = (config.get("base_url") or _DEFAULT_BASE_URL).rstrip("/")

    async def collect(
        self,
        symbols: list[str] | None = None,
        trade_date: date | None = None,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        target = trade_date or datetime.now(CN_TZ).date()
        if trade_date is not None and trade_date != datetime.now(CN_TZ).date():
            # minute/query 只有当日分时，历史回补不属于本渠道能力
            return []
        codes = list(
            dict.fromkeys(symbols or [*INDEX_CODES, *TURNOVER_COMPARE_CODES])
        )
        raw: list[dict[str, Any]] = []
        for symbol in codes:
            rows = await self._fetch_one(symbol, target)
            for row in rows:
                row["stock_code"] = symbol
            raw.extend(rows)
        return raw

    async def _fetch_one(self, symbol: str, target: date) -> list[dict[str, Any]]:
        url = f"{self.base_url}{_MINUTE_PATH}"
        try:
            response = httpx.get(url, params={"code": symbol}, timeout=15.0)
            response.raise_for_status()
            payload = response.json()
        except Exception:  # noqa: BLE001 - 单标的失败不拖垮整批
            return []
        rows = ((payload.get("data") or {}).get(symbol) or {}).get("data") or {}
        payload_rows = rows.get("data") or []
        return parse_minute_rows(payload_rows, target)

    async def transform(self, raw: dict[str, Any]) -> dict[str, Any]:
        return {
            "stock_code": str(raw["stock_code"]),
            "trade_time": raw["trade_time"],
            "open": to_float(raw.get("open")),
            "high": to_float(raw.get("high")),
            "low": to_float(raw.get("low")),
            "close": to_float(raw.get("close")),
            "volume": to_int(raw.get("volume")),
            "amount": to_float(raw.get("amount")),
        }
