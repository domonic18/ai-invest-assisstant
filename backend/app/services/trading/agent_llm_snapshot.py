"""LLM 决策输入快照服务（方案 #11 §9.2：审计 / 可重放）。

复盘与计划生成每次 LLM 调用成功后追加一行完整输入快照——任何一次决策都可
回答「当时 Agent 看到了什么、依据哪条记忆」；既是排障基础，也是外环修订
提案的证据链来源。追加写、fail-soft（快照失败不阻塞主链路）；
90 天滚动清理挂在 19:15 记忆整理任务。
"""

from datetime import date, timedelta

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.models.agent_evolution import AgentLLMInputSnapshot

logger = structlog.get_logger(__name__)

#: 快照保留天数（滚动清理）
SNAPSHOT_RETENTION_DAYS = 90


async def has_snapshot(
    session: AsyncSession, *, agent_key: str, scene: str, trade_date: date
) -> bool:
    """指定 Agent / 场景 / 交易日的快照是否已落库。

    预测登记覆盖率的证据源：登记流程执行成功即有快照行
    （含「显式无可验证预测」的空登记）。
    """
    stmt = (
        select(AgentLLMInputSnapshot.id)
        .where(
            AgentLLMInputSnapshot.agent_key == agent_key,
            AgentLLMInputSnapshot.scene == scene,
            AgentLLMInputSnapshot.trade_date == trade_date,
        )
        .limit(1)
    )
    row = (await session.execute(stmt)).first()
    return row is not None


async def record_snapshot(
    session: AsyncSession,
    *,
    trade_date: date,
    agent_key: str,
    scene: str,
    prompt: str,
    model: str | None = None,
    system_prompt: str | None = None,
    output: dict | list | None = None,
    latency_ms: int | None = None,
) -> None:
    """追加一行输入快照（独立事务提交，fail-soft）。

    审计表不参与主链路事务：失败只告警，绝不影响复盘/计划生成。
    """
    try:
        session.add(
            AgentLLMInputSnapshot(
                trade_date=trade_date,
                agent_key=agent_key,
                scene=scene,
                model=model,
                system_prompt=system_prompt,
                prompt=prompt,
                output=output,
                latency_ms=latency_ms,
            )
        )
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "llm_input_snapshot_failed",
            agent_key=agent_key,
            scene=scene,
            trade_date=trade_date.isoformat(),
            error=f"{type(exc).__name__}: {exc}",
        )


async def purge_before(session: AsyncSession, *, keep_days: int = SNAPSHOT_RETENTION_DAYS) -> int:
    """清理 keep_days 天前的快照行（19:15 记忆整理任务调用），返回删除行数。"""
    cutoff = utc_now() - timedelta(days=keep_days)
    stmt = delete(AgentLLMInputSnapshot).where(AgentLLMInputSnapshot.created_at < cutoff)
    result = await session.execute(stmt)
    await session.commit()
    return int(getattr(result, "rowcount", 0) or 0)
