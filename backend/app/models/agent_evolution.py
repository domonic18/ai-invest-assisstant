"""Agent 进化域 ORM 模型（方案 #11，docs/arch/11-agent-memory-evolution.md §7/§9.2）。

agent_prediction_ledger 是预测登记与回溯结算的真相源（进化内环：18:35 复盘
登记 T 日预测，规则引擎在 T+verify_window_days 结算 hit/miss/partial——结算
不经 LLM，作为对冲「Agent 读自己结论」自我强化偏见的外部证据源）；
agent_llm_input_snapshot 是每次 LLM 决策的完整输入快照（审计 / 可重放 /
外环修订提案的证据链，90 天滚动保留）。
"""

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import utc_now
from app.core.database import Base


class AgentPredictionLedger(Base):
    """预测登记与回溯结算台账（进化内环，方案 §7.1）。

    一行 = 一次可验证预测：T 日复盘产出 → verify_date（T + verify_window_days
    个自然日内的交易日）由规则引擎对照当日实际结算。criteria 为机器可结算
    DSL（``prediction_metrics`` 解析）；登记时即无法 DSL 化的预测直接落
    unverifiable（保留登记、不计入命中率）——宁可不可验证，不虚报命中。
    """

    __tablename__ = "agent_prediction_ledger"
    __table_args__ = (
        UniqueConstraint(
            "trade_date",
            "input_hash",
            name="uq_agent_prediction_ledger_trade_hash",
        ),
        CheckConstraint(
            "status IN ('open', 'settled', 'unverifiable')",
            name="ck_agent_prediction_ledger_status",
        ),
        CheckConstraint(
            "verdict IN ('hit', 'miss', 'partial') OR verdict IS NULL",
            name="ck_agent_prediction_ledger_verdict",
        ),
        Index("idx_agent_prediction_ledger_settle", "status", "verify_date"),
        Index("idx_agent_prediction_ledger_agent_date", "agent_key", "trade_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: 预测产出日（T，产出该预测的复盘交易日）
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    #: 产出 Agent（Phase 1 固定 'market-review'；交易计划预期登记为 Phase 2）
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False, default="market-review")
    #: 预测类型：volume 量能 / turn 拐点 / price 点位 / breadth 涨跌家数 …（命中率按类型分解暴露盲区）
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 自然语言预测描述（事件 / 方向 / 指标阈值）
    prediction: Mapped[str] = mapped_column(Text, nullable=False)
    #: 结算日（T + verify_window_days）
    verify_date: Mapped[date] = mapped_column(Date, nullable=False)
    verify_window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: 机器可结算 DSL：{"metric", "params", "op", "value"}；NULL = 不可机器结算
    criteria: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: open 待结算 / settled 已结算 / unverifiable 不可机器结算
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    #: hit / miss / partial（仅 settled 行非空）
    verdict: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: 结算事实与归因一句话（如「量能 1.42 万亿，较阈值 1.5 万亿差 5%」）
    actual_outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: 产出该预测的复盘行（ai_analysis_result.id）
    review_ref: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: 关联 regime（Phase 2 agent_market_regime 外键预留，本阶段恒空）
    related_regime_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: 幂等键成分：(trade_date, input_hash) 唯一，重跑/重试不重复登记
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class AgentLLMInputSnapshot(Base):
    """LLM 决策完整输入快照（审计 / 可重放，方案 §9.2）。

    每次 LLM 调用成功后追加一行：完整提示词（含输入数据 JSON）+ 输出。
    任何一次计划/复盘都可回答「当时 Agent 看到了什么」——排障基础，
    也是外环修订提案的证据链来源。90 天滚动清理（19:15 记忆整理任务）。
    """

    __tablename__ = "agent_llm_input_snapshot"
    __table_args__ = (
        Index("idx_agent_llm_input_snapshot_key", "agent_key", "scene", "trade_date"),
        Index("idx_agent_llm_input_snapshot_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    #: 归属 Agent（market-review / short-line / …）
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 调用场景：market-daily-review / agent-daily-plan / prediction-extract / memory-consolidation
    scene: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 完整用户提示词原文（含注入的输入数据 JSON）
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    #: 结构化输出（分区文本 / 计划 JSON / 预测数组）
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
