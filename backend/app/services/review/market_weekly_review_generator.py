"""大盘周度行情复盘生成器（regime 周度重判，方案 #11 §5.2）。

确定性取数组装窗口输入 + 单次结构化 LLM 调用（不走 deepagents 工具循环）：
- 窗口 = 周历窗口（trade_calendar get_range + ISO 周匹配；日历缺口回退 [trade_date]）；
- 输入切片：逐日大盘复盘结论、逐日 regime 增量核对、指数周度统计、板块轮动
  序列（fail-soft）、竞价趋势、当前在任 regime；
- 就绪预检：窗口内无大盘复盘 → ReviewInputDataNotReadyError（celery 退避重试）；
- 产出链：ai_analysis_result 缓存行（skill_id='market-weekly-review'）→
  ``market_regime.apply_weekly_decision`` 主判落库（maintain 原地更新 /
  transfer 换 active 行）→ record_snapshot 审计快照。

与日度复核（``market_regime.run_daily_regime_check``）的关系：日度只预警，
周度重判是唯一主判入口。
"""

import hashlib
import json
from datetime import date, timedelta
from typing import Any, Literal

import structlog
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.locking import GENERATION_LOCK_TTL_SECONDS, redis_lock
from app.repositories.review import ai_analysis_repository
from app.services.review.market_review_generator import (
    ReviewGenerationLockedError,
    ReviewInputDataNotReadyError,
)
from app.services.trading.market_regime import current_regime
from app.skills.prompt import load_skill_prompt

logger = structlog.get_logger(__name__)

SKILL_ID = "market-weekly-review"
SCHEMA_VERSION = "1.0.0"
#: LLM 任务槽位（与大盘复盘/日度 regime 核对共用绑定）
TASK_KEY = "market_daily_review"
SNAPSHOT_SCENE = "weekly-review"
REVIEW_AGENT_KEY = "market-review"

_INDEX_CODE = "sh000001"
_INDEX_BARS_LIMIT = 30
_AUCTION_FALLBACK_DAYS = 10
#: 强制通道窗口：非周期末手动重判时回看最近 N 个交易日（而非残缺的 ISO 周）
FORCE_WINDOW_DAYS = 5


class WeeklyRegimeDecision(BaseModel):
    """周度 regime 重判契约（主判：transfer 必须附证伪证据）。"""

    action: Literal["maintain", "transfer"] = Field(
        description="maintain 延续当前阶段 / transfer 转移到新阶段"
    )
    phase: str = Field(description="阶段大类；maintain 时沿用当前 regime 的 phase")
    phase_label: str = Field(description="阶段自由表述；maintain 时沿用当前表述")
    confidence: float | None = Field(description="判定置信度 0~1；证据充分且多维度互证时取高值")
    evidence: list[str] = Field(description="支撑判定的关键证据，逐条引用具体日期与数值")
    falsify_evidence: str | None = Field(
        description="仅 transfer 必填：证伪旧 regime 的证据，须引用具体日期+数值"
    )
    transfer_conditions: list[str] = Field(
        description="新阶段的可证伪转移条件（可量化、可日度核对）；maintain 时空列表"
    )

    @model_validator(mode="after")
    def _transfer_requires_falsify(self) -> "WeeklyRegimeDecision":
        if self.action == "transfer" and not (self.falsify_evidence or "").strip():
            raise ValueError("transfer 必须给出 falsify_evidence（证伪旧 regime 的证据）")
        return self


class MarketWeeklyReviewContent(BaseModel):
    """周度复盘整体输出契约。"""

    trade_date: str = Field(description="复盘基准日（周期末交易日），ISO 格式")
    regime_decision: WeeklyRegimeDecision
    narrative: str = Field(
        description="整段走势结构叙事（Markdown）：指数节奏/量能演变/板块轮动/情绪变化"
    )


async def resolve_week_window(session: AsyncSession, trade_date: date) -> list[date]:
    """周历窗口：本周（ISO 周）交易日升序；日历缺口回退 [trade_date]。"""
    from app.repositories.market import trade_calendar_repository

    rows = await trade_calendar_repository.get_range(
        session, trade_date - timedelta(days=45), trade_date
    )
    trading_days = [r.calendar_date for r in rows if r.is_trading]
    target = trade_date.isocalendar()[:2]
    week = [d for d in trading_days if d.isocalendar()[:2] == target]
    return week or [trade_date]


async def resolve_forced_window(session: AsyncSession, trade_date: date) -> list[date]:
    """强制通道窗口：截至 trade_date 的最近 ``FORCE_WINDOW_DAYS`` 个交易日（升序，含当日）。"""
    from app.repositories.market import trade_calendar_repository

    rows = await trade_calendar_repository.get_range(
        session, trade_date - timedelta(days=45), trade_date
    )
    trading_days = [r.calendar_date for r in rows if r.is_trading]
    window = trading_days[-FORCE_WINDOW_DAYS:]
    return window or [trade_date]


def _index_week_stats(bars: list[Any], window: list[date]) -> dict[str, Any] | None:
    """指数周度统计：周涨跌幅、周高低收、日均量能（窗口过滤后升序合成）。"""
    window_set = set(window)
    rows = [b for b in bars if b.trade_date in window_set]
    rows.sort(key=lambda b: b.trade_date)
    if not rows:
        return None
    closes = [float(b.close) for b in rows]
    volumes = [float(b.volume) for b in rows if b.volume is not None]
    first_open = float(rows[0].open)
    week_change = round((closes[-1] - first_open) / first_open * 100, 2)
    avg_volume = round(sum(volumes) / len(volumes), 2) if volumes else None
    return {
        "days": len(rows),
        "first_date": rows[0].trade_date.isoformat(),
        "last_date": rows[-1].trade_date.isoformat(),
        "open": first_open,
        "close": closes[-1],
        "week_high": max(float(b.high) for b in rows),
        "week_low": min(float(b.low) for b in rows),
        "week_change_pct": week_change,
        "avg_volume": avg_volume,
    }


async def collect_weekly_input(
    session: AsyncSession,
    trade_date: date,
    window_override: list[date] | None = None,
) -> tuple[dict[str, Any], list[date]]:
    """组装周度复盘输入切片；窗口内无大盘复盘时抛 ReviewInputDataNotReadyError。"""
    from app.repositories.market.kline_repository import fetch_daily_bars_multi
    from app.services.market import auction_service
    from app.services.trading.agent_review_inputs import (
        market_review_window,
        regime_check_window,
    )

    window = window_override or await resolve_week_window(session, trade_date)
    daily_reviews = await market_review_window(session, window[0], window[-1])
    if not daily_reviews:
        raise ReviewInputDataNotReadyError(
            f"复盘窗口 {window[0].isoformat()}~{window[-1].isoformat()} 内尚无大盘每日复盘，"
            "无法生成周度重判"
        )
    regime_checks = await regime_check_window(session, window[0], window[-1])

    bars_map = await fetch_daily_bars_multi(
        session, [_INDEX_CODE], end_date=trade_date, limit=_INDEX_BARS_LIMIT
    )
    index_week = _index_week_stats(bars_map.get(_INDEX_CODE, []), window)

    sector_rotation: list[dict[str, Any]] = []
    from app.services.market import sector_service

    for day in window:
        try:
            overview = await sector_service.get_sector_overview(session, day)
        except Exception:  # noqa: BLE001 — 板块资金缺失日跳过，不阻塞周度输入
            continue
        if overview.trade_date != day:
            continue
        sector_rotation.append(
            {
                "trade_date": day.isoformat(),
                "top_inflow": [
                    {"sector": i.sector_name, "net_inflow": i.main_net_inflow}
                    for i in overview.top_inflow
                ],
                "leading": [
                    {
                        "sector": i.sector_name,
                        "change_pct": i.change_pct,
                        "limit_up_count": i.limit_up_count,
                    }
                    for i in overview.leading
                ],
            }
        )

    try:
        auction = await auction_service.get_index_auction_trend(
            session,
            start_date=window[0],
            end_date=window[-1],
        )
        auction_trend: dict[str, Any] = {
            "dates": [d.isoformat() for d in auction.dates],
            "series": [
                {"code": s.code, "name": s.name, "values": s.values} for s in auction.series
            ],
        }
    except Exception:  # noqa: BLE001 — 竞价缺失降级空结构
        auction_trend = {"dates": [], "series": []}

    regime = await current_regime(session)
    current_regime_payload: dict[str, Any] | None = None
    if regime is not None:
        current_regime_payload = {
            "id": regime.id,
            "phase": regime.phase,
            "phase_label": regime.phase_label,
            "started_at": regime.started_at.isoformat()
            if hasattr(regime.started_at, "isoformat")
            else str(regime.started_at),
            "transfer_conditions": regime.transfer_conditions,
            "confidence": float(regime.confidence) if regime.confidence else None,
        }

    payload: dict[str, Any] = {
        "window": [d.isoformat() for d in window],
        "daily_reviews": daily_reviews,
        "regime_checks": regime_checks,
        "index_week": index_week,
        "sector_rotation": sector_rotation,
        "auction_trend": auction_trend,
        "current_regime": current_regime_payload,
    }
    return payload, window


def _render_prompt(payload: dict[str, Any]) -> str:
    config = load_skill_prompt(SKILL_ID)
    body = config.user_prompt_template.format(
        window=json.dumps(payload["window"], ensure_ascii=False),
        current_regime=json.dumps(payload["current_regime"], ensure_ascii=False),
        daily_reviews=json.dumps(payload["daily_reviews"], ensure_ascii=False),
        regime_checks=json.dumps(payload["regime_checks"], ensure_ascii=False),
        index_week=json.dumps(payload["index_week"], ensure_ascii=False),
        sector_rotation=json.dumps(payload["sector_rotation"], ensure_ascii=False),
        auction_trend=json.dumps(payload["auction_trend"], ensure_ascii=False),
    )
    return f"{config.system_prompt}\n\n{body}"


def input_hash(trade_date: date, window: list[date]) -> str:
    """缓存键纳入契约版本与窗口：窗口口径或提示词升级后旧缓存自动失效。"""
    raw = (
        f"{SKILL_ID}:{SCHEMA_VERSION}:"
        f"{window[0].isoformat()}~{window[-1].isoformat()}:{trade_date.isoformat()}"
    )
    return hashlib.sha256(raw.encode()).hexdigest()


async def _load_cached(
    session: AsyncSession, trade_date: date, window: list[date]
) -> dict[str, Any] | None:
    row = await ai_analysis_repository.load_latest_success(
        session, skill_id=SKILL_ID, input_hash=input_hash(trade_date, window)
    )
    if row is None or not row.structured_output:
        return None
    return row.structured_output


async def generate_weekly_review(
    session: AsyncSession,
    trade_date: date | None = None,
    regenerate: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """周期末自动通道 / force 手动强制通道：生成（或读取缓存）周度复盘并落 regime 主判。

    force=True 为手动强制通道：跳过周期末门控（交易日门控保留），窗口改用
    最近 ``FORCE_WINDOW_DAYS`` 个交易日，并强制重算（regenerate 隐含为真），
    用于非周五的临时重判——周五 20:10 自动调度路径不受影响。

    Returns:
        {"trade_date", "cached", "forced", "regime_action", "phase", "regime_id"}
        cached=True 表示命中契约哈希一致的缓存（regime 主判不重复落库，
        regime_id 为 None）。

    Raises:
        ReviewGenerationLockedError: 锁被占用且缓存不存在。
        ReviewInputDataNotReadyError: 窗口内大盘复盘尚未就绪。
    """
    from app.agent.runtime.structured import run_structured
    from app.services.market import trade_calendar_service
    from app.services.trading import market_regime
    from app.services.trading.agent_llm_snapshot import record_snapshot
    from app.services.trading.agent_review_periods import is_period_end

    regenerate = regenerate or force

    if trade_date is None:
        trade_date = await trade_calendar_service.resolve_latest_trade_date(session)
    if not await trade_calendar_service.is_trading_day(session, trade_date):
        raise ReviewInputDataNotReadyError(
            f"{trade_date.isoformat()} 不是交易日，周度复盘只对周期末交易日有效"
        )
    if not force and not await is_period_end(session, "week", trade_date):
        raise ReviewInputDataNotReadyError(
            f"{trade_date.isoformat()} 不是本周最后一个交易日，周度重判只在周期末执行"
        )

    forced_window = await resolve_forced_window(session, trade_date) if force else None
    payload, window = await collect_weekly_input(session, trade_date, window_override=forced_window)
    current_hash = input_hash(trade_date, window)

    if not regenerate:
        cached = await _load_cached(session, trade_date, window)
        if cached is not None:
            return {
                "trade_date": trade_date.isoformat(),
                "cached": True,
                "forced": force,
                "regime_action": (cached.get("regime_decision") or {}).get("action"),
                "phase": (cached.get("regime_decision") or {}).get("phase"),
                "regime_id": None,
            }

    async with redis_lock(
        f"{SKILL_ID}:{trade_date.isoformat()}",
        ttl=GENERATION_LOCK_TTL_SECONDS,
    ) as acquired:
        if not acquired:
            # regenerate（含 force 隐含）时缓存兜底无效：宁可报锁冲突也不静默复用旧结果
            if not regenerate:
                cached = await _load_cached(session, trade_date, window)
                if cached is not None:
                    return {
                        "trade_date": trade_date.isoformat(),
                        "cached": True,
                        "forced": force,
                        "regime_action": (cached.get("regime_decision") or {}).get("action"),
                        "phase": (cached.get("regime_decision") or {}).get("phase"),
                        "regime_id": None,
                    }
            raise ReviewGenerationLockedError(
                f"其他实例正在生成 {trade_date.isoformat()} 的周度行情复盘"
            )

        prompt = _render_prompt(payload)
        meta: dict[str, Any] = {}
        result = await run_structured(
            session,
            result_type=MarketWeeklyReviewContent,
            user_prompt=prompt,
            task_key=TASK_KEY,
            meta_out=meta,
        )

        structured: dict[str, Any] = {
            "trade_date": trade_date.isoformat(),
            "window": payload["window"],
            "regime_decision": result.regime_decision.model_dump(),
            "narrative": result.narrative,
        }
        review_id = await ai_analysis_repository.insert_result(
            session,
            skill_id=SKILL_ID,
            input_hash=current_hash,
            prompt_id=SKILL_ID,
            model=meta.get("model_name") or "unknown",
            structured=structured,
            latency_ms=meta.get("latency_ms") or 0,
        )
        await session.commit()

        decision = result.regime_decision
        regime_row = await market_regime.apply_weekly_decision(
            session,
            decided_at=trade_date,
            action=decision.action,
            phase=decision.phase,
            phase_label=decision.phase_label,
            evidence={
                "items": decision.evidence,
                "falsify_evidence": decision.falsify_evidence,
            },
            transfer_conditions={"conditions": decision.transfer_conditions},
            confidence=decision.confidence,
            source_review_id=review_id,
        )

        await record_snapshot(
            session,
            trade_date=trade_date,
            agent_key=REVIEW_AGENT_KEY,
            scene=SNAPSHOT_SCENE,
            model=meta.get("model_name"),
            prompt=prompt,
            output=structured,
            latency_ms=meta.get("latency_ms"),
        )

        logger.info(
            "market_weekly_review_done",
            trade_date=trade_date.isoformat(),
            action=decision.action,
            phase=decision.phase,
            regime_id=regime_row.id,
        )
        return {
            "trade_date": trade_date.isoformat(),
            "cached": False,
            "forced": force,
            "regime_action": decision.action,
            "phase": decision.phase,
            "regime_id": regime_row.id,
        }
