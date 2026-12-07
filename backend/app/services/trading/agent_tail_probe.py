"""尾盘试探进场的探测编排（影子期：只留痕，不下单）。

职责边界：判定逻辑在 ``app.services.trading.tail_probe``（纯计算），本模块
只做取数（指数分时 / 前 N 日成交额基线）、调用判定、把结论落库。

留痕表 ``tail_probe_observation``：``kind='market'`` 记当日 gate 结论（含涨跌
家数与指数分时快照），gate 通过时按 ``kind='candidate'`` 记每只候选及其价量
特征。gate 未通过时不产生候选行——恐慌延续日零候选。
"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.kline import KlineDaily
from app.models.tail_probe import TailProbeObservation
from app.services.trading import agent_intraday_service
from app.services.trading.tail_probe import (
    INDEX_CODES,
    PREV_AMOUNT_DAYS,
    evaluate_market_gate,
    index_state,
    select_candidates,
)

VERDICT_TRIGGERED = "triggered"
VERDICT_REJECTED = "rejected"


async def load_prev_amounts(
    session: AsyncSession, trade_date: date, days: int = PREV_AMOUNT_DAYS
) -> dict[str, float]:
    """逐票前 N 个交易日成交额均值（元），作为量能基线。

    Args:
        session: 数据库会话。
        trade_date: 探测日（基线取该日之前的 N 个交易日）。
        days: 取几个交易日。

    Returns:
        股票代码 → 成交额均值；无日 K 的票不在结果中（下游按数据不足剔除）。
    """
    dates = list(
        (
            await session.execute(
                select(KlineDaily.trade_date)
                .where(KlineDaily.trade_date < trade_date)
                .distinct()
                .order_by(KlineDaily.trade_date.desc())
                .limit(days)
            )
        )
        .scalars()
        .all()
    )
    if not dates:
        return {}
    rows = await session.execute(
        select(KlineDaily.stock_code, func.avg(KlineDaily.amount))
        .where(KlineDaily.trade_date.in_(dates))
        .group_by(KlineDaily.stock_code)
    )
    return {str(code): float(amount) for code, amount in rows.all() if amount is not None}


async def run_tail_probe(
    session: AsyncSession,
    *,
    trade_date: date,
    now: datetime,
    snapshot_rows: list[dict[str, Any]],
    breadth: dict[str, int],
) -> dict[str, Any]:
    """跑一次尾盘试探探测：市场 gate + 候选筛选 + 留痕（不下单）。

    Args:
        session: 数据库会话。
        trade_date: 交易日。
        now: 探测时刻。
        snapshot_rows: 探测时点的全市场快照行。
        breadth: 同期涨跌家数统计。

    Returns:
        计数器：``probed``/``gate_passed``/``candidates``/``gate_reason``。
    """
    counters: dict[str, Any] = {
        "probed": 1,
        "gate_passed": 0,
        "candidates": 0,
        "gate_reason": "unknown",
    }
    if not snapshot_rows:
        counters["gate_reason"] = "snapshot_unavailable"
        session.add(
            TailProbeObservation(
                trade_date=trade_date,
                probe_time=now,
                kind="market",
                stock_code=None,
                verdict=VERDICT_REJECTED,
                reason="snapshot_unavailable",
                detail={"breadth": dict(breadth)},
            )
        )
        await session.commit()
        return counters
    index_bars = await agent_intraday_service.load_minute_bars(
        session, codes=set(INDEX_CODES), trade_date=trade_date
    )
    states = {}
    for code in INDEX_CODES:
        state = index_state(code, index_bars.get(code, []))
        if state is not None:
            states[code] = state
    gate = evaluate_market_gate(states, breadth)
    counters["gate_passed"] = int(gate.passed)
    counters["gate_reason"] = gate.reason

    session.add(
        TailProbeObservation(
            trade_date=trade_date,
            probe_time=now,
            kind="market",
            stock_code=None,
            verdict=VERDICT_TRIGGERED if gate.passed else VERDICT_REJECTED,
            reason=gate.reason,
            detail=gate.detail,
        )
    )
    if not gate.passed:
        await session.commit()
        return counters

    prev_amounts = await load_prev_amounts(session, trade_date)
    candidates = select_candidates(snapshot_rows, prev_amounts)
    counters["candidates"] = len(candidates)
    for candidate in candidates:
        session.add(
            TailProbeObservation(
                trade_date=trade_date,
                probe_time=now,
                kind="candidate",
                stock_code=candidate.stock_code,
                verdict=VERDICT_TRIGGERED,
                reason="candidate_selected",
                detail={
                    "name": candidate.name,
                    "price": candidate.price,
                    "change_pct": candidate.change_pct,
                    "rebound_pct": candidate.rebound_pct,
                    "amount_ratio_5d": candidate.amount_ratio,
                    "breadth": dict(breadth),
                    **candidate.detail,
                },
            )
        )
    await session.commit()
    return counters


async def run_tail_probe_standalone(
    *,
    trade_date: date,
    now: datetime,
    snapshot_rows: list[dict[str, Any]],
    breadth: dict[str, int],
) -> dict[str, Any]:
    """自带会话的探测入口（供手工验证与盘外回放使用）。"""
    async with AsyncSessionLocal() as session:
        return await run_tail_probe(
            session,
            trade_date=trade_date,
            now=now,
            snapshot_rows=snapshot_rows,
            breadth=breadth,
        )
