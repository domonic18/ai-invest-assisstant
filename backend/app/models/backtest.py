"""回放回测域 ORM 模型（方案 #12，docs/arch/12-agent-replay-backtest.md §4.3）。

实验元数据落 public（跨实验查询/可视化），实验运行期数据落独立 schema
``backtest_exp_<id>``（search_path 隔离，跑完即弃，结构化输出摘要固化进
backtest_day_log.metrics）。backtest_benchmark 是考题集：代表性历史窗口 +
机械可判的行为锚点，供 Agent 提示词/方法论变更后回归验证。
"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import utc_now
from app.core.database import Base


class BacktestBenchmark(Base):
    """考题：代表性历史窗口 + 期望行为锚点（机械可判定）。"""

    __tablename__ = "backtest_benchmark"
    __table_args__ = (UniqueConstraint("name", name="uq_backtest_benchmark_name"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str | None] = mapped_column(Text)
    window_start: Mapped[date] = mapped_column(Date)
    window_end: Mapped[date] = mapped_column(Date)
    # 锚点 DSL：[{id, type, params, expect}]；M1 支持
    # regime_phase_never_contains / no_buy_plans_on 两类
    anchors: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    enabled: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, server_default=text("now()")
    )


class BacktestExperiment(Base):
    """一次回放实验：窗口 × Agent 版本 × LLM 配置的运行与评分记录。"""

    __tablename__ = "backtest_experiment"
    __table_args__ = (
        Index("idx_backtest_experiment_status", "status"),
        Index("idx_backtest_experiment_benchmark", "benchmark_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    benchmark_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("backtest_benchmark.id"), nullable=True
    )
    window_start: Mapped[date] = mapped_column(Date)
    window_end: Mapped[date] = mapped_column(Date)
    hypothesis: Mapped[str | None] = mapped_column(Text)
    agent_version: Mapped[str | None] = mapped_column(String(128))
    llm_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default=text("'pending'")
    )
    score_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    findings: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    conclusion: Mapped[str | None] = mapped_column(Text)
    error_msg: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, server_default=text("now()")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BacktestDayLog(Base):
    """实验逐日步骤摘要（自包含：schema 弃后仍可完整可视化）。"""

    __tablename__ = "backtest_day_log"
    __table_args__ = (
        UniqueConstraint("experiment_id", "trade_date", "step", name="uq_backtest_day_log"),
        Index("idx_backtest_day_log_experiment", "experiment_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    experiment_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("backtest_experiment.id"))
    trade_date: Mapped[date] = mapped_column(Date)
    step: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), default="ok")
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, server_default=text("now()")
    )
