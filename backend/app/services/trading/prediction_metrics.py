"""预测结算指标解析器（进化内环的规则引擎侧，方案 #11 §7.1）。

criteria DSL（JSONB）::

    {"metric": "index_close_vs_ma", "params": {"index": "sh000001", "ma": 30},
     "op": "above"}
    {"metric": "market_amount_abs", "params": {}, "op": "gte", "value": 15000}

结算不经 LLM：登记器（LLM）只负责把复盘叙事翻译成 DSL，T 日实际值由本模块
从库内数据确定性解析——外部证据源，对冲「Agent 读自己结论」的自我强化偏见。
解析失败（数据缺失 / 指标不支持 / 参数非法）一律返回 None → 预测落
unverifiable，宁可不可验证，不虚报命中。
"""

from datetime import date
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import BENCHMARK_INDEX_CODE, INDEX_CODES
from app.models.kline import KlineDaily
from app.models.market_amount import MarketAmount
from app.models.market_breadth import MarketBreadth

logger = structlog.get_logger(__name__)

#: 数值型指标支持的比较算子
NUMERIC_OPS = ("gte", "lte")
#: 位置型指标（收盘 vs 均线）支持的算子
POSITION_OPS = ("above", "below")

#: 支持的指标清单：登记 prompt 由此渲染（LLM 只能从清单中选）
METRIC_SPECS: dict[str, dict[str, Any]] = {
    "index_close_vs_ma": {
        "ops": POSITION_OPS,
        "params": {"index": "指数代码（可选，默认 sh000001 上证指数）", "ma": "均线周期 N（必填，5/10/20/30/60）"},
        "value": "无需 value",
        "desc": "指数收盘价在 MA{ma} 上方(above)/下方(below)",
    },
    "index_change_pct": {
        "ops": NUMERIC_OPS,
        "params": {"index": "指数代码（可选，默认 sh000001）"},
        "value": "涨跌幅阈值，单位 %（如 0.5）",
        "desc": "指数当日涨跌幅 ≥(gte)/≤(lte) 阈值",
    },
    "market_amount_abs": {
        "ops": NUMERIC_OPS,
        "params": {},
        "value": "成交额阈值，单位 亿（15000 = 1.5 万亿）",
        "desc": "全市场成交额 ≥(gte)/≤(lte) 阈值",
    },
    "market_amount_pct": {
        "ops": NUMERIC_OPS,
        "params": {},
        "value": "环比阈值，单位 %（如 10）",
        "desc": "全市场成交额环比上一交易日 ≥(gte)/≤(lte) 阈值",
    },
    "limit_up_count": {
        "ops": NUMERIC_OPS,
        "params": {},
        "value": "家数阈值（如 80）",
        "desc": "当日涨停家数 ≥(gte)/≤(lte) 阈值（market_breadth 口径）",
    },
    "up_count": {
        "ops": NUMERIC_OPS,
        "params": {},
        "value": "家数阈值（如 3000）",
        "desc": "当日上涨家数 ≥(gte)/≤(lte) 阈值",
    },
    "down_count": {
        "ops": NUMERIC_OPS,
        "params": {},
        "value": "家数阈值（如 2000）",
        "desc": "当日下跌家数 ≥(gte)/≤(lte) 阈值",
    },
}


def registry_doc() -> str:
    """渲染给登记 LLM 的指标清单说明文本。"""
    lines = []
    for name, spec in METRIC_SPECS.items():
        params = "、".join(f"{k}({v})" for k, v in spec["params"].items()) or "无参数"
        lines.append(f"- `{name}`：{spec['desc']}；算子 {spec['ops']}；value={spec['value']}；参数：{params}")
    return "\n".join(lines)


def _valid_index(code: Any) -> str | None:
    if not isinstance(code, str):
        return None
    lowered = code.lower()
    if lowered in INDEX_CODES or lowered == BENCHMARK_INDEX_CODE:
        return lowered
    return None


async def _index_close_vs_ma(
    session: AsyncSession, on_date: date, index: str, ma: int
) -> float | None:
    """指数收盘价与 MA{ma}（不足 N 根或收盘缺失 → None）。"""
    stmt = (
        select(KlineDaily.close)
        .where(
            KlineDaily.stock_code == index,
            KlineDaily.trade_date <= on_date,
        )
        .order_by(KlineDaily.trade_date.desc())
        .limit(ma)
    )
    rows = (await session.execute(stmt)).scalars().all()
    closes = [float(c) for c in rows if c is not None]
    if len(closes) < ma:
        return None
    ma_value = sum(closes) / ma
    return ma_value  # 返回均线值，收盘价由调用方另行查询


async def _index_close(session: AsyncSession, on_date: date, index: str) -> float | None:
    stmt = (
        select(KlineDaily.close)
        .where(KlineDaily.stock_code == index, KlineDaily.trade_date == on_date)
        .limit(1)
    )
    close = (await session.execute(stmt)).scalar_one_or_none()
    return float(close) if close is not None else None


async def _index_change_pct(session: AsyncSession, on_date: date, index: str) -> float | None:
    stmt = (
        select(KlineDaily.change_pct)
        .where(KlineDaily.stock_code == index, KlineDaily.trade_date == on_date)
        .limit(1)
    )
    pct = (await session.execute(stmt)).scalar_one_or_none()
    return float(pct) if pct is not None else None


async def _market_amount(session: AsyncSession, on_date: date) -> float | None:
    """全市场成交额（亿）。"""
    stmt = (
        select(MarketAmount.amount)
        .where(MarketAmount.trade_date == on_date)
        .limit(1)
    )
    amount = (await session.execute(stmt)).scalar_one_or_none()
    return float(amount) / 1e8 if amount is not None else None


async def _market_amount_pct(session: AsyncSession, on_date: date) -> float | None:
    """全市场成交额环比上一交易日（%）。"""
    stmt = (
        select(MarketAmount.trade_date, MarketAmount.amount)
        .where(MarketAmount.trade_date <= on_date)
        .order_by(MarketAmount.trade_date.desc())
        .limit(2)
    )
    rows = (await session.execute(stmt)).all()
    if len(rows) < 2:
        return None
    amounts = [float(r[1]) for r in rows if r[1] is not None]
    if len(amounts) < 2 or amounts[1] == 0:
        return None
    return (amounts[0] / amounts[1] - 1) * 100


async def _breadth_count(session: AsyncSession, on_date: date, field: str) -> float | None:
    stmt = (
        select(getattr(MarketBreadth, field))
        .where(MarketBreadth.trade_date == on_date)
        .limit(1)
    )
    value = (await session.execute(stmt)).scalar_one_or_none()
    return float(value) if value is not None else None


async def resolve_metric(
    session: AsyncSession, metric: str, params: dict[str, Any], on_date: date
) -> float | None:
    """解析指标在 on_date 的实际值；不可解析返回 None。"""
    try:
        if metric == "index_close_vs_ma":
            index = _valid_index(params.get("index")) or "sh000001"
            ma = int(params.get("ma") or 0)
            if ma < 2 or ma > 250:
                return None
            return await _index_close_vs_ma(session, on_date, index, ma)
        if metric == "index_change_pct":
            index = _valid_index(params.get("index")) or "sh000001"
            return await _index_change_pct(session, on_date, index)
        if metric == "market_amount_abs":
            return await _market_amount(session, on_date)
        if metric == "market_amount_pct":
            return await _market_amount_pct(session, on_date)
        if metric in ("limit_up_count", "up_count", "down_count"):
            return await _breadth_count(session, on_date, metric)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "prediction_metric_resolve_failed",
            metric=metric,
            params=params,
            on_date=on_date.isoformat(),
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    return None


async def evaluate_criteria(
    session: AsyncSession, criteria: dict[str, Any], on_date: date
) -> tuple[str, str] | None:
    """结算一条 criteria，返回 (verdict, 结算事实文本)；不可解析返回 None。

    单条件判定只产 hit/miss（partial 预留给多条件组合，Phase 3）。
    """
    if not isinstance(criteria, dict):
        return None
    metric = criteria.get("metric")
    op = criteria.get("op")
    params = criteria.get("params") or {}
    if not isinstance(params, dict):
        return None
    if not isinstance(metric, str) or not isinstance(op, str):
        return None
    spec = METRIC_SPECS.get(metric)
    if spec is None or op not in spec["ops"]:
        return None

    if metric == "index_close_vs_ma":
        index = _valid_index(params.get("index")) or "sh000001"
        ma = int(params.get("ma") or 0)
        close = await _index_close(session, on_date, index)
        ma_value = await resolve_metric(session, metric, params, on_date)
        if close is None or ma_value is None:
            return None
        hit = close > ma_value if op == "above" else close < ma_value
        name = INDEX_CODES.get(index, index)
        outcome = (
            f"{name}收盘 {close:.2f}，MA{ma} {ma_value:.2f}（{'上方' if close > ma_value else '下方'}，"
            f"判定 {'hit' if hit else 'miss'}）"
        )
        return ("hit" if hit else "miss", outcome)

    value = criteria.get("value")
    if not isinstance(value, (int, float)):
        return None
    actual = await resolve_metric(session, metric, params, on_date)
    if actual is None:
        return None
    hit = actual >= value if op == "gte" else actual <= value
    if metric == "market_amount_abs":
        outcome = f"全市场成交额 {actual:.0f} 亿（阈值 {op} {value:.0f} 亿，判定 {'hit' if hit else 'miss'}）"
    elif metric == "market_amount_pct":
        outcome = f"成交额环比 {actual:+.1f}%（阈值 {op} {value:+.1f}%，判定 {'hit' if hit else 'miss'}）"
    elif metric == "index_change_pct":
        index = _valid_index(params.get("index")) or "sh000001"
        name = INDEX_CODES.get(index, index)
        outcome = f"{name}涨跌幅 {actual:+.2f}%（阈值 {op} {value:+.2f}%，判定 {'hit' if hit else 'miss'}）"
    else:
        label = {"limit_up_count": "涨停家数", "up_count": "上涨家数", "down_count": "下跌家数"}[metric]
        outcome = f"{label} {actual:.0f}（阈值 {op} {value:.0f}，判定 {'hit' if hit else 'miss'}）"
    return ("hit" if hit else "miss", outcome)
