"""回放回测管理端查询与编排服务（薄路由对应物，docs/arch/12 §4.6）。

路由层只留参数校验与响应转换；查询、创建编排（含 celery 派发）在此实现。
"""

from datetime import date, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants.pagination import DEFAULT_PAGE, DEFAULT_PAGE_SIZE
from app.models.backtest import BacktestBenchmark, BacktestDayLog, BacktestExperiment
from app.models.kline import KlineDaily
from app.models.market_trade_calendar import MarketTradeCalendar

KLINE_DEFAULT_SPAN = 15
KLINE_MIN_SPAN = 3
KLINE_MAX_SPAN = 60
EXPERIMENT_NAME_MAX = 128


async def list_experiments(
    session: AsyncSession,
    *,
    page: int = DEFAULT_PAGE,
    page_size: int = DEFAULT_PAGE_SIZE,
    status: str | None = None,
) -> tuple[list[BacktestExperiment], int]:
    stmt = select(BacktestExperiment).order_by(BacktestExperiment.id.desc())
    if status:
        stmt = stmt.where(BacktestExperiment.status == status)
    rows = (await session.execute(stmt)).scalars().all()
    total = len(rows)
    return list(rows[(page - 1) * page_size : page * page_size]), total


async def get_experiment_detail(
    session: AsyncSession, experiment_id: int
) -> tuple[BacktestExperiment, list[BacktestDayLog]]:
    exp = await session.get(BacktestExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    logs = (
        (
            await session.execute(
                select(BacktestDayLog)
                .where(BacktestDayLog.experiment_id == experiment_id)
                .order_by(BacktestDayLog.trade_date, BacktestDayLog.id)
            )
        )
        .scalars()
        .all()
    )
    return exp, list(logs)


async def list_benchmarks(session: AsyncSession) -> list[BacktestBenchmark]:
    rows = (
        (await session.execute(select(BacktestBenchmark).order_by(BacktestBenchmark.id)))
        .scalars()
        .all()
    )
    return list(rows)


async def _resolve_window(
    session: AsyncSession,
    benchmark_name: str | None,
    window_start: date | None,
    window_end: date | None,
) -> tuple[int | None, tuple[date, date]]:
    benchmark_id = None
    window: tuple[date, date] | None = None
    if benchmark_name:
        row = (
            await session.execute(
                select(BacktestBenchmark).where(
                    BacktestBenchmark.name == benchmark_name,
                    BacktestBenchmark.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="benchmark not found")
        benchmark_id = row.id
        window = (row.window_start, row.window_end)
    if window_start and window_end:
        window = (window_start, window_end)
    if window is None:
        raise HTTPException(status_code=422, detail="须指定 benchmark 或窗口")
    return benchmark_id, window


async def create_and_dispatch(
    session: AsyncSession,
    *,
    name: str,
    benchmark: str | None,
    window_start: date | None,
    window_end: date | None,
    hypothesis: str | None,
    repeat: int,
) -> tuple[int, str | None]:
    """登记实验（repeat 份）并派发 heavy 队列执行，返回 (首实验 id, celery task id)。"""
    benchmark_id, window = await _resolve_window(session, benchmark, window_start, window_end)

    created: list[BacktestExperiment] = []
    for i in range(repeat):
        exp = BacktestExperiment(
            name=name if repeat == 1 else f"{name}-r{i + 1}",
            benchmark_id=benchmark_id,
            window_start=window[0],
            window_end=window[1],
            hypothesis=hypothesis,
            agent_version="admin-api",
        )
        session.add(exp)
        created.append(exp)
    await session.commit()

    from collector.celery_tasks import run_backtest_experiment

    result = run_backtest_experiment.apply_async(args=[created[0].id], queue="collector.heavy")
    for exp in created[1:]:
        run_backtest_experiment.apply_async(args=[exp.id], queue="collector.heavy")
    return created[0].id, result.id


async def dispatch_analysis(session: AsyncSession, experiment_id: int) -> str | None:
    exp = await session.get(BacktestExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    if exp.status != "done":
        raise HTTPException(status_code=422, detail=f"实验未完成（status={exp.status}）")

    from collector.celery_tasks import analyze_backtest_experiment

    result = analyze_backtest_experiment.apply_async(args=[experiment_id], queue="collector.heavy")
    return str(result.id) if result.id else None


async def get_kline(
    session: AsyncSession, *, stock_code: str, center_date: date, span: int
) -> list[dict[str, Any]]:
    """计划叠加图数据：center_date 前后各 span 个交易日的日 K。"""
    rows = (
        (
            await session.execute(
                select(
                    KlineDaily.stock_code,
                    KlineDaily.trade_date,
                    KlineDaily.open,
                    KlineDaily.high,
                    KlineDaily.low,
                    KlineDaily.close,
                )
                .join(
                    MarketTradeCalendar,
                    (MarketTradeCalendar.calendar_date == KlineDaily.trade_date)
                    & (MarketTradeCalendar.is_trading.is_(True))
                    & (MarketTradeCalendar.market == "cn"),
                )
                .where(
                    KlineDaily.stock_code == stock_code,
                    KlineDaily.trade_date >= center_date - timedelta(days=span * 2),
                    KlineDaily.trade_date <= center_date + timedelta(days=span * 2),
                )
                .order_by(KlineDaily.trade_date)
            )
        )
        .mappings()
        .all()
    )
    before = [r for r in rows if r["trade_date"] <= center_date][-span:]
    after = [r for r in rows if r["trade_date"] > center_date][:span]
    keep = {r["trade_date"] for r in before + after}
    out: list[dict[str, Any]] = []
    for r in rows:
        if r["trade_date"] not in keep:
            continue
        out.append(
            {
                "tradeDate": r["trade_date"].isoformat(),
                "open": float(r["open"]) if r["open"] is not None else None,
                "high": float(r["high"]) if r["high"] is not None else None,
                "low": float(r["low"]) if r["low"] is not None else None,
                "close": float(r["close"]) if r["close"] is not None else None,
            }
        )
    return out
