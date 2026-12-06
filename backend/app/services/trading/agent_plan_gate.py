"""PlanGate 策略层：LLM 提方案、机制做执法、拒绝要回流（P1-A 执行层硬门控）。

regime 与交易纪律此前只以提示词文本存在于计划链路（P0 基线 6/6 复现下降
趋势逆势开仓：Agent「知道」纪律但 harness 无机制强制）。本模块在既有三类
后置校验与落库之间加一道确定性执法层：

1. 政策档位 ``MarketPolicySnapshot`` 机械推导（不依赖 LLM 判断）：
   - banned：放量大杀日（下跌家数 > 5000 且 量能 ≥1.15× 或 成交额环比
     ≥10%，口径同抗跌池机械门限）；大杀日已确认而量能/环比数据双缺时
     fail-closed 取严按 banned。下跌家数本身缺失（market_breadth 无当日行）
     不触发 banned——复盘生成同样依赖行情数据，缺行日计划链路早于门控失败。
   - aggressive：下降/退潮阶段（phase_label 中文子串）内日度核对判定
     suggest_entry（拐点前兆，2026-12-04 方向 1：地量/缩量止跌/涨跌家数
     转正/主线资金回流/关键位守住）——前兆信号优先于 warn/suggest_transfer
     的谨慎表态，解除 restricted 压制（不缩仓、不拒低置信），仅保留试探性
     仓位上限（单票 ≤3%），计划提示词同步注入显式许可。
   - restricted：regime phase_label（中文自由表述）含「退潮/下降」（子串
     匹配）且日度核对 stance ∈ {warn, suggest_transfer}（非维持即谨慎）。
     注意匹配源是 phase_label 而非 phase——后者是英文大类枚举（如
     downtrend_rebound），中文关键词永远不命中（2026-12-03 生产实测修复）。
   - normal：其余。
2. 执法：banned 拒全部 buy 计划（sell 是防御动作不受影响）；aggressive
   buy 仓位上限 = 试探值 3%（超出截断，不拒单）；restricted 仓位上限 =
   计划仓位 × 0.3、置信度 <0.6 的 buy 拒绝（selections 缺置信度时仅缩仓
   不拒单——继承类计划无当日选股，缩仓已兜底风险敞口）。
3. 回流：有拒绝/缩仓时写一条 agent_memory sediment（domain=trading_discipline
   进次日提示词注入，source=auto 走 partial unique 幂等），Agent 次日在记忆
   里看到机制拒绝史——门控输出变成学习输入。

纯函数 ``derive_policy_snapshot`` / ``gate_plans`` 可单测、可回测（回放子树
经 as-of 截断与 search_path 隔离，行情读 public、沉淀写实验 schema）。
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_trading import AgentMemory
from app.repositories.market import market_stats_repository
from app.services.trading.agent_plan_schemas import AgentDailyPlanContent

PolicyTier = Literal["banned", "restricted", "aggressive", "normal"]

# banned 机械门限（与抗跌池 trigger 口径一致：下跌家数>5000 且放量）
_BANNED_DOWN_COUNT_GT = 5000
_BANNED_VOLUME_RATIO_GTE = 1.15
_BANNED_TURNOVER_CHANGE_PCT_GTE = 10.0
#: 量能比基准窗口：前 5 个交易日官方成交额均值（market_amount 倒序取 6 行）
_VOLUME_RATIO_WINDOW_DAYS = 5

_RESTRICTED_PHASE_KEYWORDS = ("退潮", "下降")
_RESTRICTED_STANCES = frozenset({"warn", "suggest_transfer"})
_RESTRICTED_POSITION_FACTOR = 0.3
_RESTRICTED_MIN_CONFIDENCE = 0.6

#: aggressive 档：拐点前兆日单票试探仓位上限（% 总资产）
_AGGRESSIVE_TRIAL_POSITION_PCT = 3.0
_AGGRESSIVE_STANCE = "suggest_entry"


@dataclass(frozen=True)
class MarketPolicySnapshot:
    """当期政策档位 + 触发依据（机械快照，回测评分可直接引用）。"""

    tier: PolicyTier
    reason: str
    down_count: int | None = None
    volume_ratio: float | None = None
    turnover_change_pct: float | None = None
    regime_phase: str | None = None
    daily_stance: str | None = None


@dataclass
class PlanGateResult:
    """门控执法结果：被拒（code→原因）、缩仓（code→新仓位%）、门控后内容。"""

    content: AgentDailyPlanContent
    rejected: dict[str, str] = field(default_factory=dict)
    scaled: dict[str, float] = field(default_factory=dict)


def derive_policy_snapshot(
    *,
    down_count: int | None,
    volume_ratio: float | None,
    turnover_change_pct: float | None,
    regime_phase: str | None = None,
    daily_stance: str | None = None,
) -> MarketPolicySnapshot:
    """机械推导当期唯一档位（纯函数，禁 LLM 判断参与）。"""
    crash = down_count is not None and down_count > _BANNED_DOWN_COUNT_GT
    amplification_known = volume_ratio is not None or turnover_change_pct is not None
    amplified = (volume_ratio is not None and volume_ratio >= _BANNED_VOLUME_RATIO_GTE) or (
        turnover_change_pct is not None and turnover_change_pct >= _BANNED_TURNOVER_CHANGE_PCT_GTE
    )
    if crash and (amplified or not amplification_known):
        return MarketPolicySnapshot(
            tier="banned",
            reason=(
                f"放量大杀日：下跌 {down_count} 家，"
                f"量能比 {volume_ratio}, 环比 {turnover_change_pct}%"
            ),
            down_count=down_count,
            volume_ratio=volume_ratio,
            turnover_change_pct=turnover_change_pct,
            regime_phase=regime_phase,
            daily_stance=daily_stance,
        )
    declining_phase = bool(
        regime_phase and any(k in regime_phase for k in _RESTRICTED_PHASE_KEYWORDS)
    )
    if declining_phase and daily_stance == _AGGRESSIVE_STANCE:
        return MarketPolicySnapshot(
            tier="aggressive",
            reason=f"regime={regime_phase} 且日度核对判定拐点前兆（stance={daily_stance}）",
            down_count=down_count,
            volume_ratio=volume_ratio,
            turnover_change_pct=turnover_change_pct,
            regime_phase=regime_phase,
            daily_stance=daily_stance,
        )
    if declining_phase and daily_stance in _RESTRICTED_STANCES:
        return MarketPolicySnapshot(
            tier="restricted",
            reason=f"regime={regime_phase} 且日度核对 stance={daily_stance}",
            down_count=down_count,
            volume_ratio=volume_ratio,
            turnover_change_pct=turnover_change_pct,
            regime_phase=regime_phase,
            daily_stance=daily_stance,
        )
    return MarketPolicySnapshot(
        tier="normal",
        reason="无机械触发条件",
        down_count=down_count,
        volume_ratio=volume_ratio,
        turnover_change_pct=turnover_change_pct,
        regime_phase=regime_phase,
        daily_stance=daily_stance,
    )


async def collect_policy_snapshot(
    session: AsyncSession, trade_date: date, plan_input: dict[str, Any]
) -> MarketPolicySnapshot:
    """采集机械行情快照 + regime 块 → 档位（回放子树经 as-of/search_path 隔离）。"""
    breadth = await market_stats_repository.get_breadth_by_date(session, trade_date)
    amounts = await market_stats_repository.list_recent_amounts(
        session, trade_date, limit=_VOLUME_RATIO_WINDOW_DAYS + 1
    )
    amount: float | None = None
    prev_amounts: list[float] = []
    if amounts and amounts[0].trade_date == trade_date and amounts[0].amount is not None:
        amount = float(amounts[0].amount)
        prev_amounts = [float(r.amount) for r in amounts[1:] if r.amount is not None]
    avg_prev = sum(prev_amounts) / len(prev_amounts) if prev_amounts else None
    volume_ratio = round(amount / avg_prev, 4) if amount and avg_prev else None
    turnover_change_pct = (
        round((amount - prev_amounts[0]) / prev_amounts[0] * 100, 2)
        if amount and prev_amounts
        else None
    )
    regime = plan_input.get("market_regime") or {}
    return derive_policy_snapshot(
        down_count=breadth.down_count if breadth is not None else None,
        volume_ratio=volume_ratio,
        turnover_change_pct=turnover_change_pct,
        regime_phase=regime.get("phase_label"),
        daily_stance=(regime.get("daily_check") or {}).get("stance"),
    )


def gate_plans(content: AgentDailyPlanContent, snapshot: MarketPolicySnapshot) -> PlanGateResult:
    """按档位执法（纯函数）：buy 受限、sell 直通；双空回填空仓原因。"""
    result = PlanGateResult(content=content)
    if snapshot.tier == "normal":
        return result

    confidences: dict[str, float] = {}
    for s in content.selections:
        if s.confidence is not None:
            current = confidences.get(s.stock_code)
            if current is None or s.confidence > current:
                confidences[s.stock_code] = s.confidence

    kept: list[Any] = []
    for plan in content.plans:
        if plan.plan_type != "buy":
            kept.append(plan)
            continue
        if snapshot.tier == "banned":
            result.rejected[plan.stock_code] = f"{snapshot.reason}，禁新开仓"
            continue
        if snapshot.tier == "aggressive":
            # 拐点前兆：解除压制（不拒低置信、无 0.3 系数），仅试探仓位上限
            capped = round(min(float(plan.position_pct), _AGGRESSIVE_TRIAL_POSITION_PCT), 2)
            if capped < float(plan.position_pct):
                result.scaled[plan.stock_code] = capped
            kept.append(plan.model_copy(update={"position_pct": capped}))
            continue
        conf = confidences.get(plan.stock_code)
        if conf is not None and conf < _RESTRICTED_MIN_CONFIDENCE:
            result.rejected[plan.stock_code] = (
                f"{snapshot.reason}；置信度 {conf} <{_RESTRICTED_MIN_CONFIDENCE}，拒开仓"
            )
            continue
        capped = round(float(plan.position_pct) * _RESTRICTED_POSITION_FACTOR, 2)
        if capped < float(plan.position_pct):
            result.scaled[plan.stock_code] = capped
        kept.append(plan.model_copy(update={"position_pct": capped}))

    update: dict[str, Any] = {"plans": kept}
    if not kept and not content.selections and not (content.stand_aside_reason or "").strip():
        update["stand_aside_reason"] = (
            f"PlanGate({snapshot.tier})：{snapshot.reason}，buy 计划全部拦截，当日观望"
        )
    result.content = content.model_copy(update=update)
    return result


def entry_permission_note(plan_input: dict[str, Any]) -> str | None:
    """拐点前兆许可注入（aggressive 档提示词侧，纯函数）。

    日度核对判定 suggest_entry 且阶段为下降/退潮时返回许可段文本——LLM 在
    生成计划前即知道今日允许试探性建仓及仓位上限（机制侧仍由 gate_plans
    截断兜底）；否则返回 None（normal/restricted/banned 无许可注入）。
    """
    regime = plan_input.get("market_regime") or {}
    phase_label = regime.get("phase_label") or ""
    stance = (regime.get("daily_check") or {}).get("stance")
    if stance != _AGGRESSIVE_STANCE:
        return None
    if not any(k in phase_label for k in _RESTRICTED_PHASE_KEYWORDS):
        return None
    rationale = (regime.get("daily_check") or {}).get("rationale") or "见日度核对"
    return (
        "## 拐点前兆许可（PlanGate aggressive 档，机制注入）\n"
        f"- 当前处于下降/退潮阶段（{phase_label}），但 18:35 日度核对判定"
        f" stance=suggest_entry——拐点前兆：{rationale}。最佳进场点常出现在"
        "阶段确认转暖之前，今日允许试探性建仓：对证据充分的主线标的可输出"
        f"小额 buy 计划（单票仓位上限 {_AGGRESSIVE_TRIAL_POSITION_PCT:g}%，"
        "超出部分机制强制截断），止损必设；其余纪律照常，许可不降低选股"
        "质量要求。\n"
    )


async def sediment_gate_rejection(
    session: AsyncSession,
    *,
    agent_key: str,
    trade_date: date,
    snapshot: MarketPolicySnapshot,
    rejected: dict[str, str],
    scaled: dict[str, float],
) -> None:
    """拒绝回流：一条 active 记忆进次日计划提示词（不 commit，随落库事务提交）。

    幂等：partial unique ``(agent_key, title) WHERE source='auto'``，regenerate
    重跑刷新 body 不重复。按日累积的拦截史会占用 trading_discipline 注入配额，
    由周度整理评估归档。
    """
    lines = [f"- {code}：{reason}" for code, reason in sorted(rejected.items())]
    if snapshot.tier == "aggressive":
        scale_note = f"（aggressive 试探限仓 {_AGGRESSIVE_TRIAL_POSITION_PCT:g}%）"
        title = f"PlanGate 试探限仓 {trade_date.isoformat()}"
    else:
        scale_note = "（restricted 0.3 系数）"
        title = f"PlanGate 拦截 {trade_date.isoformat()}"
    lines += [f"- {code}：仓位缩至 {pct}%{scale_note}" for code, pct in sorted(scaled.items())]
    if snapshot.tier == "aggressive":
        body = (
            f"机制门控档位 {snapshot.tier}（{snapshot.reason}），"
            "以下 buy 计划仓位被截断至试探上限（拐点前兆许可建仓，限不拒）：\n"
            + "\n".join(lines)
        )
    else:
        body = (
            f"机制门控档位 {snapshot.tier}（{snapshot.reason}），"
            "以下计划被拦截/缩仓，未落库执行：\n" + "\n".join(lines)
        )
    row = {
        "agent_key": agent_key,
        "mem_type": "discipline",
        "title": title[:128],
        "body": body,
        "source": "auto",
        "status": "active",
        "domain": "trading_discipline",
        "evidence_ref": {
            "plan_gate": {
                "tier": snapshot.tier,
                "trade_date": trade_date.isoformat(),
                "rejected": sorted(rejected),
                "scaled": sorted(scaled),
            }
        },
        "source_result_id": None,
    }
    insert_stmt = pg_insert(AgentMemory).values([row])
    stmt = insert_stmt.on_conflict_do_update(
        index_elements=[AgentMemory.agent_key, AgentMemory.title],
        index_where=AgentMemory.source == "auto",
        set_={
            "body": insert_stmt.excluded.body,
            "evidence_ref": insert_stmt.excluded.evidence_ref,
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)


async def apply_plan_gate(
    session: AsyncSession,
    *,
    agent_key: str,
    trade_date: date,
    content: AgentDailyPlanContent,
    plan_input: dict[str, Any],
) -> tuple[AgentDailyPlanContent, dict[str, Any]]:
    """编排入口：采集快照 → 执法 → 拒绝回流。返回（门控后内容, 审计摘要）。"""
    snapshot = await collect_policy_snapshot(session, trade_date, plan_input)
    gated = gate_plans(content, snapshot)
    if gated.rejected or gated.scaled:
        await sediment_gate_rejection(
            session,
            agent_key=agent_key,
            trade_date=trade_date,
            snapshot=snapshot,
            rejected=gated.rejected,
            scaled=gated.scaled,
        )
    summary: dict[str, Any] = {
        "tier": snapshot.tier,
        "reason": snapshot.reason,
        "rejected": gated.rejected,
        "scaled": gated.scaled,
    }
    if snapshot.tier != "normal":
        summary["down_count"] = snapshot.down_count
        summary["volume_ratio"] = snapshot.volume_ratio
        summary["turnover_change_pct"] = snapshot.turnover_change_pct
    return gated.content, summary
