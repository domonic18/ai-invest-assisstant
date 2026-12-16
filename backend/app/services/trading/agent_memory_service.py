"""交易 Agent 记忆管理服务（plan §12.3：查看 / 编辑 / 停用；多 Agent D23）。

记忆是 Agent 私有资产（不经 KB）：status='active' 条目由每日计划生成服务
注入 prompt（``agent_plan_input._active_memories``）；停用 = archived
（不物理删除，保留归因链路）。批次 9 起复盘 experiences 自动沉淀
（``sediment_experiences``，同标题去重 + 刷时间）与手动沉淀（POST）双路接入。
查询按 agent_key 维度过滤。
"""

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.core.exceptions import NotFoundError
from app.models.agent_trading import AgentMemory

if TYPE_CHECKING:
    from app.services.trading.agent_review_content import ReviewExperience


async def list_memories(
    session: AsyncSession, agent_key: str, *, status: str | None = None
) -> list[AgentMemory]:
    """指定 Agent 的记忆清单（缺省全部状态，按新近度倒序）。"""
    stmt = select(AgentMemory).where(AgentMemory.agent_key == agent_key)
    if status is not None:
        stmt = stmt.where(AgentMemory.status == status)
    stmt = stmt.order_by(AgentMemory.updated_at.desc())
    rows = await session.execute(stmt)
    return list(rows.scalars().all())


async def create_memory(
    session: AsyncSession,
    agent_key: str,
    *,
    title: str,
    body: str,
    mem_type: str,
) -> AgentMemory:
    """手动沉淀一条记忆（source='manual'，立即 active 参与次日计划注入）。

    Raises:
        NotFoundError: agent_key 未注册。
    """
    from app.services.trading import agent_registry

    await agent_registry.get_agent(session, agent_key)
    row = AgentMemory(
        agent_key=agent_key,
        mem_type=mem_type,
        title=title,
        body=body,
        source="manual",
        status="active",
        source_result_id=None,
    )
    session.add(row)
    await session.commit()
    return row


async def sediment_experiences(
    session: AsyncSession,
    agent_key: str,
    *,
    experiences: list["ReviewExperience"],
    source_result_id: int,
) -> int:
    """复盘 experiences 幂等沉淀（批次 9）：同标题去重，新结论覆盖旧结论。

    partial unique ``(agent_key, title) WHERE source='auto'`` 只约束自动沉淀
    行；冲突走 DO UPDATE 刷新 ``body``/``mem_type``/溯源 id 与 ``updated_at``
    （§4.6 同标题由新结论覆盖；仅影响自动行，人工行不受此约束）。不 commit——
    由调用方（复盘服务）与 ai_analysis_result 缓存行同一事务原子提交。

    Returns:
        受影响行数（插入 + 冲突更新合计，记 agent_run summary 用）。
    """
    rows = [
        {
            "agent_key": agent_key,
            "mem_type": item.mem_type,
            "title": item.title.strip()[:128],
            "body": item.body,
            "source": "auto",
            "status": "active",
            "source_result_id": source_result_id,
        }
        for item in experiences
        if item.title.strip() and item.body.strip()
    ]
    if not rows:
        return 0
    insert_stmt = pg_insert(AgentMemory).values(rows)
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[AgentMemory.agent_key, AgentMemory.title],
        index_where=AgentMemory.source == "auto",
        set_={
            "body": insert_stmt.excluded.body,
            "mem_type": insert_stmt.excluded.mem_type,
            "source_result_id": insert_stmt.excluded.source_result_id,
            "updated_at": func.now(),
        },
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


def _insight_evidence_ref(
    source_result_id: int | None, prediction_ids: Any
) -> dict[str, Any]:
    """洞察候选的溯源引用；无有效预测 id 时不写 ``prediction_ids`` 键。

    不写空数组是刻意的：冲突更新走 JSONB 浅合并，写空数组会把此前的证据
    抹掉（候选将永久失去自动转正资格）。
    """
    ref: dict[str, Any] = {"review_ref": source_result_id}
    ids = (
        [v for v in prediction_ids if isinstance(v, int) and not isinstance(v, bool)]
        if isinstance(prediction_ids, list)
        else []
    )
    if ids:
        ref["prediction_ids"] = ids
    return ref


async def sediment_market_insights(
    session: AsyncSession,
    *,
    insights: list[dict[str, Any]],
    source_result_id: int | None,
) -> int:
    """大盘复盘的市场洞察候选沉淀（方案 #11 §5.4，agent_key='market-review'）。

    与 ``sediment_experiences`` 同一幂等模式（partial unique
    ``(agent_key, title) WHERE source='auto'``，冲突刷 body 不动 status），
    差异：domain='market_insight'、status='candidate'（待转正，19:15/周五
    整理评估，不参与每日计划注入——防自我强化偏见闭环）。不 commit，
    由调用方与登记流程同一事务提交。

    ``insights`` 元素可带 ``prediction_ids``（支撑该规律的预测台账行 id）：
    写入 ``evidence_ref`` 供固化轮做「预测证据转正」判定；为空则不写该键，
    冲突更新时保留此前的证据（JSONB 浅合并）。已转正（active）的行不再被
    后续同标题沉淀覆盖。

    Args:
        insights: ``{"title": str, "body": str, "mem_type": str}`` 字典列表。
        source_result_id: 产出复盘行 id（evidence_ref 溯源）。

    Returns:
        受影响行数。
    """
    rows = [
        {
            "agent_key": "market-review",
            "mem_type": (item.get("mem_type") or "method")[:16],
            "title": (item.get("title") or "").strip()[:128],
            "body": item.get("body") or "",
            "source": "auto",
            "status": "candidate",
            "domain": "market_insight",
            "evidence_ref": _insight_evidence_ref(
                source_result_id, item.get("prediction_ids")
            ),
            "source_result_id": source_result_id,
        }
        for item in insights
        if (item.get("title") or "").strip() and (item.get("body") or "").strip()
    ]
    if not rows:
        return 0
    insert_stmt = pg_insert(AgentMemory).values(rows)
    empty_jsonb = func.jsonb_build_object()
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[AgentMemory.agent_key, AgentMemory.title],
        index_where=AgentMemory.source == "auto",
        set_={
            "body": insert_stmt.excluded.body,
            "mem_type": insert_stmt.excluded.mem_type,
            # 浅合并：刷新 review_ref / prediction_ids，保留 promoted_* 等标记键
            "evidence_ref": func.coalesce(AgentMemory.evidence_ref, empty_jsonb).op("||")(
                func.coalesce(insert_stmt.excluded.evidence_ref, empty_jsonb)
            ),
            "source_result_id": insert_stmt.excluded.source_result_id,
            "updated_at": func.now(),
        },
        # 已转正的洞察冻结：后续同标题沉淀不再改写正文与证据
        where=AgentMemory.status != "active",
    )
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def update_memory(
    session: AsyncSession,
    agent_key: str,
    *,
    memory_id: int,
    title: str | None = None,
    body: str | None = None,
    mem_type: str | None = None,
) -> AgentMemory:
    """编辑记忆（标题/正文/类型，未提供字段不变）。

    Raises:
        NotFoundError: 记忆不存在
    """
    row = await session.get(AgentMemory, memory_id)
    if row is None or row.agent_key != agent_key:
        raise NotFoundError(f"记忆 {memory_id} 不存在")
    if title is not None:
        row.title = title
    if body is not None:
        row.body = body
    if mem_type is not None:
        row.mem_type = mem_type
    row.updated_at = utc_now()
    await session.commit()
    return row


async def delete_memory(
    session: AsyncSession, agent_key: str, *, memory_id: int
) -> None:
    """物理删除一条记忆（管理面手动清理；复盘同标题经验下次沉淀会重新生成）。

    Raises:
        NotFoundError: 记忆不存在
    """
    row = await session.get(AgentMemory, memory_id)
    if row is None or row.agent_key != agent_key:
        raise NotFoundError(f"记忆 {memory_id} 不存在")
    await session.delete(row)
    await session.commit()


async def update_memory_status(
    session: AsyncSession, agent_key: str, *, memory_id: int, status: str
) -> AgentMemory:
    """切换 active/archived（停用后次日计划 prompt 不再注入）。

    Raises:
        NotFoundError: 记忆不存在
    """
    row = await session.get(AgentMemory, memory_id)
    if row is None or row.agent_key != agent_key:
        raise NotFoundError(f"记忆 {memory_id} 不存在")
    row.status = status
    row.updated_at = utc_now()
    await session.commit()
    return row
