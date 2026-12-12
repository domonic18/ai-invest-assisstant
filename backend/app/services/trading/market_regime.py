"""市场阶段（Market Regime）服务（感知层，方案 #11 §5）。

维护节奏（§5.2）：
- **周度重判（主判）**：``apply_weekly_decision`` 由周五周度行情复盘调用，
  maintain 原地更新证据与置信度，transfer 置旧 regime superseded 并新建
  active 行（演化链表 prev_regime_id）；
- **日度增量核对**：``run_daily_regime_check`` 挂在 18:35 复盘进化内环第三步
  ——对照当前 regime 的 transfer_conditions 逐条核对当日事实，输出
  maintain / warn / suggest_transfer / suggest_entry（拐点信号，阶段不切换；
  suggest_entry 受确定性机械信号门门控，见 compute_entry_signals），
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
from app.models.market_amount import MarketAmount
from app.models.market_breadth import MarketBreadth
from app.services.trading import prediction_metrics
from app.services.trading.agent_llm_snapshot import record_snapshot

logger = structlog.get_logger(__name__)

#: 日度核对产出的 skill_id（ai_analysis_result，供 API 与周度复盘串联查询）
REGIME_CHECK_SKILL_ID = "market-regime-check"
#: 核对契约版本（prompt/契约调整后旧缓存自动失效）
CHECK_SCHEMA_VERSION = "1.2.0"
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

# ---------------------------------------------------------------------------
# 机械信号层阈值（2026-09-28~11-27 共 20 个交易日 staging 校准回放后冻结，勿调）：
# 前兆路径 A∧B 仅命中 11-26（广度修复拐点前一日），确认路径仅命中 11-27（反超大阳），
# 崩盘窗 09-28~10-20 全部安静——032 误升级（09-29/10-09/10-13/10-16/10-20）全被剔除。
# ---------------------------------------------------------------------------
#: 信号 A：当日成交额/前 5 日均值上限（低于即缩量）
_SHRINK_TODAY_MAX = 0.95
#: 信号 A：前一日成交额/再前 5 日均值上限（低于均值才算「连续」缩量）
_SHRINK_PREV_MAX = 1.0
#: 信号 B：上涨家数环比最小倍数（翻倍级修复）
_REPAIR_RATIO_MIN = 2.0
#: 确认路径：反超日成交额/前 5 日均值下限（量能配合）
_FLIP_VOLUME_MIN = 1.15
#: 确认路径：上涨家数占涨跌总家数比例下限（10-09 反超 60.6% 即被此剔除）
_FLIP_UP_SHARE_MIN = 0.7


class RegimeCheckResult(BaseModel):
    """日度增量核对契约（日度只预警，不执行转移）。"""

    stance: str = Field(
        description=(
            "maintain 无转移条件被触发 / warn 条件接近阈值或单一弱信号 / suggest_transfer "
            "条件已触发建议周度确认转移 / suggest_entry 下降/退潮阶段内出现拐点信号"
            "（仅当机械信号层 entry_allowed=true：连续缩量+广度修复未反超同时成立，"
            "或广度反超+量能配合+上涨占比达标），提示试探性介入时机"
            "（阶段本身不切换，非转移建议；entry_allowed=false 时输出会被机械门强制降级 warn）"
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


async def _entry_signal_inputs(
    session: AsyncSession, trade_date: date
) -> tuple[list[tuple[date, float]], list[tuple[date, int | None, int | None]]]:
    """信号原始数据：全市场成交额近 7 个交易日 + 广度近 2 日（均 ≤ trade_date 倒序）。

    金额必须 7 行：ratio_today 基线用第 1~5 行，ratio_prev 基线用第 2~6 行。
    """
    amounts_stmt = (
        select(MarketAmount.trade_date, MarketAmount.amount)
        .where(
            MarketAmount.trade_date <= trade_date,
            MarketAmount.amount.is_not(None),
        )
        .order_by(MarketAmount.trade_date.desc())
        .limit(7)
    )
    amounts = [
        (row[0], float(row[1])) for row in (await session.execute(amounts_stmt)).all()
    ]
    breadth_stmt = (
        select(MarketBreadth.trade_date, MarketBreadth.up_count, MarketBreadth.down_count)
        .where(MarketBreadth.trade_date <= trade_date)
        .order_by(MarketBreadth.trade_date.desc())
        .limit(2)
    )
    breadth = [
        (row[0], row[1], row[2]) for row in (await session.execute(breadth_stmt)).all()
    ]
    return amounts, breadth


def compute_entry_signals(
    amounts: list[tuple[date, float]],
    breadth: list[tuple[date, int | None, int | None]],
) -> dict[str, Any]:
    """机械信号层（纯函数，阈值见模块常量注释）：判定 suggest_entry 是否被允许。

    - 前兆路径 A∧B：连续两日缩量（逐日收缩）＋上涨家数翻倍修复但未反超——
      地量阴跌里广度先于价格修复的拐点前一日特征（11-26 型）；
    - 确认路径：广度反超＋量能配合＋上涨占比达标——反超大阳日（11-27 型）。

    数据不足或金额/广度日期错位时全 False 保守（宁可缺核对，不虚发结论）。
    """
    signals: dict[str, Any] = {
        "inputs": {
            "ratio5_today": None,
            "ratio5_prev": None,
            "up_today": None,
            "down_today": None,
            "up_prev": None,
        },
        "vol_shrink_consecutive": False,
        "breadth_repair_unflipped": False,
        "flip_confirmed": False,
        "entry_allowed": False,
        "signal_data_missing": True,
    }
    if len(amounts) < 7 or len(breadth) < 2:
        return signals
    if breadth[0][0] != amounts[0][0] or breadth[1][0] != amounts[1][0]:
        return signals
    up_t, down_t = breadth[0][1], breadth[0][2]
    up_p, down_p = breadth[1][1], breadth[1][2]
    if up_t is None or down_t is None or up_p is None or down_p is None:
        return signals
    amounts_t = [amt for _d, amt in amounts]
    base_t = sum(amounts_t[1:6]) / 5
    base_prev = sum(amounts_t[2:7]) / 5
    if base_t <= 0 or base_prev <= 0:
        return signals
    ratio_t = amounts_t[0] / base_t
    ratio_prev = amounts_t[1] / base_prev

    vol_shrink = (
        ratio_t < _SHRINK_TODAY_MAX
        and ratio_prev < _SHRINK_PREV_MAX
        and ratio_t < ratio_prev
    )
    repair = up_t >= _REPAIR_RATIO_MIN * up_p and up_t < down_t
    up_share = up_t / (up_t + down_t) if (up_t + down_t) > 0 else 0.0
    flip_confirmed = (
        up_t > down_t and ratio_t >= _FLIP_VOLUME_MIN and up_share >= _FLIP_UP_SHARE_MIN
    )
    signals["inputs"] = {
        "ratio5_today": round(ratio_t, 3),
        "ratio5_prev": round(ratio_prev, 3),
        "up_today": up_t,
        "down_today": down_t,
        "up_prev": up_p,
    }
    signals.update(
        vol_shrink_consecutive=vol_shrink,
        breadth_repair_unflipped=repair,
        flip_confirmed=flip_confirmed,
        entry_allowed=(vol_shrink and repair) or flip_confirmed,
        signal_data_missing=False,
    )
    return signals


async def _entry_signals(session: AsyncSession, trade_date: date) -> dict[str, Any]:
    amounts, breadth = await _entry_signal_inputs(session, trade_date)
    return compute_entry_signals(amounts, breadth)


def _check_prompt(
    regime: AgentMarketRegime,
    facts: dict[str, float | None],
    signals: dict[str, Any],
    trade_date: date,
) -> str:
    days = (trade_date - regime.started_at).days
    conditions = json.dumps(
        regime.transfer_conditions or {}, ensure_ascii=False, sort_keys=True
    )
    sig_inputs = signals["inputs"]
    return (
        "你是市场阶段（Market Regime）日度核对器。任务：对照当前阶段的转移条件"
        "逐条核对当日事实，输出 JSON。日度只预警不转移——转移以周五周度复盘重判为准。\n\n"
        f"## 当前 regime\n"
        f"- phase：{regime.phase}\n"
        f"- 表述：{regime.phase_label}\n"
        f"- 进入日：{regime.started_at.isoformat()}（已存续 {days} 个自然日）\n"
        f"- 转移/证伪条件：{conditions}\n\n"
        f"## 当日事实（{trade_date.isoformat()}）\n{_facts_text(facts)}\n\n"
        "## 机械信号层（确定性计算，独立于你的判断，勿自行复算）\n"
        f"- 连续缩量 vol_shrink_consecutive：{signals['vol_shrink_consecutive']}\n"
        f"- 广度修复未反超 breadth_repair_unflipped：{signals['breadth_repair_unflipped']}\n"
        f"- 反超确认 flip_confirmed：{signals['flip_confirmed']}\n"
        f"- entry_allowed：{signals['entry_allowed']}\n"
        f"- 数值：成交额/前5日均值 今日 {sig_inputs['ratio5_today']}（昨日 "
        f"{sig_inputs['ratio5_prev']}）；上涨 {sig_inputs['up_today']} 家（前一日 "
        f"{sig_inputs['up_prev']}）/ 下跌 {sig_inputs['down_today']} 家\n\n"
        "## 判定规则\n"
        "1. maintain：所有转移条件均未被触发；\n"
        "2. suggest_entry：仅当 entry_allowed=true 时允许——前兆路径＝连续缩量与"
        "广度修复未反超同时成立（地量阴跌里广度先于价格修复的拐点前一日），"
        "确认路径＝反超确认成立（广度反超＋量能配合＋上涨占比达标）；"
        "entry_allowed=false 时仍输出 suggest_entry 会被机械门强制降级为 warn；"
        "仅在下降/退潮类阶段内输出，表示「试探性介入时机」，不是转移建议；\n"
        "3. warn：单一弱信号（连续缩量与广度修复只有其一成立，或反超未获量能/占比确认），"
        "或至少一条条件接近阈值（数值进入阈值 80% 区间）或出现方向背离——预警但不建议介入；\n"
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
    signals = await _entry_signals(session, trade_date)
    prompt = _check_prompt(regime, facts, signals, trade_date)
    meta: dict[str, Any] = {}
    result = await run_structured(
        session,
        result_type=RegimeCheckResult,
        user_prompt=prompt,
        task_key=TASK_KEY,
        meta_out=meta,
    )
    if result.stance == "suggest_entry" and not signals["entry_allowed"]:
        result.stance = "warn"
        result.rationale += "；机械信号门未达（suggest_entry→warn）"
        logger.info(
            "regime_entry_clamped",
            trade_date=trade_date.isoformat(),
            regime_id=regime.id,
            signals=signals,
        )

    structured: dict[str, Any] = {
        "trade_date": trade_date.isoformat(),
        "regime_id": regime.id,
        "stance": result.stance,
        "rationale": result.rationale,
        "triggered_condition": result.triggered_condition,
        "suggested_phase": result.suggested_phase,
        "facts": facts,
        "signals": signals,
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
