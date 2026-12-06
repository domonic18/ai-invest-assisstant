"""回放回测 admin API schema（docs/arch/12-agent-replay-backtest.md §4.6）。"""

from datetime import date, datetime
from typing import Any

from app.schemas.base import CamelModel


class BacktestBenchmarkOut(CamelModel):
    id: int
    name: str
    description: str | None = None
    window_start: date
    window_end: date
    anchors: list[dict[str, Any]] = []
    enabled: bool = True
    notes: str | None = None


class BacktestExperimentOut(CamelModel):
    id: int
    name: str
    benchmark_id: int | None = None
    window_start: date
    window_end: date
    hypothesis: str | None = None
    agent_version: str | None = None
    status: str
    score_summary: dict[str, Any] | None = None
    conclusion: str | None = None
    error_msg: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class BacktestDayLogOut(CamelModel):
    id: int
    trade_date: date
    step: str
    status: str
    metrics: dict[str, Any] = {}


class BacktestExperimentDetail(BacktestExperimentOut):
    day_logs: list[BacktestDayLogOut] = []


class BacktestExperimentCreate(CamelModel):
    name: str
    benchmark: str | None = None
    window_start: date | None = None
    window_end: date | None = None
    hypothesis: str | None = None
    repeat: int = 1  # N 次重放（LLM 非确定性，取指标分布）


class BacktestExperimentCreateResponse(CamelModel):
    experiment_id: int
    status: str
    celery_task_id: str | None = None
