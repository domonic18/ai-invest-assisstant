"""Agent 进化域 ORM 模型（方案 #11，docs/arch/11-agent-memory-evolution.md §7/§9.2）。

agent_prediction_ledger 是预测登记与回溯结算的真相源（进化内环：18:35 复盘
登记 T 日预测，规则引擎在 T+verify_window_days 结算 hit/miss/partial——结算
不经 LLM，作为对冲「Agent 读自己结论」自我强化偏见的外部证据源）；
agent_llm_input_snapshot 是每次 LLM 决策的完整输入快照（审计 / 可重放 /
外环修订提案的证据链，90 天滚动保留）。
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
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


class AgentMarketRegime(Base):
    """市场阶段（Market Regime）状态机（感知层，方案 §5.1）。

    全局单例：任意时刻至多一行 active（partial unique 钉死）。周度行情复盘
    重判（主判）；18:35 复盘与 19:30 计划只做增量核对 / 复核，不改状态。
    演化链表：prev_regime_id 指向被替代（superseded）的前任。
    """

    __tablename__ = "agent_market_regime"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'superseded', 'invalidated')",
            name="ck_agent_market_regime_status",
        ),
        Index(
            "uq_agent_market_regime_active",
            "status",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index("idx_agent_market_regime_started", "started_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: 结构化大类（如 downtrend / bounce / range / uptrend，词汇表由技能提示词约定）
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    #: LLM 自由表述（如「下降通道中的政策驱动放量反弹期」）
    phase_label: Mapped[str] = mapped_column(Text, nullable=False)
    #: 进入该阶段的日期
    started_at: Mapped[date] = mapped_column(Date, nullable=False)
    #: active 当前 / superseded 被新判定替代 / invalidated 被证伪
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    #: 进入证据（量能/资金/建制/情绪/技术信号，含数值与来源日期）
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: 转移/证伪条件（如「量能连续 2 日萎缩至 1.5 万亿以下 → 退回下降通道」）
    transfer_conditions: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    #: 产出该判定的复盘行（ai_analysis_result.id）
    source_review_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: 演化链表：前一任 regime
    prev_regime_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class AgentThesis(Base):
    """交易主张（Thesis，战略意图层，方案 §6.2）。

    一行 = 一个带依据与失效条件的中期观点；战术计划挂 thesis_id 继承意图。
    作废必须显式写 invalidated_reason（复盘侧验证作废理由是否事后成立）。
    """

    __tablename__ = "agent_thesis"
    __table_args__ = (
        CheckConstraint(
            "direction IN ('long', 'short', 'neutral')",
            name="ck_agent_thesis_direction",
        ),
        CheckConstraint(
            "scope IN ('market', 'sector', 'stock')",
            name="ck_agent_thesis_scope",
        ),
        CheckConstraint(
            "status IN ('active', 'superseded', 'invalidated', 'expired')",
            name="ck_agent_thesis_status",
        ),
        Index("idx_agent_thesis_agent_status", "agent_key", "status"),
        Index("idx_agent_thesis_expire", "status", "valid_until"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 多 / 空 / 观望
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    #: 作用对象层级：市场 / 板块 / 个股
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 板块名或个股代码（scope=market 时为空）
    target: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 主张陈述（为什么、预期路径）
    thesis: Mapped[str] = mapped_column(Text, nullable=False)
    #: 依据（regime + 资金 + 建制证据）
    rationale: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: 失效条件（结构化数组，盘前预检与三步流程逐条对照）
    invalidation_conditions: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB, nullable=True
    )
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: active 存续 / superseded 被新主张替代 / invalidated 证伪 / expired 超期
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    #: 作废/替代必须显式写理由（复盘验证其是否事后成立）
    invalidated_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 来源：daily-plan（19:30 三步流程）/ weekly-review / manual
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="daily-plan")
    #: 产出该主张的 ai_analysis_result.id
    source_result_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )
