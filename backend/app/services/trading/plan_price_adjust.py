"""计划价位基准折算（P4-b：盘中止损跨除权误判修复）。

计划价位（买区/止盈/止损）落在「计划价位的 raw 基准日」上（P4 起价位来自
前复权锚点，生成当晚 qfq 序列归一化到当日 → qfq(D)=raw(D)，故基准日 D 的
价位即 D 的 raw 价）；而盘中执行链拿**实时 raw 现价**去比。计划跨除权除息
日时 raw 基准整体下移 f 倍（现金分红 ≈0.96~0.99，10送3 ≈0.769），两边不在
同一基准 → 三类误判：

- 尾盘止损强检假止损卖出（不经 L1 判断模型，最危险）
- L0 比价误判（buy 计划被「跌破止损」否决 / sell 计划假止损触发）
- 死单体检把除权跳空判成深度破位 → 计划置 invalid 终态（不可逆）

折算系数 k 无需分红表：取 ifzq 前复权与不复权两条日 K 序列，
``k(B) = qfq_close(B) / raw_close(B)``（B = 价位基准日）——前复权序列末端
归一（末端 k≡1），该比值与归一化无关。盘中时段当日 bar 尚未入库（两序列
止于上一交易日），故再乘当日因子 ``f_today = 实时 prev_close /
raw_close(上一交易日)``（除权参考价口径；非除权日该比值为 1，自动归零）。

    今日可比价位 = 原价位 × k(B)

k 不可算时返回 None，调用方按「宁缺毋假」处理（止损类比价不触发，买区/
止盈按存量价位比）——宁可漏一次止损，也不误卖。

纯取数：无写库路径（回放隔离审计的 public 水位断言天然兼容）。
"""

import asyncio
import time
import weakref
from datetime import date, datetime
from typing import Any

import requests
import structlog

from app.services.trading.anchor_qfq_fetcher import (
    cn_symbol,
    fetch_qfq_daily,
    parse_ifzq_bars,
)

logger = structlog.get_logger(__name__)

#: 不复权日 K 源（与前复权源同域不同端点，bar 字段序一致）
_RAW_URL = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
_RAW_BAR_COUNT = 320
_RAW_TIMEOUT_SECONDS = 10.0
_SINA_TIMEOUT_SECONDS = 30.0
#: 折算系数归一阈值：源四舍五入噪音实测 ~0.05%，0.5% 以内视为无除权事件
_RATIO_TOLERANCE = 0.005
#: 负结果（取数失败）缓存时长：允许当班重试
_NEGATIVE_TTL_SECONDS = 1800
#: 单进程并发取数上限（同 P4 锚点 fetcher 口径）
_FETCH_CONCURRENCY = 5
#: 折算系数缓存上限（跨日累积清理）
_CACHE_MAX_ENTRIES = 4096

_LOOP_SEMAPHORES: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
#: (code, basis_date, today, 已知昨收) → (系数, 过期时刻)；正结果不过期（当日内稳定）
_RATIO_CACHE: dict[
    tuple[str, date, date, bool], tuple[float | None, float | None]
] = {}


def _fetch_semaphore() -> asyncio.Semaphore:
    """当前事件循环的取数并发闸（不同循环各持一把，避免跨 loop 复用）。"""
    loop = asyncio.get_running_loop()
    semaphore = _LOOP_SEMAPHORES.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(_FETCH_CONCURRENCY)
        _LOOP_SEMAPHORES[loop] = semaphore
    return semaphore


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


async def _fetch_ifzq_raw(code: str) -> list[dict[str, Any]]:
    response = await asyncio.wait_for(
        asyncio.to_thread(
            requests.get,
            _RAW_URL,
            params={"param": f"{cn_symbol(code)},day,,,{_RAW_BAR_COUNT}"},
            timeout=_RAW_TIMEOUT_SECONDS,
        ),
        timeout=_RAW_TIMEOUT_SECONDS + 2,
    )
    response.raise_for_status()
    return parse_ifzq_bars(response.json(), code)


def _fetch_sina_raw_sync(code: str) -> list[dict[str, Any]]:
    import akshare as ak  # type: ignore[import-untyped]

    df = ak.stock_zh_a_daily(symbol=cn_symbol(code), adjust="")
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


async def fetch_raw_daily(
    code: str, end_date: date, limit: int = _RAW_BAR_COUNT
) -> list[dict[str, Any]]:
    """不复权日 K（升序 dict rows）：ifzq kline/kline 主源，新浪兜底。

    两源均无数据返回空列表（不抛错——调用方按「折算系数不可知」处理）。
    """
    try:
        rows = await _fetch_ifzq_raw(code)
    except Exception as exc:  # noqa: BLE001 —— 主源失败降级兜底源
        logger.warning("plan_price_raw_ifzq_failed", stock_code=code, error=str(exc))
        rows = []
    if not rows:
        rows = await asyncio.wait_for(
            asyncio.to_thread(_fetch_sina_raw_sync, code),
            timeout=_SINA_TIMEOUT_SECONDS,
        )
    rows = [row for row in rows if row["trade_date"] <= end_date]
    return rows[-limit:] if limit and len(rows) > limit else rows


def _closes(rows: list[dict[str, Any]]) -> dict[date, float]:
    out: dict[date, float] = {}
    for row in rows:
        trade_date = row.get("trade_date")
        close = row.get("close")
        if trade_date is None or close is None:
            continue
        out[trade_date] = float(close)
    return out


def compute_adjust_ratio(
    qfq_rows: list[dict[str, Any]],
    raw_rows: list[dict[str, Any]],
    *,
    basis_date: date,
    today: date,
    prev_close: float | None = None,
) -> float | None:
    """前复权/不复权两序列 → 基准日 raw 价位折算到今日的系数 k（纯函数）。

    ``k = qfq_close(B) / raw_close(B)``（B = 两序列共有的 ≤ basis_date 的
    最后一日）；若前复权序列止于今日之前（盘中常态：当日 bar 未入库），再乘
    当日除权因子 ``prev_close / raw_close(上一交易日)``（非除权日为 1）。

    Returns:
        折算系数；不可算（缺序列/缺基准日 bar/当日因子不可知）返回 None。
    """
    qfq_close = _closes(qfq_rows)
    raw_close = _closes(raw_rows)
    if not qfq_close or not raw_close:
        return None
    common = [day for day in qfq_close if day in raw_close and day <= basis_date]
    if not common:
        return None
    base_day = max(common)
    raw_base = raw_close[base_day]
    if raw_base <= 0:
        return None
    ratio = qfq_close[base_day] / raw_base

    if max(qfq_close) < today:
        # 序列止于今日之前：当日除权因子不可知 → 宁缺毋假，判为不可算
        if prev_close is None or prev_close <= 0:
            return None
        prior = [day for day in raw_close if day < today]
        if not prior:
            return None
        prior_close = raw_close[max(prior)]
        if prior_close <= 0:
            return None
        ratio *= prev_close / prior_close

    if abs(ratio - 1.0) < _RATIO_TOLERANCE:
        return 1.0
    return round(ratio, 6)


async def _safe_qfq(code: str, end_date: date) -> list[dict[str, Any]]:
    try:
        return await fetch_qfq_daily(code, end_date=end_date, limit=_RAW_BAR_COUNT)
    except Exception as exc:  # noqa: BLE001 —— 取数失败按序列缺失处理
        logger.warning("plan_price_qfq_failed", stock_code=code, error=str(exc))
        return []


async def _safe_raw(code: str, end_date: date) -> list[dict[str, Any]]:
    try:
        return await fetch_raw_daily(code, end_date=end_date, limit=_RAW_BAR_COUNT)
    except Exception as exc:  # noqa: BLE001 —— 取数失败按序列缺失处理
        logger.warning("plan_price_raw_failed", stock_code=code, error=str(exc))
        return []


async def _compute_ratio(
    code: str, basis_date: date, today: date, prev_close: float | None
) -> float | None:
    async with _fetch_semaphore():
        qfq_rows, raw_rows = await asyncio.gather(
            _safe_qfq(code, today), _safe_raw(code, today)
        )
    return compute_adjust_ratio(
        qfq_rows,
        raw_rows,
        basis_date=basis_date,
        today=today,
        prev_close=prev_close,
    )


async def adjust_ratio(
    code: str,
    basis_date: date,
    today: date,
    *,
    prev_close: float | None = None,
) -> float | None:
    """基准日 raw 价位 → 今日的折算系数 k（None = 不可知）。

    基准日 ≥ 今日时无需折算（同基准，直接返回 1.0，不取数）。正结果按
    (code, basis_date, today) 缓存至进程结束（当日内 k 稳定）；负结果只
    缓存 30 分钟，允许当班重试。

    缓存键带「是否已知昨收」：缺昨收导致的负结果（当日因子不可知）与
    取数失败是两类原因，不能互相顶掉——否则一次缺快照的负结果会把后续
    带昨收的正常调用也挡住 30 分钟。
    """
    if basis_date >= today:
        return 1.0
    key = (code, basis_date, today, prev_close is not None)
    cached = _RATIO_CACHE.get(key)
    if cached is not None:
        value, expires_at = cached
        if expires_at is None or expires_at > time.monotonic():
            return value
    ratio = await _compute_ratio(code, basis_date, today, prev_close)
    if len(_RATIO_CACHE) >= _CACHE_MAX_ENTRIES:
        _RATIO_CACHE.clear()
    expires_at = None if ratio is not None else time.monotonic() + _NEGATIVE_TTL_SECONDS
    _RATIO_CACHE[key] = (ratio, expires_at)
    return ratio
