"""交易计划开盘前预检（方案 #11 §6.2/§13，确定性规则，无 LLM）。

09:26（开盘竞价前）对挂起（pending）计划做两类收口，全部幂等：

1. 关联 thesis 已失效（superseded/invalidated/expired）→ expired，理由
   引用主张的失效原因（意图消失，等待不再有意义）；
2. 超 valid_until 未触发 → expired（跨日等待到限）。

同时把超期的 active thesis 过期（``agent_thesis_service.expire_overdue``）。
兼容红线（arch §13）：只处理显式进入 pending 的跨日计划；纯日内计划
（无 thesis_id 且无 max_wait_days）尾盘即 expired，不经过本预检。
"""

from datetime import date

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.models.agent_evolution import AgentThesis
from app.models.agent_trading import AgentTradePlan
from app.services.trading import agent_thesis_service

_OVERDUE_PLAN_REASON = "跨日等待超 valid_until 未触发，自动过期"


async def run_preopen_check(session: AsyncSession, *, trade_date: date) -> dict[str, int]:
    """执行开盘前预检，返回各类收口计数（调用方负责 commit）。"""
    theses_expired = await agent_thesis_service.expire_overdue(session, trade_date=trade_date)

    dead_plan_count = await _expire_dead_thesis_plans(session)
    overdue_plan_count = await _expire_overdue_plans(session, trade_date=trade_date)

    return {
        "theses_expired": theses_expired,
        "plans_expired_dead_thesis": dead_plan_count,
        "plans_expired_overdue": overdue_plan_count,
    }


async def _expire_dead_thesis_plans(session: AsyncSession) -> int:
    """pending 计划的关联 thesis 已失效 → expired + 引用主张失效理由。"""
    rows = (
        (
            await session.execute(
                select(AgentTradePlan, AgentThesis)
                .join(AgentThesis, AgentThesis.id == AgentTradePlan.thesis_id)
                .where(
                    AgentTradePlan.status == "pending",
                    AgentThesis.status != "active",
                )
            )
        )
        .all()
    )
    for plan, thesis in rows:
        plan.status = "expired"
        plan.invalid_reason = (
            f"关联交易主张已失效（thesis#{thesis.id} status={thesis.status}）："
            f"{(thesis.invalidated_reason or '未说明理由')[:160]}"
        )
        plan.updated_at = utc_now()
    return len(rows)


async def _expire_overdue_plans(session: AsyncSession, *, trade_date: date) -> int:
    """pending 计划超 valid_until → expired（确定性 SQL，不逐行）。"""
    result = await session.execute(
        update(AgentTradePlan)
        .where(
            AgentTradePlan.status == "pending",
            AgentTradePlan.valid_until.isnot(None),
            AgentTradePlan.valid_until < trade_date,
        )
        .values(
            status="expired",
            invalid_reason=_OVERDUE_PLAN_REASON,
            updated_at=utc_now(),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)
