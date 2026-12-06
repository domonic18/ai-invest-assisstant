"""市场阶段（Market Regime）服务（感知层，方案 #11 §5）。

维护节奏（§5.2）：
- **周度重判（主判）**：``apply_weekly_decision`` 由周五周度行情复盘调用，
  maintain 原地更新证据与置信度，transfer 置旧 regime superseded 并新建
  active 行（演化链表 prev_regime_id）；
- **日度增量核对**：``run_daily_regime_check`` 挂在 18:35 复盘进化内环第三步
  ——对照当前 regime 的 transfer_conditions 逐条核对当日事实，输出
  maintain / warn / suggest_transfer / suggest_entry（拐点前兆，阶段不切换），
  结论落 ``ai_analysis_result``
  (skill_id='market-regime-check') 供 19:30 计划复核互证与周度复盘串联。
  日度只预警不转移，转移以周度重判为准。

无 active regime（首跑/数据缺失）时核对直接跳过——宁可缺核对，不虚发结论。
"""

import hashlib
import json
from datetime import date
from decimal import Decimal
from typing import Any

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_evolution import AgentMarketRegime
from app.services.trading import prediction_metrics
from app.services.trading.agent_llm_snapshot import record_snapshot

logger = structlog.get_logger(__name__)

#: 日度核对产出的 skill_id（ai_analysis_result，供 API 与周度复盘串联查询）
REGIME_CHECK_SKILL_ID = "market-regime-check"
#: 核对契约版本（prompt/契约调整后旧缓存自动失效）
CHECK_SCHEMA_VERSION = "1.1.0"
#: LLM 任务槽位（与大盘复盘/预测登记共用绑定）
TASK_KEY = "market_daily_review"

#: 日度核对取用的事实指标（metric, params, 中文标签）
_FACT_METRICS: tuple[tuple[str, dict[str, Any], str], ...] = (
    ("index_change_pct", {"index": "sh000001"}, "上证涨跌幅%"),
    ("market_amount_abs", {}, "全市场成交额(亿)"),
    ("market_amount_pct", {}, "成交额环比%"),
    ("up_count", {}, "上涨家数"),
    ("down_count", {}, "下跌家数"),
    ("limit_up_count", {}, "涨停家数"),
)


class RegimeCheckResult(BaseModel):
    """日度增量核对契约（日度只预警，不执行转移）。"""

    stance: str = Field(
        description=(
            "maintain 无转移条件被触发 / warn 条件接近阈值 / suggest_transfer 条件已触发"
            "建议周度确认转移 / suggest_entry 下降/退潮阶段内出现拐点前兆信号"
            "（极端地量、缩量止跌、上涨家数反超、主线资金回流、关键位守住），"
            "提示试探性介入时机（阶段本身不切换，非转移建议）"
        )
    )
    rationale: str = Field(description="一句话结论，必须引用当日具体数值")
    triggered_condition: str | None = Field(
        default=None, description="被触发或接近的转移条件原文；无则空"
    )
    suggested_phase: str | None = Field(
        default=None, description="仅 suggest_transfer 时给出建议大类"
    )
    suggested_phase_label: str | None = Field(
        default=None, description="仅 suggest_transfer 时给出的自由表述"
    )
    new_transfer_conditions: dict[str, Any] | None = Field(
        default=None, description="建议的新转移条件（周度重判参考）"
    )


async def current_regime(session: AsyncSession) -> AgentMarketRegime | None:
    """当前 active regime（全局单例，无则 None）。"""
    stmt = select(AgentMarketRegime).where(AgentMarketRegime.status == "active").limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def regime_history(session: AsyncSession, *, limit: int = 30) -> list[AgentMarketRegime]:
    """演化链（近 N 条，含被替代/证伪的行，倒序）。"""
    stmt = (
        select(AgentMarketRegime)
        .order_by(AgentMarketRegime.started_at.desc(), AgentMarketRegime.id.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars().all())


async def apply_weekly_decision(
    session: AsyncSession,
    *,
    decided_at: date,
    action: str,
    phase: str,
    phase_label: str,
    evidence: dict[str, Any] | None = None,
    transfer_conditions: dict[str, Any] | None = None,
    confidence: float | None = None,
    source_review_id: int | None = None,
) -> AgentMarketRegime:
    """周度重判落库（主判）：maintain 原地更新，transfer/新建 换 active 行。

    action ∈ maintain / transfer / initial（无在任 regime 时等同 transfer）。
    返回当前 active regime 行。
    """
    current = await current_regime(session)
    if action == "maintain" and current is not None:
        if evidence is not None:
            current.evidence = evidence
        if transfer_conditions is not None:
            current.transfer_conditions = transfer_conditions
        if confidence is not None:
            current.confidence = Decimal(str(confidence))
        await session.commit()
        return current

    if current is not None:
        current.status = "superseded"
    row = AgentMarketRegime(
        phase=phase,
        phase_label=phase_label,
        started_at=decided_at,
        status="active",
        evidence=evidence,
        transfer_conditions=transfer_conditions,
        confidence=confidence,
        source_review_id=source_review_id,
        prev_regime_id=current.id if current is not None else None,
    )
    session.add(row)
    await session.commit()
    logger.info(
        "regime_weekly_decision_applied",
        action=action,
        phase=phase,
        decided_at=decided_at.isoformat(),
        prev_regime_id=current.id if current is not None else None,
    )
    return row


def _facts_text(facts: dict[str, float | None]) -> str:
    parts = [
        f"{label}：{'缺数' if facts.get(metric) is None else facts[metric]}"
        for metric, _params, label in _FACT_METRICS
    ]
    return "；".join(parts)


async def _collect_facts(session: AsyncSession, trade_date: date) -> dict[str, float | None]:
    facts: dict[str, float | None] = {}
    for metric, params, _label in _FACT_METRICS:
        try:
            facts[metric] = await prediction_metrics.resolve_metric(
                session, metric, dict(params), trade_date
            )
        except Exception:  # noqa: BLE001
            facts[metric] = None
    return facts


def _check_prompt(
    regime: AgentMarketRegime, facts: dict[str, float | None], trade_date: date
) -> str:
    days = (trade_date - regime.started_at).days
    conditions = json.dumps(
        regime.transfer_conditions or {}, ensure_ascii=False, sort_keys=True
    )
    return (
        "你是市场阶段（Market Regime）日度核对器。任务：对照当前阶段的转移条件"
        "逐条核对当日事实，输出 JSON。日度只预警不转移——转移以周五周度复盘重判为准。\n\n"
        f"## 当前 regime\n"
        f"- phase：{regime.phase}\n"
        f"- 表述：{regime.phase_label}\n"
        f"- 进入日：{regime.started_at.isoformat()}（已存续 {days} 个自然日）\n"
        f"- 转移/证伪条件：{conditions}\n\n"
        f"## 当日事实（{trade_date.isoformat()}）\n{_facts_text(facts)}\n\n"
        "## 判定规则\n"
        "1. maintain：所有转移条件均未被触发；\n"
        "2. suggest_entry：不构成转移，但当日出现拐点前兆信号——极端地量（成交额"
        "显著低于近 5 日均值）、缩量止跌（跌不动）、上涨家数反超下跌家数、主线"
        "板块资金明显回流、或关键支撑位缩量守住；仅在下降/退潮类阶段内输出，"
        "表示「试探性介入时机前兆」，不是转移建议；\n"
        "3. warn：至少一条条件接近阈值（数值进入阈值 80% 区间）或出现方向背离；\n"
        "4. suggest_transfer：至少一条条件已触发，或当日结构明显与阶段定义矛盾；\n"
        "5. rationale 必须引用当日具体数值；suggest_transfer 时给出建议的 phase/"
        "phase_label/new_transfer_conditions，其余场景保持空。\n"
    )


async def run_daily_regime_check(session: AsyncSession, *, trade_date: date) -> dict[str, Any] | None:
    """日度增量核对（进化内环第三步）：返回摘要，无在任 regime 时返回 None。"""
    from app.agent.runtime.structured import run_structured
    from app.repositories.review import ai_analysis_repository

    regime = await current_regime(session)
    if regime is None:
        logger.info("regime_check_skipped", trade_date=trade_date.isoformat(), reason="no_active_regime")
        return None

    facts = await _collect_facts(session, trade_date)
    prompt = _check_prompt(regime, facts, trade_date)
    meta: dict[str, Any] = {}
    result = await run_structured(
        session,
        result_type=RegimeCheckResult,
        user_prompt=prompt,
        task_key=TASK_KEY,
        meta_out=meta,
    )

    structured: dict[str, Any] = {
        "trade_date": trade_date.isoformat(),
        "regime_id": regime.id,
        "stance": result.stance,
        "rationale": result.rationale,
        "triggered_condition": result.triggered_condition,
        "suggested_phase": result.suggested_phase,
        "facts": facts,
    }
    input_hash = hashlib.sha256(
        f"{REGIME_CHECK_SKILL_ID}:{CHECK_SCHEMA_VERSION}:{trade_date.isoformat()}".encode()
    ).hexdigest()
    await ai_analysis_repository.insert_result(
        session,
        skill_id=REGIME_CHECK_SKILL_ID,
        input_hash=input_hash,
        prompt_id=REGIME_CHECK_SKILL_ID,
        model=meta.get("model_name") or "unknown",
        structured=structured,
        latency_ms=meta.get("latency_ms") or 0,
    )
    await record_snapshot(
        session,
        trade_date=trade_date,
        agent_key="market-review",
        scene="regime-check",
        model=meta.get("model_name"),
        prompt=prompt,
        output=structured,
        latency_ms=meta.get("latency_ms"),
    )
    await session.commit()
    logger.info(
        "regime_daily_check_done",
        trade_date=trade_date.isoformat(),
        stance=result.stance,
        regime_id=regime.id,
    )
    return structured


async def latest_daily_check(session: AsyncSession, *, trade_date: date) -> dict[str, Any] | None:
    """指定交易日的最近一次核对结论（无则 None；web 市场阶段评估板块数据源）。"""
    from app.repositories.review import ai_analysis_repository

    row = await ai_analysis_repository.load_latest_success(
        session, skill_id=REGIME_CHECK_SKILL_ID, trade_date=trade_date
    )
    if row is None or not row.structured_output:
        return None
    return row.structured_output


async def regime_overview(
    session: AsyncSession,
    *,
    anchor_date: date,
    history_limit: int = 10,
) -> dict[str, Any]:
    """复盘页「市场阶段评估」板块数据源：当前 regime + 演化链 + 当日核对。

    duration_days 锚定 anchor_date（查询侧最近交易日），与日度核对的自然日
    口径一致；当日核对缺失（未跑/数据缺失）返回 None 由前端降级展示。
    """
    current = await current_regime(session)
    history_rows = await regime_history(session, limit=history_limit)

    def _item(row: AgentMarketRegime) -> dict[str, Any]:
        return {
            "id": row.id,
            "phase": row.phase,
            "phase_label": row.phase_label,
            "started_at": row.started_at,
            "status": row.status,
            "confidence": float(row.confidence) if row.confidence is not None else None,
            "evidence": row.evidence,
            "transfer_conditions": row.transfer_conditions,
            "duration_days": max((anchor_date - row.started_at).days, 0),
        }

    items = [_item(row) for row in history_rows]
    check = await latest_daily_check(session, trade_date=anchor_date)
    return {
        "anchor_date": anchor_date,
        "current": next((i for i in items if current is not None and i["id"] == current.id), None),
        "history": items,
        "daily_check": check,
    }
