"""价格锚点前复权日 K fetcher（P4：锚点新鲜度 + 前复权统一基准）。

主源：腾讯 ifzq fqkline qfq（无鉴权 requests 直连，收盘后当日 bar 即有，
新鲜度由源保证）；兜底：akshare stock_zh_a_daily(adjust="qfq")。
两源均无数据抛 ``AnchorQfqUnavailableError``，调用方按 unanchored 处理
（宁缺毋假——不做未复权降级，跨除权锚点比缺锚点更危险）。

纯取数：无任何写库路径（回放隔离审计的 public 水位断言天然兼容）。
返回升序 dict 行（形状同 agent_plan_input._anchor_from_rows 入参），
内部截断 ``trade_date <= end_date`` 后取末 ``limit`` 根。
"""

import asyncio
from datetime import date, datetime
from typing import Any

import requests
import structlog

logger = structlog.get_logger(__name__)

_IFZQ_BASE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
#: qfq 全历史较大，320 根 ≈ 16 个月，覆盖 ma20 + 20 日高低点绰绰有余
_IFZQ_BAR_COUNT = 320
_IFZQ_TIMEOUT_SECONDS = 10.0
_SINA_TIMEOUT_SECONDS = 30.0


class AnchorQfqUnavailableError(Exception):
    """前复权日 K 两源均无数据。"""


def cn_symbol(code: str) -> str:
    """6 位 A 股代码 → ifzq/新浪 symbol（6 开头 sh，其余 sz）。"""
    return f"sh{code}" if code.startswith("6") else f"sz{code}"


def _parse_bar_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def parse_ifzq_bars(payload: dict[str, Any], code: str) -> list[dict[str, Any]]:
    """ifzq 响应 → 升序 dict 行。

    bar 字段序是陷阱：``[date, open, close, high, low, volume, ...]``——
    open 后是 close（与 OHLC 直觉相反，2026-12-13 实测确认）。
    数据节点正常为 ``qfqday``，区间无除权事件时可能回退为 ``day``；
    不复权源（kline/kline）的节点只有 ``day``，同一解析口径通用。
    """
    node = (payload.get("data") or {}).get(cn_symbol(code)) or {}
    bars = node.get("qfqday") or node.get("day") or []
    rows: list[dict[str, Any]] = []
    for bar in bars:
        if not isinstance(bar, (list, tuple)) or len(bar) < 6:
            continue
        trade_date = _parse_bar_date(bar[0])
        if trade_date is None:
            continue
        try:
            rows.append(
                {
                    "stock_code": code,
                    "trade_date": trade_date,
                    "open": float(bar[1]),
                    "close": float(bar[2]),
                    "high": float(bar[3]),
                    "low": float(bar[4]),
                    "volume": int(float(bar[5])) if bar[5] is not None else None,
                    "amount": None,
                }
            )
        except (TypeError, ValueError):
            continue
    return rows


async def _fetch_ifzq_qfq(code: str) -> list[dict[str, Any]]:
    response = await asyncio.wait_for(
        asyncio.to_thread(
            requests.get,
            _IFZQ_BASE_URL,
            params={"param": f"{cn_symbol(code)},day,,,{_IFZQ_BAR_COUNT},qfq"},
            timeout=_IFZQ_TIMEOUT_SECONDS,
        ),
        timeout=_IFZQ_TIMEOUT_SECONDS + 2,
    )
    response.raise_for_status()
    return parse_ifzq_bars(response.json(), code)


def _fetch_sina_qfq_sync(code: str) -> list[dict[str, Any]]:
    import akshare as ak  # type: ignore[import-untyped]

    df = ak.stock_zh_a_daily(symbol=cn_symbol(code), adjust="qfq")
    if df is None or df.empty:
        return []
    rows: list[dict[str, Any]] = []
    for _, row in df.iterrows():
        trade_date = _parse_bar_date(row.get("date"))
        if trade_date is None:
            continue
        rows.append(
            {
                "stock_code": code,
                "trade_date": trade_date,
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": int(row["volume"]) if row.get("volume") is not None else None,
                "amount": row.get("amount"),
            }
        )
    return rows


async def fetch_qfq_daily(
    code: str, end_date: date, limit: int = 60
) -> list[dict[str, Any]]:
    """前复权日 K（升序 dict rows）：ifzq 主源，新浪 qfq 兜底。

    返回行截断 ``trade_date <= end_date`` 后取末 ``limit`` 根；两源均无
    数据抛 ``AnchorQfqUnavailableError``（截断后为空不抛——调用方的
    末柱新鲜度校验按 missing 处理）。
    """
    try:
        rows = await _fetch_ifzq_qfq(code)
    except Exception as exc:  # noqa: BLE001 —— 主源失败降级兜底源
        logger.warning("anchor_qfq_ifzq_failed", stock_code=code, error=str(exc))
        rows = []
    if not rows:
        rows = await asyncio.wait_for(
            asyncio.to_thread(_fetch_sina_qfq_sync, code),
            timeout=_SINA_TIMEOUT_SECONDS,
        )
    if not rows:
        raise AnchorQfqUnavailableError(f"前复权日 K 两源均无数据: {code}")
    rows = [row for row in rows if row["trade_date"] <= end_date]
    return rows[-limit:] if limit and len(rows) > limit else rows
