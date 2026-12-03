"""回放回测管理端 API（docs/arch/12-agent-replay-backtest.md §4.6）。

薄路由：参数校验与响应转换；查询与编排在 services/backtest/query_service。
"""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants.pagination import DEFAULT_PAGE, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.dependencies import get_current_admin_user, get_db
from app.schemas.backtest import (
    BacktestBenchmarkOut,
    BacktestDayLogOut,
    BacktestExperimentCreate,
    BacktestExperimentCreateResponse,
    BacktestExperimentDetail,
    BacktestExperimentOut,
)
from app.schemas.stock import PaginatedResponse
from app.services.backtest import query_service
from app.services.backtest.query_service import (
    KLINE_DEFAULT_SPAN,
    KLINE_MAX_SPAN,
    KLINE_MIN_SPAN,
)

router = APIRouter(dependencies=[Depends(get_current_admin_user)])


@router.get("/experiments", response_model=PaginatedResponse)
async def list_experiments(
    session: Annotated[AsyncSession, Depends(get_db)],
    page: int = Query(DEFAULT_PAGE, ge=1),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    status: str | None = None,
) -> PaginatedResponse:
    items, total = await query_service.list_experiments(
        session, page=page, page_size=page_size, status=status
    )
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
    exp, logs = await query_service.get_experiment_detail(session, experiment_id)
    detail = BacktestExperimentDetail.model_validate(exp)
    detail.day_logs = [BacktestDayLogOut.model_validate(log) for log in logs]
    return detail


@router.get("/benchmarks", response_model=list[BacktestBenchmarkOut])
async def list_benchmarks(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> list[BacktestBenchmarkOut]:
    return [
        BacktestBenchmarkOut.model_validate(b) for b in await query_service.list_benchmarks(session)
    ]


@router.post("/experiments", response_model=BacktestExperimentCreateResponse)
async def create_experiment(
    body: BacktestExperimentCreate,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> BacktestExperimentCreateResponse:
    experiment_id, celery_task_id = await query_service.create_and_dispatch(
        session,
        name=body.name,
        benchmark=body.benchmark,
        window_start=body.window_start,
        window_end=body.window_end,
        hypothesis=body.hypothesis,
        repeat=body.repeat,
    )
    return BacktestExperimentCreateResponse(
        experiment_id=experiment_id, status="dispatched", celery_task_id=celery_task_id
    )


@router.post("/experiments/{experiment_id}/analyze")
async def analyze_experiment(
    experiment_id: int,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str | None]:
    celery_task_id = await query_service.dispatch_analysis(session, experiment_id)
    return {"status": "dispatched", "celery_task_id": celery_task_id}


@router.get("/kline")
async def get_kline(
    session: Annotated[AsyncSession, Depends(get_db)],
    stock_code: str = Query(max_length=12),
    center_date: date = Query(),
    span: int = Query(KLINE_DEFAULT_SPAN, ge=KLINE_MIN_SPAN, le=KLINE_MAX_SPAN),
) -> list[dict[str, object]]:
    return await query_service.get_kline(
        session, stock_code=stock_code, center_date=center_date, span=span
    )
