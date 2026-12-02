"""回放回测管理端 API（docs/arch/12-agent-replay-backtest.md §4.6）。

列表/详情只读；创建端点登记实验并派发 heavy 队列 celery 任务执行。
"""

from datetime import date, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_current_admin_user, get_db
from app.models.backtest import BacktestBenchmark, BacktestDayLog, BacktestExperiment
from app.models.kline import KlineDaily
from app.models.market_trade_calendar import MarketTradeCalendar
from app.schemas.backtest import (
    BacktestBenchmarkOut,
    BacktestDayLogOut,
    BacktestExperimentCreate,
    BacktestExperimentCreateResponse,
    BacktestExperimentDetail,
    BacktestExperimentOut,
)
from app.schemas.stock import PaginatedResponse

router = APIRouter(dependencies=[Depends(get_current_admin_user)])


@router.get("/experiments", response_model=PaginatedResponse)
async def list_experiments(
    session: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: str | None = None,
) -> PaginatedResponse:
    stmt = select(BacktestExperiment).order_by(BacktestExperiment.id.desc())
    if status:
        stmt = stmt.where(BacktestExperiment.status == status)
    rows = (await session.execute(stmt)).scalars().all()
    total = len(rows)
    items = rows[(page - 1) * page_size : page * page_size]
    return PaginatedResponse(
        total=total,
        page=page,
        page_size=page_size,
        items=[BacktestExperimentOut.model_validate(i) for i in items],
    )


@router.get("/experiments/{experiment_id}", response_model=BacktestExperimentDetail)
async def get_experiment(
    experiment_id: int,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> BacktestExperimentDetail:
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
    detail = BacktestExperimentDetail.model_validate(exp)
    detail.day_logs = [BacktestDayLogOut.model_validate(log) for log in logs]
    return detail


@router.get("/benchmarks", response_model=list[BacktestBenchmarkOut])
async def list_benchmarks(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[BacktestBenchmarkOut]:
    rows = (
        (await session.execute(select(BacktestBenchmark).order_by(BacktestBenchmark.id)))
        .scalars()
        .all()
    )
    return [BacktestBenchmarkOut.model_validate(r) for r in rows]


@router.post("/experiments", response_model=BacktestExperimentCreateResponse)
async def create_experiment(
    body: BacktestExperimentCreate,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> BacktestExperimentCreateResponse:
    benchmark_id = None
    window: tuple[date, date] | None = None
    if body.benchmark:
        row = (
            await session.execute(
                select(BacktestBenchmark).where(
                    BacktestBenchmark.name == body.benchmark,
                    BacktestBenchmark.enabled.is_(True),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="benchmark not found")
        benchmark_id = row.id
        window = (row.window_start, row.window_end)
    if body.window_start and body.window_end:
        window = (body.window_start, body.window_end)
    if window is None:
        raise HTTPException(status_code=422, detail="须指定 benchmark 或窗口")

    exp = BacktestExperiment(
        name=body.name,
        benchmark_id=benchmark_id,
        window_start=window[0],
        window_end=window[1],
        hypothesis=body.hypothesis,
        agent_version="admin-api",
    )
    session.add(exp)
    await session.commit()

    from collector.celery_tasks import run_backtest_experiment

    result = run_backtest_experiment.apply_async(args=[exp.id], queue="collector.heavy")
    return BacktestExperimentCreateResponse(
        experiment_id=exp.id, status="dispatched", celery_task_id=result.id
    )


@router.post("/experiments/{experiment_id}/analyze")
async def analyze_experiment_endpoint(
    experiment_id: int,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str]:
    """派发离线洞察分析（heavy 队列），findings 落实验行。"""
    exp = await session.get(BacktestExperiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    if exp.status != "done":
        raise HTTPException(status_code=422, detail=f"实验未完成（status={exp.status}）")

    from collector.celery_tasks import analyze_backtest_experiment

    result = analyze_backtest_experiment.apply_async(args=[experiment_id], queue="collector.heavy")
    return {"status": "dispatched", "celery_task_id": result.id}


@router.get("/kline")
async def get_kline(
    session: Annotated[AsyncSession, Depends(get_db)],
    stock_code: str = Query(max_length=12),
    center_date: date = Query(),
    span: int = Query(15, ge=3, le=60),
) -> list[dict[str, Any]]:
    """计划叠加图数据：center_date 前 span 至后 span 个交易日的日 K。"""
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
    # 裁剪到 center 前后各 span 个交易日
    before: list[Any] = [r for r in rows if r["trade_date"] <= center_date][-span:]
    after: list[Any] = [r for r in rows if r["trade_date"] > center_date][:span]
    keep = {r["trade_date"] for r in before + after}
    out = []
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
