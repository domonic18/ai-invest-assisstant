"""交易 Agent 选股与交易计划 ORM 模型（批次 7，plan §10.1；多 Agent 基座 D23）。

agent_stock_selection 是选股依据真相源（复盘「选股对错」归因输入 +
人工移出干预记录）；agent_trade_plan 是盘中条件触发执行的真相源
（批次 8 执行服务读表推进状态机）；agent_trade_plan_amendment 是盘中
校准修正单留痕（§11.5，adjust 生效推计划 version 自增）；agent_memory
是 Agent 自有迭代经验（复盘沉淀 + 手动沉淀，反哺每日计划 prompt；
方法论基座由 KB 直读注入，见 ``agent_methodology``，方案 A 分层定版）。
各表均以 agent_key 维度隔离（trading_agent.agent_key，FK 见迁移）。
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import utc_now
from app.core.database import Base


class AgentStockSelection(Base):
    """交易 Agent 每日选股清单（选入/移出与依据的真相源）。"""

    __tablename__ = "agent_stock_selection"
    __table_args__ = (
        UniqueConstraint(
            "agent_key",
            "trade_date",
            "stock_code",
            name="uq_agent_stock_selection_agent_date_code",
        ),
        Index("idx_agent_stock_selection_code", "stock_code", "trade_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)  # 归属 Agent，FK 见迁移
    trade_date: Mapped[date] = mapped_column(Date, nullable=False)
    stock_code: Mapped[str] = mapped_column(String(10), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    source_result_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    removed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    removed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class AgentTradePlan(Base):
    """交易 Agent 每日交易计划（盘中条件触发执行的真相源）。

    状态机：active → triggered（已触发下单）→ executed（已成交）/ failed
    （委托未成交：撤单/拒单）/ expired（当日未触发）/ cancelled（人工取消）
    / invalid（首 tick 体检判定的结构性脱锚死单）。

    跨日存续（方案 #11 §6.2/§13）：带 thesis_id 或 max_wait_days 的计划尾盘
    未触发 → pending（等待触发），可跨日直至 valid_until；pending 仍可被
    tick 触发。无 thesis_id 且无 max_wait_days 的计划视为日内计划，行为与
    历史完全一致（尾盘 expired）。
    """

    __tablename__ = "agent_trade_plan"
    __table_args__ = (
        UniqueConstraint(
            "agent_key",
            "plan_date",
            "stock_code",
            "plan_type",
            name="uq_agent_trade_plan_agent_date_code_type",
        ),
        Index("idx_agent_trade_plan_status", "status", "plan_date"),
        Index("idx_agent_trade_plan_valid_until", "status", "valid_until"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)  # 归属 Agent，FK 见迁移
    plan_date: Mapped[date] = mapped_column(Date, nullable=False)
    stock_code: Mapped[str] = mapped_column(String(10), nullable=False)
    plan_type: Mapped[str] = mapped_column(String(8), nullable=False)
    strategy: Mapped[str] = mapped_column(Text, nullable=False)
    buy_zone_low: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    buy_zone_high: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    stop_loss: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    position_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    selection_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    basis: Mapped[str] = mapped_column(Text, nullable=False)
    #: 计划价位的 raw 基准日（价位所属价格基准；跨除权须按 k 折算到当日）
    price_basis_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 计划版本号：盘中校准 adjust 生效即自增（tick 无状态重读自然感知，§11.5）
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    triggered_cl_ord_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    triggered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: 终态原因：status='invalid' 时为死单体检的结构性脱锚；pending 计划被
    #: 预检/尾盘收口为 expired 时为跨日超期或关联主张失效的说明
    invalid_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 意图挂载：所属 thesis（可空——无意图支撑的日内计划允许存在）
    thesis_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: 跨日等待截止日（pending 计划超此日未触发 → expired）
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 最长等待交易日数（生成时与 valid_until 二选一或并用，服务层换算）
    max_wait_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class AgentTradePlanAmendment(Base):
    """盘中计划校准修正单（§11.5，D22）：慢模型对当日计划的修正与留痕。

    一行 = 一次校准窗口（早盘 1020 / 午盘 1320）对一只标的的一次表态：
    action ∈ maintain/adjust/cancel/add；status 记录生效路径——applied 已
    落计划（adjust 推 version 自增 / cancel 置 cancelled / add 建新计划，
    new_plan_id 关联）、shadow 影子模式仅留痕、rejected 被确定性硬校验
    拒绝（reject_reason 留痕，校准不是风控旁路）。
    """

    __tablename__ = "agent_trade_plan_amendment"
    __table_args__ = (
        UniqueConstraint(
            "agent_key",
            "plan_date",
            "window",
            "stock_code",
            name="uq_agent_trade_plan_amendment_agent_date_window_code",
        ),
        Index("idx_agent_trade_plan_amendment_plan", "plan_id"),
        {
            "comment": "盘中计划校准修正单：慢模型读观察报告对当日计划的修正留痕"
            "（见 docs/arch/10-simulated-trading.md §8）"
        },
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)  # 归属 Agent，FK 见迁移
    plan_date: Mapped[date] = mapped_column(Date, nullable=False)
    #: 校准窗口：'1020'（早盘）/ '1320'（午盘）
    window: Mapped[str] = mapped_column(String(8), nullable=False)
    stock_code: Mapped[str] = mapped_column(String(12), nullable=False)
    plan_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # FK 见迁移
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    new_buy_zone_low: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    new_buy_zone_high: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    new_target_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    new_stop_loss: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    new_position_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2), nullable=True)
    #: applied（已生效）/ shadow（影子留痕未生效）/ rejected（硬校验拒绝）
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_plan_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # FK 见迁移
    model_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class AgentMemory(Base):
    """交易 Agent 自有迭代经验（不经 KB）：复盘沉淀 + 手动沉淀。

    方法论基座由 KB 直读注入（``agent_methodology``），本表只装经验层。
    status='active' 条目由每日计划生成服务注入 prompt（条数上限截断）；
    停用 = archived（不物理删除，保留归因链路）；复盘沉淀条目按
    (source_result_id, title) 幂等。

    双域扩展（方案 #11 §4.2）：domain 区分 trading_discipline（交易纪律，
    现有 discipline/method/lesson 全部归属）与 market_insight（市场洞察，
    大盘复盘沉淀，市场阶段失效可归档）；evidence_ref 关联预测/交易证据，
    供进化报告统计「记忆有效性」。status='candidate' 为待转正候选
    （周度整理评估后转正或丢弃，不参与每日注入）。
    """

    __tablename__ = "agent_memory"
    __table_args__ = (
        UniqueConstraint(
            "agent_key", "source_result_id", "title", name="uq_agent_memory_agent_source_title"
        ),
        Index("idx_agent_memory_status", "status", "mem_type"),
        Index("idx_agent_memory_domain", "agent_key", "domain", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_key: Mapped[str] = mapped_column(String(32), nullable=False)  # 归属 Agent，FK 见迁移
    mem_type: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    #: 记忆域：trading_discipline（默认，存量行由迁移回填）/ market_insight
    domain: Mapped[str] = mapped_column(
        String(24), nullable=False, default="trading_discipline"
    )
    #: 关联证据引用（预测台账行 id / 复盘行 id 等），供记忆有效性统计
    evidence_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: status='archived' 时的停用原因（周度整理自动判定或人工填写，UI 展示）
    archived_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_result_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )
