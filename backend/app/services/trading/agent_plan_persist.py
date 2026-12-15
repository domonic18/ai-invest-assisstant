"""每日计划落库（缓存行 + 选股/计划两表 upsert + thesis 链路 + agent 分组同步）。

由 ``agent_plan_service`` 在 LLM 校验后调用：``persist_cache_row`` 写
``ai_analysis_result`` 缓存行（同日重跑命中即不再调 LLM），``persist_plan``
upsert 两表并同步 agent 自选分组（选入加入 / 未续选 agent 剔除 / 人工移出
按 Agent 生效不重复选入），并落三步流程的演化链路（方案 #11 §6.3）：新建
thesis 草稿 → 复核作废应用 → 计划挂 thesis_id / max_wait_days→valid_until
→ 同标的同方向旧跨日 pending 被当日新计划替代（双触发缓解）。状态机字段
（cancelled / triggered）不回改。
"""

from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.models.agent_evolution import AgentThesis
from app.models.agent_trading import AgentStockSelection, AgentTradePlan
from app.repositories.review import ai_analysis_repository
from app.services.trading.agent_plan_schemas import AgentDailyPlanContent


async def _ensure_agent_group(session: AsyncSession, agent_key: str) -> Any:
    """agent 自选分组（owner_type='agent'，每 Agent 一组，user_id=NULL）。"""
    from app.models.watchlist import UserWatchlistGroup

    row = await session.scalar(
        select(UserWatchlistGroup).where(
            UserWatchlistGroup.owner_type == "agent",
            UserWatchlistGroup.agent_key == agent_key,
        )
    )
    if row is not None:
        return row
    row = UserWatchlistGroup(
        user_id=None,
        owner_type="agent",
        agent_key=agent_key,
        name="交易 Agent 自选",
        sort_order=999,
        is_default=False,
        ai_review_enabled=False,
    )
    session.add(row)
    await session.flush()
    return row


async def _persist_theses(
    session: AsyncSession,
    *,
    agent_key: str,
    trade_date: date,
    content: AgentDailyPlanContent,
    source_result_id: int,
) -> dict[str, int]:
    """新建 thesis 草稿落库（第三步战术计划的前置意图），返回引用键→id 映射。

    同文本 active 主张已存在时不重复新建（同日 regenerate / LLM 重复主张
    幂等），引用键直接映射既有 id；rationale/失效条件按 JSONB 形状装箱
    （``{"text": ...}`` / ``{"conditions": [...]}``，与读侧 ``.get`` 约定一致）。
    """
    ref_map: dict[str, int] = {}
    for draft in content.theses:
        existing = await session.scalar(
            select(AgentThesis).where(
                AgentThesis.agent_key == agent_key,
                AgentThesis.thesis == draft.thesis,
                AgentThesis.status == "active",
            )
        )
        if existing is not None:
            ref_map[draft.ref] = existing.id
            continue
        valid_until: date | None = None
        if draft.valid_until:
            try:
                valid_until = date.fromisoformat(draft.valid_until)
            except ValueError:
                valid_until = None
        row = AgentThesis(
            agent_key=agent_key,
            direction=draft.direction,
            scope=draft.scope,
            target=draft.target,
            thesis=draft.thesis,
            rationale={"text": draft.rationale, "trade_date": trade_date.isoformat()},
            invalidation_conditions={"conditions": draft.invalidation_conditions},
            valid_until=valid_until,
            status="active",
            source="daily-plan",
            source_result_id=source_result_id,
        )
        session.add(row)
        await session.flush()
        ref_map[draft.ref] = row.id
    return ref_map


async def _apply_thesis_reviews(
    session: AsyncSession,
    *,
    agent_key: str,
    content: AgentDailyPlanContent,
) -> set[int]:
    """第二步复核结论落库：invalidate → 显式作废（理由必填），返回被作废 id 集。

    maintain 不改状态（延续是默认）；目标行已被其他流程收口（非 active）
    时跳过（幂等）。空白作废理由以兜底文案落库，不让确定性落库链路因
    LLM 偷懒而崩。
    """
    from app.services.trading import agent_thesis_service

    invalidated: set[int] = set()
    for review in content.thesis_reviews:
        if review.action != "invalidate":
            continue
        thesis = await session.scalar(
            select(AgentThesis).where(
                AgentThesis.id == review.thesis_id,
                AgentThesis.agent_key == agent_key,
                AgentThesis.status == "active",
            )
        )
        if thesis is None:
            continue
        await agent_thesis_service.invalidate(
            session,
            thesis,
            reason=(review.reason or "").strip() or "复核作废但理由缺失（LLM 空白兜底）",
        )
        invalidated.add(review.thesis_id)
    return invalidated


async def _supersede_replaced_pending(
    session: AsyncSession,
    *,
    agent_key: str,
    trade_date: date,
    content: AgentDailyPlanContent,
) -> int:
    """同标的同方向的旧跨日 pending 计划被当日新计划替代 → expired（双触发
    缓解，方案 #11 §6.2）：不然同一天同一标的同一方向两份计划都在触发集里，
    会重复开仓。"""
    if not content.plans:
        return 0
    pairs = list({(p.stock_code, p.plan_type) for p in content.plans})
    result = await session.execute(
        update(AgentTradePlan)
        .where(
            AgentTradePlan.agent_key == agent_key,
            AgentTradePlan.status == "pending",
            AgentTradePlan.plan_date < trade_date,
            tuple_(AgentTradePlan.stock_code, AgentTradePlan.plan_type).in_(pairs),
        )
        .values(
            status="expired",
            invalid_reason="被当日新计划替代（同标的同方向）",
            updated_at=utc_now(),
        )
    )
    return int(getattr(result, "rowcount", 0) or 0)


async def persist_plan(
    session: AsyncSession,
    *,
    agent_key: str,
    trade_date: date,
    content: AgentDailyPlanContent,
    source_result_id: int,
    price_basis_dates: dict[str, date] | None = None,
) -> dict[str, Any]:
    """upsert 选股/计划两表 + thesis 链路落库 + agent 分组同步（人工移出不覆盖）。

    ``price_basis_dates`` 给每只标的的价位 raw 基准日（来自价格锚点的
    ``last_bar_date``；缺省回退 trade_date）——盘中跨除权比价据此折算。

    Returns:
        演化链路计数（theses_created/theses_invalidated/plans_superseded），
        供任务 metadata 与观测留痕。
    """
    await _ensure_agent_group(session, agent_key)

    new_ref_map = await _persist_theses(
        session,
        agent_key=agent_key,
        trade_date=trade_date,
        content=content,
        source_result_id=source_result_id,
    )
    invalidated_ids = await _apply_thesis_reviews(session, agent_key=agent_key, content=content)
    superseded = await _supersede_replaced_pending(
        session, agent_key=agent_key, trade_date=trade_date, content=content
    )
    # 引用解析表：既有主张引用 = thesis_id 字符串形式，新建主张 = 草稿 ref
    ref_map: dict[str, int] = {
        **{str(r.thesis_id): r.thesis_id for r in content.thesis_reviews},
        **new_ref_map,
    }
    from app.services.market import trade_calendar_service

    selection_ids: dict[str, int] = {}
    for item in content.selections:
        row = await session.scalar(
            select(AgentStockSelection).where(
                AgentStockSelection.agent_key == agent_key,
                AgentStockSelection.trade_date == trade_date,
                AgentStockSelection.stock_code == item.stock_code,
            )
        )
        if row is None:
            row = AgentStockSelection(
                agent_key=agent_key,
                trade_date=trade_date,
                stock_code=item.stock_code,
                reason=item.reason,
                status="active",
            )
            session.add(row)
        else:
            row.reason = item.reason
            row.status = row.status if row.status == "removed" else "active"
            if row.status == "active":
                row.removed_at = None
                row.removed_reason = None
        row.confidence = (
            None if item.confidence is None else Decimal(str(round(item.confidence, 4)))
        )
        row.source_result_id = source_result_id
        await session.flush()
        selection_ids[item.stock_code] = row.id

    # 未续选的既往 active 选股 → agent 剔除（人工移出行不覆盖）
    stale = (
        (
            await session.execute(
                select(AgentStockSelection).where(
                    AgentStockSelection.agent_key == agent_key,
                    AgentStockSelection.status == "active",
                    AgentStockSelection.trade_date < trade_date,
                )
            )
        )
        .scalars()
        .all()
    )
    today_codes = {s.stock_code for s in content.selections}

    for row in stale:
        if row.stock_code in today_codes:
            continue
        row.status = "removed"
        row.removed_at = utc_now()
        row.removed_reason = "agent"

    theses_created = len(new_ref_map)
    for plan_item in content.plans:
        plan_row = await session.scalar(
            select(AgentTradePlan).where(
                AgentTradePlan.agent_key == agent_key,
                AgentTradePlan.plan_date == trade_date,
                AgentTradePlan.stock_code == plan_item.stock_code,
                AgentTradePlan.plan_type == plan_item.plan_type,
            )
        )
        if plan_row is None:
            plan_row = AgentTradePlan(
                agent_key=agent_key,
                plan_date=trade_date,
                stock_code=plan_item.stock_code,
                plan_type=plan_item.plan_type,
                status="active",
            )
            session.add(plan_row)
        plan_row.strategy = plan_item.strategy
        plan_row.buy_zone_low = (
            None if plan_item.buy_zone_low is None else Decimal(str(plan_item.buy_zone_low))
        )
        plan_row.buy_zone_high = (
            None if plan_item.buy_zone_high is None else Decimal(str(plan_item.buy_zone_high))
        )
        plan_row.target_price = (
            None if plan_item.target_price is None else Decimal(str(plan_item.target_price))
        )
        plan_row.stop_loss = Decimal(str(plan_item.stop_loss))
        plan_row.position_pct = Decimal(str(plan_item.position_pct))
        plan_row.basis = plan_item.basis
        # 价位的 raw 基准日：锚点末柱日（live=plan_date，回放=前一交易日），
        # 无锚点则回退 plan_date——盘中据此按除权因子折算价位
        plan_row.price_basis_date = (price_basis_dates or {}).get(
            plan_item.stock_code
        ) or trade_date
        plan_row.raw = content.model_dump(mode="json")
        # thesis 链路（方案 #11 §6.2）：引用解析 + 等待窗口换算；thesis_ref 与
        # max_wait_days 均为 null = 纯日内计划（兼容红线，行为与历史一致）
        plan_row.thesis_id = (
            ref_map.get(plan_item.thesis_ref) if plan_item.thesis_ref is not None else None
        )
        plan_row.max_wait_days = plan_item.max_wait_days
        plan_row.valid_until = (
            await trade_calendar_service.advance_trading_days(
                session, trade_date, plan_item.max_wait_days
            )
            if plan_item.max_wait_days
            else None
        )
        # 人工 cancelled / 已触发的状态机字段不回改；当日未触发的 expired 可被重新生成复活
        if plan_row.status == "expired":
            plan_row.status = "active"
        # 挂靠主张已被本次复核作废：计划当场不生效（尾盘/盘前兜底之外的确定性收口）
        if (
            plan_row.thesis_id in invalidated_ids
            and plan_row.status in ("active", "pending")
        ):
            plan_row.status = "expired"
            plan_row.invalid_reason = (
                f"挂靠主张 thesis#{plan_row.thesis_id} 已被本次复核作废，计划不生效"
            )
        if plan_item.plan_type == "buy":
            plan_row.selection_id = (
                selection_ids.get(plan_item.stock_code) or plan_row.selection_id
            )
    await session.commit()
    return {
        "theses_created": theses_created,
        "theses_invalidated": len(invalidated_ids),
        "plans_superseded": superseded,
    }


async def persist_cache_row(
    session: AsyncSession,
    *,
    skill_id: str,
    input_hash: str,
    content: AgentDailyPlanContent,
    meta: dict[str, Any] | None = None,
) -> int:
    """写入 LLM 结果缓存行（``ai_analysis_result``），返回行 id 供选股回填。

    meta 携带 run_structured 回填的 model_name/latency_ms（D35 修复历史
    model=None/latency_ms=0 丢失），缺失时回退 None/0。
    """
    meta = meta or {}
    return await ai_analysis_repository.insert_result(
        session,
        skill_id=skill_id,
        input_hash=input_hash,
        prompt_id=skill_id,
        model=meta.get("model_name"),
        structured=content.model_dump(mode="json"),
        latency_ms=int(meta.get("latency_ms") or 0),
        status="success",
    )
