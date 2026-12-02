"""Thesis（交易主张）生命周期服务（方案 #11 §6.2，docs/arch/11-agent-memory-evolution.md）。

战略意图层：一行 = 一个带依据与失效条件的中期观点，战术计划挂
``thesis_id`` 继承意图。状态机：active → superseded（被新主张替代）/
invalidated（证伪作废）/ expired（超 valid_until）。作废必须显式写
invalidated_reason——复盘侧要验证作废理由是否事后成立。

计划侧的跨日存续不在这里：尾盘条件过期见 ``agent_intraday_service``，
开盘前预检见 ``agent_plan_preopen``。
"""

from datetime import date

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.models.agent_evolution import AgentThesis


async def active_theses(session: AsyncSession, *, agent_key: str) -> list[AgentThesis]:
    """该 Agent 当前存续（active）的主张列表（19:30 三步流程逐条复核的输入）。"""
    rows = await session.scalars(
        select(AgentThesis)
        .where(AgentThesis.agent_key == agent_key, AgentThesis.status == "active")
        .order_by(AgentThesis.updated_at.desc())
    )
    return list(rows)


async def theses_by_ids(session: AsyncSession, thesis_ids: set[int]) -> dict[int, AgentThesis]:
    """按 id 集合取主张（尾盘条件过期判意图存活的批量查询）。"""
    if not thesis_ids:
        return {}
    rows = await session.scalars(
        select(AgentThesis).where(AgentThesis.id.in_(thesis_ids))
    )
    return {thesis.id: thesis for thesis in rows}


async def expire_overdue(session: AsyncSession, *, trade_date: date) -> int:
    """active 主张超 valid_until → expired（开盘前预检第一步，确定性规则）。"""
    result = await session.execute(
        update(AgentThesis)
        .where(
            AgentThesis.status == "active",
            AgentThesis.valid_until.isnot(None),
            AgentThesis.valid_until < trade_date,
        )
        .values(
            status="expired",
            invalidated_reason="超过有效期（valid_until）未更新，自动过期",
            updated_at=utc_now(),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def invalidate(session: AsyncSession, thesis: AgentThesis, *, reason: str) -> None:
    """显式作废主张（三步流程复核证伪 / 人工干预），理由必填落 invalidated_reason。"""
    cleaned = reason.strip()
    if not cleaned:
        raise ValueError("作废主张必须显式说明理由（invalidated_reason）")
    thesis.status = "invalidated"
    thesis.invalidated_reason = cleaned
    thesis.updated_at = utc_now()
    await session.flush()
