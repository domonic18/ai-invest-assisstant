"""预测台账服务（进化内环，方案 #11 §7.1）：登记 / 回溯结算 / 每日闭环。

18:35 大盘复盘生成成功后由 ``run_daily_loop`` 驱动两步：

1. **结算**（纯规则，无 LLM）：取 status='open' 且 verify_date 到期的预测，
   ``prediction_metrics.evaluate_criteria`` 对照当日实际 → hit/miss；
   指标不可解析 → unverifiable（保留登记、不计入命中率）。
2. **登记**（一次结构化 LLM 调用）：从当日复盘分区文本提取可验证预测
   （criteria DSL 化）+ 市场洞察候选（domain='market_insight'，
   status='candidate'，不参与每日注入）。

复盘文本从「 opinions 」变成「可验证的 commitments」；失败一律 fail-soft
（告警不阻塞复盘主链路，方案 §13 防退化）。
"""

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

import structlog
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_evolution import AgentPredictionLedger
from app.services.market.trade_calendar_service import next_trading_day
from app.services.trading import prediction_metrics
from app.services.trading.agent_llm_snapshot import record_snapshot

logger = structlog.get_logger(__name__)

AGENT_KEY = "market-review"
#: 提取调用的 LLM 任务槽位（与大盘复盘共用绑定）
TASK_KEY = "market_daily_review"
#: 复盘分区文本注入提取 prompt 的单分区截断长度
_SECTION_MAX_CHARS = 4000
#: verify_window_days 允许档位
ALLOWED_WINDOWS = (1, 3)


class PredictionCriteria(BaseModel):
    """机器可结算 DSL（``prediction_metrics.METRIC_SPECS`` 清单内的指标）。"""

    metric: str
    params: dict[str, Any] = Field(default_factory=dict)
    op: str
    value: float | None = None


class PredictionItem(BaseModel):
    """一条可验证预测。"""

    category: str = Field(description="volume/turn/price/breadth/other")
    prediction: str = Field(description="一句话预测描述，含指标与阈值")
    verify_window_days: int = 1
    criteria: PredictionCriteria | None = None


class MarketInsightItem(BaseModel):
    """一条市场洞察候选（待转正）。

    ``supporting_predictions`` 是本规律所依据的当日预测在同一次响应
    ``predictions`` 数组中的下标（从 0 起）——固化轮据此判断候选是否有
    外部证据支撑（引用预测全部被规则引擎结算为 hit 才自动转正）。留空
    表示无直接证据，候选只能人工转正。
    """

    title: str = Field(description="规律标题，≤48 字")
    body: str = Field(description="规律描述：适用条件 + 反例信号")
    mem_type: str = "method"
    supporting_predictions: list[int] = Field(
        default_factory=list,
        description="支撑本规律的预测在 predictions 数组中的下标（从 0 起）；无直接证据留空",
    )

    @field_validator("supporting_predictions", mode="before")
    @classmethod
    def _drop_non_int(cls, value: Any) -> list[int]:
        """脏元素直接丢弃而非抛错：结构化输出失败会连带丢掉当日全部预测与洞察。"""
        if not isinstance(value, list):
            return []
        return [v for v in value if isinstance(v, int) and not isinstance(v, bool)]


class ReviewEvolutionExtraction(BaseModel):
    """复盘进化提取契约：预测登记 + 洞察候选，一次调用双产物。"""

    predictions: list[PredictionItem] = Field(default_factory=list)
    no_prediction_reason: str | None = Field(
        default=None, description="复盘确无可验证预测时的理由（predictions 为空时必填）"
    )
    insights: list[MarketInsightItem] = Field(default_factory=list)


def _prediction_hash(item: PredictionItem) -> str:
    criteria = None
    if item.criteria is not None:
        criteria = item.criteria.model_dump(mode="json")
    raw = json.dumps(
        [item.category, item.prediction.strip(), criteria, item.verify_window_days],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(raw.encode()).hexdigest()


async def _resolve_verify_date(session: AsyncSession, trade_date: date, window: int) -> date:
    """trade_date 推进 window 个交易日；日历缺口时按自然日 ×2 兜底。"""
    cursor = trade_date
    for _ in range(window):
        nxt = await next_trading_day(session, cursor)
        if nxt is None:
            return trade_date + timedelta(days=window * 2)
        cursor = nxt
    return cursor


def _build_prompt(contents: dict[str, str]) -> str:
    sections = "\n\n".join(
        f"## {key}\n{(text or '')[:_SECTION_MAX_CHARS]}"
        for key, text in contents.items()
    )
    return (
        "你是复盘进化内环的预测登记器。任务：从当日 AI 大盘复盘文本中提取"
        "「可验证预测」与「可沉淀的市场洞察候选」，输出 JSON。\n\n"
        "## 预测登记规则\n"
        "1. 只提取对未来走势的可验证判断（次日为主）：量能阈值、指数相对均线位置、"
        "涨跌方向、涨跌/涨停家数区间等；\n"
        "2. 每条预测必须给出 criteria（机器可结算 DSL），metric 只能从下方支持清单"
        "中选择；无法 DSL 化的判断（纯叙事、无指标锚点）不登记；\n"
        "3. 复盘确无可验证判断时 predictions 输出空数组，并在 no_prediction_reason "
        "说明理由；\n"
        "4. verify_window_days：次日判断=1；「3 日内」类判断=3；\n"
        "5. prediction 一句话复述预测（含指标与阈值），语义须与 criteria 一致；"
        "category 从 volume/turn/price/breadth/other 中选。\n\n"
        "## 支持指标清单\n"
        f"{prediction_metrics.registry_doc()}\n\n"
        "## 市场洞察候选沉淀规则\n"
        "1. 提炼复盘中可复用的规律性结论（如「政策驱动放量反弹次日大概率分化」），"
        "不重复当日快照叙事；\n"
        "2. title ≤ 48 字；body 说清规律 + 适用条件 + 反例信号；\n"
        "3. 只陈述当日事实、无可沉淀规律时输出空数组；\n"
        "4. 若该规律有当日登记的预测作为直接证据，在 supporting_predictions 填写这些"
        "预测在 predictions 数组中的序号（从 0 起）；无直接证据则留空数组——留空的"
        "候选不具备自动转正资格，只能人工转正；\n"
        "5. 只引用带 criteria 的可结算预测（引用不可结算的预测会永久阻塞该候选转正）。\n\n"
        f"## 复盘文本（{len(contents)} 个分区）\n{sections}"
    )


async def _ledger_ids_by_hash(
    session: AsyncSession, trade_date: date, hashes: list[str]
) -> dict[str, int]:
    """按 (trade_date, input_hash) 回查台账行 id（do_nothing 插入拿不到冲突行 id）。"""
    stmt = select(AgentPredictionLedger.id, AgentPredictionLedger.input_hash).where(
        AgentPredictionLedger.trade_date == trade_date,
        AgentPredictionLedger.input_hash.in_(hashes),
    )
    return {
        input_hash: row_id for row_id, input_hash in (await session.execute(stmt)).all()
    }


def _resolve_prediction_ids(
    indices: list[int], rows: list[dict[str, Any]], hash_to_id: dict[str, int]
) -> list[int]:
    """洞察引用的预测下标 → 台账行 id；越界、负下标、查不到的一律丢弃（保序去重）。"""
    resolved: list[int] = []
    for idx in indices:
        if idx < 0 or idx >= len(rows):
            continue
        row_id = hash_to_id.get(rows[idx]["input_hash"])
        if row_id is not None and row_id not in resolved:
            resolved.append(row_id)
    return resolved


async def register_predictions(
    session: AsyncSession,
    *,
    trade_date: date,
    contents: dict[str, str],
    review_ref: int | None = None,
) -> dict[str, int]:
    """登记 T 日预测 + 沉淀市场洞察候选（一次 LLM 调用，独立提交）。

    洞察候选的 ``supporting_predictions`` 下标在此解析为台账行 id，随候选一起
    写入 ``evidence_ref.prediction_ids``，供固化轮做「预测证据转正」判定。
    """
    from app.agent.runtime.structured import run_structured

    prompt = _build_prompt(contents)
    meta: dict[str, Any] = {}
    extraction = await run_structured(
        session,
        result_type=ReviewEvolutionExtraction,
        user_prompt=prompt,
        task_key=TASK_KEY,
        meta_out=meta,
    )

    inserted = 0
    rows: list[dict[str, Any]] = []
    for item in extraction.predictions:
        window = item.verify_window_days if item.verify_window_days in ALLOWED_WINDOWS else 1
        verify_date = await _resolve_verify_date(session, trade_date, window)
        criteria = item.criteria.model_dump(mode="json") if item.criteria else None
        if criteria is not None:
            spec = prediction_metrics.METRIC_SPECS.get(criteria["metric"])
            if spec is None or criteria["op"] not in spec["ops"]:
                criteria = None  # 登记器幻觉出的指标：降级 unverifiable，不虚报
        rows.append(
            {
                "trade_date": trade_date,
                "agent_key": AGENT_KEY,
                "category": (item.category or "other")[:16],
                "prediction": item.prediction.strip(),
                "verify_date": verify_date,
                "verify_window_days": window,
                "criteria": criteria,
                "status": "open" if criteria is not None else "unverifiable",
                "review_ref": review_ref,
                "input_hash": _prediction_hash(item),
            }
        )
    if rows:
        stmt = pg_insert(AgentPredictionLedger).values(rows)
        stmt = stmt.on_conflict_do_nothing(
            index_elements=["trade_date", "input_hash"]
        )
        result = await session.execute(stmt)
        inserted = int(getattr(result, "rowcount", 0) or 0)

    insight_count = 0
    if extraction.insights:
        from app.services.trading.agent_memory_service import sediment_market_insights

        hash_to_id: dict[str, int] = {}
        if rows and any(i.supporting_predictions for i in extraction.insights):
            hash_to_id = await _ledger_ids_by_hash(
                session, trade_date, [r["input_hash"] for r in rows]
            )
        payloads: list[dict[str, Any]] = []
        for insight in extraction.insights:
            payload = insight.model_dump()
            payload["prediction_ids"] = _resolve_prediction_ids(
                insight.supporting_predictions, rows, hash_to_id
            )
            payloads.append(payload)
        insight_count = await sediment_market_insights(
            session,
            insights=payloads,
            source_result_id=review_ref,
        )

    await record_snapshot(
        session,
        trade_date=trade_date,
        agent_key=AGENT_KEY,
        scene="prediction-extract",
        model=meta.get("model_name"),
        prompt=prompt,
        output=extraction.model_dump(mode="json"),
        latency_ms=meta.get("latency_ms"),
    )
    await session.commit()
    logger.info(
        "prediction_registered",
        trade_date=trade_date.isoformat(),
        predictions=len(extraction.predictions),
        inserted=inserted,
        insights=insight_count,
        no_prediction_reason=extraction.no_prediction_reason,
    )
    return {
        "predictions": len(extraction.predictions),
        "inserted": inserted,
        "insights": insight_count,
    }


async def settle_due_predictions(session: AsyncSession, *, settle_date: date) -> dict[str, int]:
    """结算所有到期 open 预测（规则引擎，独立提交）。"""
    stmt = select(AgentPredictionLedger).where(
        AgentPredictionLedger.status == "open",
        AgentPredictionLedger.verify_date <= settle_date,
    )
    rows = list((await session.execute(stmt)).scalars().all())
    stats = {"due": len(rows), "hit": 0, "miss": 0, "unverifiable": 0}
    for row in rows:
        criteria = row.criteria
        evaluated = (
            await prediction_metrics.evaluate_criteria(session, criteria, row.verify_date)
            if isinstance(criteria, dict)
            else None
        )
        if evaluated is None:
            row.status = "unverifiable"
            row.actual_outcome = "指标不可解析（数据缺失或 DSL 非法），保留登记不计入命中率"
            stats["unverifiable"] += 1
        else:
            verdict, outcome = evaluated
            row.status = "settled"
            row.verdict = verdict
            row.actual_outcome = outcome
            stats[verdict] += 1
        row.settled_at = datetime.now(timezone.utc)
    if rows:
        await session.commit()
        logger.info("prediction_settled", settle_date=settle_date.isoformat(), **stats)
    return stats


async def run_daily_loop(
    session: AsyncSession,
    *,
    trade_date: date,
    contents: dict[str, str],
    review_ref: int | None = None,
) -> dict[str, Any]:
    """每日闭环：先结算到期预测，再登记当日预测，最后 regime 增量核对。

    三步互相独立、整体 fail-soft：任何一步失败只记日志并回传 error 键，
    绝不阻塞复盘主链路。
    """
    result: dict[str, Any] = {"settle": None, "register": None, "regime": None}
    try:
        result["settle"] = await settle_due_predictions(session, settle_date=trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "prediction_settle_loop_failed",
            trade_date=trade_date.isoformat(),
            error=f"{type(exc).__name__}: {exc}",
        )
        result["settle_error"] = f"{type(exc).__name__}: {exc}"[:500]
    try:
        result["register"] = await register_predictions(
            session, trade_date=trade_date, contents=contents, review_ref=review_ref
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "prediction_register_loop_failed",
            trade_date=trade_date.isoformat(),
            error=f"{type(exc).__name__}: {exc}",
        )
        result["register_error"] = f"{type(exc).__name__}: {exc}"[:500]
    try:
        from app.services.trading.market_regime import run_daily_regime_check

        result["regime"] = await run_daily_regime_check(session, trade_date=trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "regime_check_loop_failed",
            trade_date=trade_date.isoformat(),
            error=f"{type(exc).__name__}: {exc}",
        )
        result["regime_error"] = f"{type(exc).__name__}: {exc}"[:500]
    return result


async def list_ledger(
    session: AsyncSession,
    *,
    agent_key: str = AGENT_KEY,
    start_date: date | None = None,
    end_date: date | None = None,
    status: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[AgentPredictionLedger]:
    """台账查询（web 预测台账 tab 数据源，trade_date 倒序 + id 稳定序）。"""
    stmt = select(AgentPredictionLedger).where(AgentPredictionLedger.agent_key == agent_key)
    if start_date is not None:
        stmt = stmt.where(AgentPredictionLedger.trade_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(AgentPredictionLedger.trade_date <= end_date)
    if status is not None:
        stmt = stmt.where(AgentPredictionLedger.status == status)
    stmt = stmt.order_by(AgentPredictionLedger.trade_date.desc(), AgentPredictionLedger.id)
    if offset:
        stmt = stmt.offset(offset)
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def count_ledger(
    session: AsyncSession,
    *,
    agent_key: str = AGENT_KEY,
    start_date: date | None = None,
    end_date: date | None = None,
    status: str | None = None,
) -> int:
    """台账计数（分页 total，过滤条件与 list_ledger 一致）。"""
    stmt = select(AgentPredictionLedger.id).where(AgentPredictionLedger.agent_key == agent_key)
    if start_date is not None:
        stmt = stmt.where(AgentPredictionLedger.trade_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(AgentPredictionLedger.trade_date <= end_date)
    if status is not None:
        stmt = stmt.where(AgentPredictionLedger.status == status)
    return int(await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)


async def hit_rate_by_category(
    session: AsyncSession, *, agent_key: str = AGENT_KEY, lookback_days: int = 30
) -> dict[str, dict[str, int]]:
    """按预测类型分解的滚动命中率（进化中环指标，覆盖率口径见方案 §12）。"""
    from app.core.clock import utc_now

    since = (utc_now() - timedelta(days=lookback_days)).date()
    stmt = (
        select(
            AgentPredictionLedger.category,
            AgentPredictionLedger.verdict,
        )
        .where(
            AgentPredictionLedger.agent_key == agent_key,
            AgentPredictionLedger.status == "settled",
            AgentPredictionLedger.trade_date >= since,
        )
    )
    rows = (await session.execute(stmt)).all()
    summary: dict[str, dict[str, int]] = {}
    for category, verdict in rows:
        bucket = summary.setdefault(category, {"hit": 0, "miss": 0, "partial": 0})
        bucket[verdict] = bucket.get(verdict, 0) + 1
    return summary
