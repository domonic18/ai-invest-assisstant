"""每日计划 LLM 输入组装（批次 7 §10.2 输入清单的唯一组装点）。

输入 = 当日复盘解读（18:35 后就绪——缺失即 ``ReviewInputDataNotReadyError``
退避重试）+ 涨停归因 + 异动归因 + agent 账户本地持仓 + 人工移出清单 +
方法论基座（温程《趋势理论》KB 直读双层注入，见 ``agent_methodology``）+
agent 经验记忆（``agent_memory`` active 条目）+ 候选价格锚点（治幻觉价格：
区间/止损的锚点值由代码供给，模型只负责区间语义）。仅取数，不做 LLM 调用；
各采集函数可独立 mock 测试。
"""

import asyncio
from contextlib import nullcontext
from datetime import date, datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import get_as_of_date
from app.models.agent_trading import AgentStockSelection
from app.models.market_anomaly import StockAnomaly
from app.models.paper_trade import PaperTradeExecution, TradingAgent
from app.repositories.market.kline_repository import (
    fetch_daily_bars_multi,
    upsert_daily_bars,
)
from app.repositories.review import ai_analysis_repository
from app.services.review.market_review_generator import (
    SKILL_ID as MARKET_REVIEW_SKILL_ID,
)
from app.services.review.market_review_service import ReviewInputDataNotReadyError
from app.services.trading import agent_methodology
from app.services.trading.agent_run_recorder import AgentRunRecorder
from app.services.trading.paper_trade_converters import SIDE_BUY, SIDE_SELL

logger = structlog.get_logger(__name__)

#: 异动归因注入 prompt 的条数上限（按 strength 降序）
_ANOMALY_TOP_N = 10
#: 人工移出清单回看窗口（天）——超过后允许重新候选
_MANUAL_REMOVED_WINDOW_DAYS = 14
#: agent 经验记忆单域注入条数上限（trading_discipline 与 market_insight 各自配额）
_MEMORY_TOP_N_PER_DOMAIN = 10
#: 锚点日 K 根数（ma5/ma10/ma20 + 20 日高低点位，方案 #11 §6.3 由 6 根扩为 20 根）
_ANCHOR_BAR_LIMIT = 20
#: 锚点兜底现拉时的落库根数（末 250 根 ≈ 一年历史，补足个股页历史 K 线）
_ANCHOR_STORE_BAR_LIMIT = 250
#: 新浪日 K 单标的现拉超时（秒）——超时按缺失处理，不阻塞计划生成
_ANCHOR_FETCH_TIMEOUT_SECONDS = 30.0
#: 竞价成交额趋势回看交易日数（开盘前资金活跃度）
_AUCTION_DAYS = 5
#: 长线三支柱：趋势筛选候选条数上限
_LONG_TERM_TOP_N = 30
#: 长线三支柱：产业链提醒（全行业合流）注入条数上限
_CHAIN_ALERT_TOP_N = 10
#: 长线三支柱：产业链提醒回看窗口（天）
_CHAIN_ALERT_WINDOW_DAYS = 7


async def market_review_sections(session: AsyncSession, trade_date: date) -> dict[str, Any]:
    """当日复盘解读全文（就绪预检：缺失即输入未就绪，18:35 任务生成）。

    计划与复盘两条输入路径共用（复盘 ``market_review_optional`` 降级为 None）。
    """
    row = await ai_analysis_repository.load_latest_success(
        session, skill_id=MARKET_REVIEW_SKILL_ID, trade_date=trade_date
    )
    if row is None or not row.structured_output:
        raise ReviewInputDataNotReadyError(
            f"{trade_date.isoformat()} 当日复盘解读尚未生成，每日计划输入未就绪"
        )
    return row.structured_output


async def _limit_up_attribution(session: AsyncSession, trade_date: date) -> dict[str, Any] | None:
    from app.services.review import limit_up_ai_service

    content = await limit_up_ai_service.get_cached_attribution(session, trade_date)
    return None if content is None else content.model_dump()


async def _stock_anomalies(session: AsyncSession, trade_date: date) -> list[dict[str, Any]]:
    rows = (
        (
            await session.execute(
                select(StockAnomaly)
                .where(StockAnomaly.trade_date == trade_date)
                .order_by(StockAnomaly.strength.desc())
                .limit(_ANOMALY_TOP_N)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "stock_code": r.stock_code,
            "stock_name": r.stock_name,
            "change_pct": float(r.change_pct) if r.change_pct is not None else None,
            "anomaly_types": r.anomaly_types,
            "attribution_category": r.attribution_category,
            "attribution_summary": r.attribution_summary,
        }
        for r in rows
    ]


async def _manual_removed_codes(
    session: AsyncSession, agent_key: str, trade_date: date
) -> list[str]:
    """近期人工移出清单（按 Agent 生效：prompt 声明禁止选入 + 服务层兜底过滤）。"""
    since = trade_date.toordinal() - _MANUAL_REMOVED_WINDOW_DAYS
    rows = await session.execute(
        select(AgentStockSelection.stock_code)
        .where(
            AgentStockSelection.agent_key == agent_key,
            AgentStockSelection.removed_reason == "manual",
            AgentStockSelection.trade_date >= date.fromordinal(since),
        )
        .distinct()
    )
    return [code for code in rows.scalars().all()]


def _anchors_from_bars(bars: list[Any]) -> dict[str, Any] | None:
    """升序日 K 序列 → 价格锚点（close/prev_close/均线族/20 日高低点）。

    ma5/ma10/ma20 需满对应根数收盘，不足为 None；high_20/low_20 取现有
    K 线的 20 日极值（不足 20 根时为已覆盖区间的极值，bars_used 标注根数）。
    无收盘价返回 None（prompt 按可用锚点推导，缺项不许编）。
    """
    closes = [float(bar.close) for bar in bars if bar.close is not None]
    if not closes:
        return None
    highs = [float(bar.high) for bar in bars if bar.high is not None]
    lows = [float(bar.low) for bar in bars if bar.low is not None]

    def _ma(n: int) -> float | None:
        window = closes[-n:]
        return round(sum(window) / len(window), 4) if len(window) >= n else None

    return {
        "close": closes[-1],
        "prev_close": closes[-2] if len(closes) >= 2 else None,
        "ma5": _ma(5),
        "ma10": _ma(10),
        "ma20": _ma(20),
        "high_20": max(highs) if highs else None,
        "low_20": min(lows) if lows else None,
        "bars_used": len(closes),
        "last_bar_date": bars[-1].trade_date.isoformat(),
    }


def _anchor_from_rows(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """现拉日 K 行（升序 dict）→ 价格锚点，形状同 ``_anchors_from_bars``。"""
    closes = [float(row["close"]) for row in rows if row.get("close") is not None]
    if not closes:
        return None
    highs = [float(row["high"]) for row in rows if row.get("high") is not None]
    lows = [float(row["low"]) for row in rows if row.get("low") is not None]

    def _ma(n: int) -> float | None:
        window = closes[-n:]
        return round(sum(window) / len(window), 4) if len(window) >= n else None

    return {
        "close": closes[-1],
        "prev_close": closes[-2] if len(closes) >= 2 else None,
        "ma5": _ma(5),
        "ma10": _ma(10),
        "ma20": _ma(20),
        "high_20": max(highs) if highs else None,
        "low_20": min(lows) if lows else None,
        "bars_used": len(closes),
        "last_bar_date": rows[-1]["trade_date"].isoformat(),
    }


async def _fetch_and_store_sina_daily(session: AsyncSession, code: str) -> list[dict[str, Any]]:
    """现拉新浪日 K 并 upsert 落库（锚点兜底补数，顺手补采集缺口）。

    落库末 250 根（约一年历史），供个股页历史 K 线直接可读；返回值只给末
    ``_ANCHOR_BAR_LIMIT`` 根供锚点计算。

    调用方捕获一切异常按缺失处理；单标的超时/源失败不阻塞计划生成。
    回放子树（as-of 已设置）：现拉的是「真实当下」的全历史，须先截断到截至日
    再取末 N 根（先 tail 会整段落在未来）；且不回写 public（回放不做采集副作用）。
    """
    import akshare as ak  # type: ignore[import-untyped]

    prefix = "sh" if code.startswith("6") else "sz"
    df = await asyncio.wait_for(
        asyncio.to_thread(ak.stock_zh_a_daily, symbol=f"{prefix}{code}"),
        timeout=_ANCHOR_FETCH_TIMEOUT_SECONDS,
    )
    if df is None or df.empty:
        return []
    as_of = get_as_of_date()
    rows: list[dict[str, Any]] = []
    # 回放只取锚点所需小尾（不落库）；正常链路落 250 根供个股页历史 K 线
    tail_n = _ANCHOR_BAR_LIMIT * 3 if as_of is not None else _ANCHOR_STORE_BAR_LIMIT
    for _, row in df.tail(tail_n).iterrows():
        trade_date = row.get("date")
        if isinstance(trade_date, datetime):
            trade_date = trade_date.date()
        if not isinstance(trade_date, date):
            continue
        if as_of is not None and trade_date > as_of:
            continue
        rows.append(
            {
                "stock_code": code,
                "trade_date": trade_date,
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": int(row["volume"]) if row.get("volume") is not None else None,
                "amount": row.get("amount"),
                "amplitude": None,
                "change_pct": None,
                "turnover_rate": float(row["turnover"]) * 100
                if row.get("turnover") is not None
                else None,
            }
        )
    if as_of is not None:
        return rows[-_ANCHOR_BAR_LIMIT:]
    await upsert_daily_bars(session, rows)
    return rows[-_ANCHOR_BAR_LIMIT:]


async def _price_anchors(
    session: AsyncSession, codes: list[str], trade_date: date
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """候选标的价格锚点（区间/止损的锚点值由代码供给，治幻觉价格根因）。

    库内日 K 优先；缺失标的现拉新浪日 K 并 upsert（候选多来自涨停池/异动池，
    不在日 K 采集宇宙内）。仍无锚点的标的随 missing 返回，由调用方
    从输入剔除——无锚点禁止出计划（fail-fast 数据契约）。
    """
    unique = sorted(set(codes))
    if not unique:
        return {}, []
    bars_by_code = await fetch_daily_bars_multi(
        session, unique, end_date=trade_date, limit=_ANCHOR_BAR_LIMIT
    )
    anchors = {
        code: anchor
        for code in unique
        if (bars := bars_by_code.get(code)) and (anchor := _anchors_from_bars(bars))
    }
    for code in [c for c in unique if c not in anchors]:
        try:
            rows = await _fetch_and_store_sina_daily(session, code)
        except Exception as exc:  # noqa: BLE001 —— 兜底源失败按缺失处理
            logger.warning("plan_anchor_fetch_failed", stock_code=code, error=str(exc))
            continue
        if anchor := _anchor_from_rows(rows):
            anchors[code] = anchor
    return anchors, [c for c in unique if c not in anchors]


def _candidate_codes(
    *,
    attribution: dict[str, Any] | None,
    anomalies: list[dict[str, Any]],
    positions: list[dict[str, Any]],
) -> list[str]:
    """需要价格锚点的候选全集：涨停归因分组 ∪ 异动清单 ∪ 当前持仓。"""
    codes = [str(a["stock_code"]) for a in anomalies]
    codes += [str(c) for c in (attribution or {}).get("stock_themes") or {}]
    for group in (attribution or {}).get("groups") or []:
        codes += [str(c) for c in group.get("stock_codes") or []]
    codes += [str(p["stock_code"]) for p in positions]
    return codes


async def _local_positions(session: AsyncSession, account_id: int) -> list[dict[str, Any]]:
    """agent 账户当前持仓（本地成交聚合，不依赖柜台）：净持有 > 0 的标的。"""
    rows = (
        (
            await session.execute(
                select(PaperTradeExecution)
                .where(PaperTradeExecution.paper_trade_account_id == account_id)
                .order_by(PaperTradeExecution.trade_date.asc())
            )
        )
        .scalars()
        .all()
    )
    agg: dict[str, dict[str, float]] = {}
    for row in rows:
        code = row.symbol.split(".")[-1]
        volume = float(row.volume or 0)
        price = float(row.price or 0)
        entry = agg.setdefault(code, {"volume": 0.0, "cost": 0.0})
        if row.side == SIDE_BUY:
            entry["volume"] += volume
            entry["cost"] += volume * price
        elif row.side == SIDE_SELL:
            entry["volume"] -= volume
    return [
        {
            "stock_code": code,
            "volume": int(item["volume"]),
            "avg_cost": round(item["cost"] / item["volume"], 4) if item["volume"] > 0 else None,
        }
        for code, item in sorted(agg.items())
        if item["volume"] > 0
    ]


async def _active_memories(session: AsyncSession, agent_key: str) -> list[dict[str, Any]]:
    """agent 经验记忆 active 条目，双域各自配额注入（方案 #11 §4.2）。

    domain=trading_discipline（交易纪律/方法/教训）与 domain=market_insight
    （市场洞察，复盘沉淀）分别取 Top-N——市场洞察不挤占交易纪律配额；
    停用（archived）与候选（candidate）条目不注入。
    """
    from sqlalchemy import text

    items: list[dict[str, Any]] = []
    # SAVEPOINT 隔离：表缺失等失败只回滚到保存点，避免外层事务进入 aborted 态
    try:
        async with session.begin_nested():
            for domain in ("trading_discipline", "market_insight"):
                rows = await session.execute(
                    text(
                        "SELECT title, body, mem_type, domain FROM agent_memory "
                        "WHERE agent_key = :agent_key AND status = 'active' "
                        "AND domain = :domain "
                        "ORDER BY updated_at DESC LIMIT :n"
                    ),
                    {"agent_key": agent_key, "domain": domain, "n": _MEMORY_TOP_N_PER_DOMAIN},
                )
                items.extend(
                    {
                        "title": r.title,
                        "body": r.body,
                        "mem_type": r.mem_type,
                        "domain": r.domain,
                    }
                    for r in rows.mappings().all()
                )
    except (OperationalError, ProgrammingError):
        # 批次 9 建 agent_memory 前表不存在（asyncpg UndefinedTable → ProgrammingError）；
        # 记忆注入是可选增强，任何取数失败都降级为空集，不阻塞每日计划。
        return []
    return items


async def _regime_block(session: AsyncSession, trade_date: date) -> dict[str, Any] | None:
    """当前市场阶段 + 最近一次日度核对结论（三步流程第一步的输入，无则 None）。"""
    from app.services.trading import market_regime

    regime = await market_regime.current_regime(session)
    if regime is None:
        return None
    payload: dict[str, Any] = {
        "regime_id": regime.id,
        "phase": regime.phase,
        "phase_label": regime.phase_label,
        "started_at": regime.started_at.isoformat(),
        "days_held": (trade_date - regime.started_at).days,
        "transfer_conditions": regime.transfer_conditions,
        "confidence": (
            float(regime.confidence) if regime.confidence is not None else None
        ),
    }
    check = await market_regime.latest_daily_check(session, trade_date=trade_date)
    if check is not None:
        payload["daily_check"] = {
            "stance": check.get("stance"),
            "rationale": check.get("rationale"),
            "triggered_condition": check.get("triggered_condition"),
        }
    return payload


async def _pending_thesis_rows(
    session: AsyncSession, agent_key: str
) -> tuple[list[Any], list[Any]]:
    """挂起 thesis 行 + 名下计划行（active/pending），供全景标注与锚点宇宙扩容。"""
    from app.models.agent_trading import AgentTradePlan
    from app.services.trading import agent_thesis_service

    theses = await agent_thesis_service.active_theses(session, agent_key=agent_key)
    if not theses:
        return [], []
    plans = (
        (
            await session.execute(
                select(AgentTradePlan)
                .where(
                    AgentTradePlan.agent_key == agent_key,
                    AgentTradePlan.thesis_id.in_([t.id for t in theses]),
                    AgentTradePlan.status.in_(["active", "pending"]),
                )
                .order_by(AgentTradePlan.plan_date.asc(), AgentTradePlan.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return theses, list(plans)


def _pending_theses_payload(
    theses: list[Any],
    plans: list[Any],
    trade_date: date,
    anchors: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """thesis 行 + 计划行 → 全景 payload（已等待天数 / 现价距离标注）。"""
    plans_by_thesis: dict[int, list[Any]] = {}
    for plan in plans:
        plans_by_thesis.setdefault(plan.thesis_id, []).append(plan)

    payload: list[dict[str, Any]] = []
    for thesis in theses:
        thesis_plans = [
            {
                "plan_id": p.id,
                "stock_code": p.stock_code,
                "plan_type": p.plan_type,
                "plan_date": p.plan_date.isoformat(),
                "status": p.status,
                "waited_days": (trade_date - p.plan_date).days,
                "buy_zone_low": float(p.buy_zone_low) if p.buy_zone_low is not None else None,
                "buy_zone_high": float(p.buy_zone_high) if p.buy_zone_high is not None else None,
                "target_price": float(p.target_price) if p.target_price is not None else None,
                "stop_loss": float(p.stop_loss),
                "position_pct": float(p.position_pct),
                "valid_until": p.valid_until.isoformat() if p.valid_until else None,
                "latest_close": (
                    anchors[p.stock_code]["close"] if p.stock_code in anchors else None
                ),
                "distance_to_buy_zone_pct": _distance_to_buy_zone(p, anchors),
            }
            for p in plans_by_thesis.get(thesis.id, [])
        ]
        payload.append(
            {
                "thesis_id": thesis.id,
                "direction": thesis.direction,
                "scope": thesis.scope,
                "target": thesis.target,
                "thesis": thesis.thesis,
                "invalidation_conditions": (thesis.invalidation_conditions or {}).get(
                    "conditions"
                )
                or [],
                "valid_until": thesis.valid_until.isoformat() if thesis.valid_until else None,
                "days_held": (trade_date - thesis.created_at.date()).days
                if thesis.created_at
                else None,
                "plans": thesis_plans,
            }
        )
    return payload


def _distance_to_buy_zone(plan: Any, anchors: dict[str, dict[str, Any]]) -> float | None:
    """现价相对 buy 触发位（区间上沿）的偏离 %：正=价在上沿上方（差多远才到），
    负=已进入区间；sell/无锚点/无区间为 None。"""
    if plan.plan_type != "buy" or plan.buy_zone_high is None:
        return None
    anchor = anchors.get(plan.stock_code)
    close = anchor.get("close") if anchor else None
    if not close:
        return None
    trigger = float(plan.buy_zone_high)
    return round((float(close) - trigger) / trigger * 100, 2)


async def _auction_recent(session: AsyncSession) -> dict[str, Any] | None:
    """指数集合竞价成交额近 5 日趋势（开盘前资金活跃度，方案 #11 §6.3）。"""
    from app.services.market import auction_service

    try:
        response = await auction_service.get_index_auction_trend(session, days=_AUCTION_DAYS)
    except Exception as exc:  # noqa: BLE001 —— 竞价序列为可选增强，失败降级空
        logger.warning("plan_input_auction_failed", error=str(exc))
        return None
    return {
        "dates": [d.isoformat() for d in response.dates],
        "series": [
            {"code": s.code, "name": s.name, "values_yi": s.values} for s in response.series
        ],
    }


async def _long_term_pillars(session: AsyncSession, trade_date: date) -> dict[str, Any]:
    """长线三支柱输入（仅 weekly cadence agent 注入）。

    支柱一趋势：全市场周度筛选 Top-N（周线 M60 硬门槛 + 技术面打分）；
    支柱二基本面：逐只财务健康（未覆盖/异常降级 ``{"covered": false}``，
    EM WAF 封锁下仅 23 只覆盖，解封后随采集扩面自动生效）；
    支柱三图谱：按代码反查产业链节点属性 + 各行业近 7 天链上提醒合流截断。
    """
    from app.repositories.chain import chain_alert_repository
    from app.repositories.chain.industry_chain_repository import (
        get_mappings_by_codes,
        list_refresh_targets,
    )
    from app.services.market.financial_service import get_health
    from app.services.trading.long_term_screener import screen_long_term_candidates

    candidates = await screen_long_term_candidates(session, trade_date, top_n=_LONG_TERM_TOP_N)
    codes = [c["stock_code"] for c in candidates]

    chain_by_code: dict[str, list[dict[str, Any]]] = {}
    try:
        for mapping, node in await get_mappings_by_codes(session, codes):
            chain_by_code.setdefault(mapping.stock_code, []).append(
                {
                    "industry": node.industry,
                    "node_name": node.node_name,
                    "node_type": node.node_type,
                    "chain_position": mapping.chain_position,
                    "revenue_ratio": float(mapping.revenue_ratio)
                    if mapping.revenue_ratio is not None
                    else None,
                    "avg_gross_margin": float(node.avg_gross_margin)
                    if node.avg_gross_margin is not None
                    else None,
                    "revenue_growth": float(node.revenue_growth)
                    if node.revenue_growth is not None
                    else None,
                    "bargaining_power": float(node.bargaining_power)
                    if node.bargaining_power is not None
                    else None,
                    "localization_rate": float(node.localization_rate)
                    if node.localization_rate is not None
                    else None,
                }
            )
    except Exception:
        logger.warning("long_term_pillars: 产业链映射反查失败，按未覆盖处理", exc_info=True)
    for c in candidates:
        c["chain_position"] = chain_by_code.get(c["stock_code"])

    alerts: list[dict[str, Any]] = []
    try:
        industries = await list_refresh_targets(session)
    except Exception:
        industries = []
    for industry, _user_ids in industries:
        try:
            rows = await chain_alert_repository.list_alerts(
                session, industry, days=_CHAIN_ALERT_WINDOW_DAYS
            )
        except Exception:
            continue
        alerts.extend(
            {
                "industry": r.industry,
                "alert_type": r.alert_type,
                "severity": r.severity,
                "title": r.title,
                "description": r.description,
                "affected_segments": r.affected_segments or [],
                "related_stock_codes": (r.related_stock_codes or [])[:5],
                "signal_date": r.signal_date.isoformat(),
            }
            for r in rows
        )
    alerts.sort(key=lambda a: (a["severity"], a["signal_date"]), reverse=True)

    for c in candidates:
        try:
            health = await get_health(session, c["stock_code"])
        except Exception:
            c["financial_health"] = {"covered": False}
            continue
        if health.report_date is None:
            c["financial_health"] = {"covered": False}
        else:
            c["financial_health"] = {
                "covered": True,
                "report_date": health.report_date.isoformat(),
                "metrics": health.metrics,
            }

    return {"candidates": candidates, "chain_alerts": alerts[:_CHAIN_ALERT_TOP_N]}


async def collect_plan_input(
    session: AsyncSession,
    agent: TradingAgent,
    account_id: int,
    trade_date: date,
    recorder: AgentRunRecorder | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """组装指定 Agent 的 LLM 输入，返回 (输入 dict, 人工移出代码清单)。

    传入 recorder 时按五步记录输入组装轨迹（D35 会话管理）：
    ``input.market_review``（复盘解读+涨停归因）→ ``input.kb_methodology``
    （方法论基座检索）→ ``input.context``（持仓/异动/记忆/人工移出）→
    ``input.price_anchors``（候选价格锚点，无锚点标的剔除出计划宇宙）→
    ``input.evolution``（regime 全景+竞价趋势+挂起 thesis 全景）。
    """
    review: dict[str, Any] | None = None
    attribution: dict[str, Any] | None = None
    async with (
        recorder.step(
            "input.market_review",
            "大盘复盘解读",
            payload_builder=lambda: {
                "sections": (review or {}).get("sections") or review,
                "limit_up_attribution": attribution,
            },
        )
        if recorder
        else nullcontext()
    ):
        review = await market_review_sections(session, trade_date)
        attribution = await _limit_up_attribution(session, trade_date)

    anomalies = await _stock_anomalies(session, trade_date)
    manual_removed = await _manual_removed_codes(session, agent.agent_key, trade_date)
    query_text = agent_methodology.build_retrieval_query(
        review.get("sections") or review, attribution, anomalies
    )
    methodology: dict[str, Any] | None = None
    async with (
        recorder.step(
            "input.kb_methodology",
            "方法论基座检索（KB 直读）",
            payload_builder=lambda: {
                "source_id": agent.methodology_source_id,
                "query": query_text,
                "relevant_counts": _relevant_counts(methodology),
                "methodology": methodology,
            },
        )
        if recorder
        else nullcontext()
    ):
        methodology = await agent_methodology.build_methodology_input(
            session,
            source_id=agent.methodology_source_id,
            query_text=query_text,
        )

    positions: list[dict[str, Any]] = []
    memories: list[dict[str, Any]] = []
    long_term_pillars: dict[str, Any] | None = None
    async with (
        recorder.step(
            "input.context",
            "持仓/异动/记忆/人工移出合并",
            payload_builder=lambda: {
                "stock_anomalies": anomalies,
                "positions": positions,
                "memories": memories,
                "manual_removed_codes": manual_removed,
            },
        )
        if recorder
        else nullcontext()
    ):
        positions = await _local_positions(session, account_id)
        memories = await _active_memories(session, agent.agent_key)

    # 长线三支柱（仅 weekly cadence）：候选并入锚点宇宙，无锚点同样剔除
    if agent.plan_cadence == "weekly":
        async with (
            recorder.step(
                "input.long_term_pillars",
                "长线三支柱（趋势筛选+财务+图谱）",
                payload_builder=lambda: {"pillars": long_term_pillars},
            )
            if recorder
            else nullcontext()
        ):
            long_term_pillars = await _long_term_pillars(session, trade_date)

    # 价格锚点（治幻觉价格）：无锚点标的从异动清单剔除（禁止出计划的宇宙）；
    # 挂起 thesis 名下计划标的先取行再并入锚点宇宙（跨日计划需要现价距离标注）
    anchors: dict[str, dict[str, Any]] = {}
    unanchored: list[str] = []
    theses: list[Any] = []
    thesis_plan_rows: list[Any] = []
    async with (
        recorder.step(
            "input.price_anchors",
            "候选价格锚点（库内日 K 优先，缺失现拉兜底）",
            payload_builder=lambda: {
                "codes": sorted(anchors),
                "unanchored_codes": unanchored,
                "anchors": anchors,
            },
        )
        if recorder
        else nullcontext()
    ):
        theses, thesis_plan_rows = await _pending_thesis_rows(session, agent.agent_key)
        pillar_codes = [c["stock_code"] for c in (long_term_pillars or {}).get("candidates") or []]
        anchors, unanchored = await _price_anchors(
            session,
            list(
                dict.fromkeys(
                    _candidate_codes(
                        attribution=attribution,
                        anomalies=anomalies,
                        positions=positions,
                    )
                    + pillar_codes
                    + sorted({p.stock_code for p in thesis_plan_rows})
                )
            ),
            trade_date,
        )
    if unanchored:
        anomalies = [a for a in anomalies if a["stock_code"] not in set(unanchored)]
        if long_term_pillars:
            long_term_pillars["candidates"] = [
                c for c in long_term_pillars["candidates"] if c["stock_code"] not in set(unanchored)
            ]

    # 演化输入（三步流程第一/二步素材，方案 #11 §6.3）：regime 全景 + 竞价
    # 趋势 + 挂起 thesis 全景（已等待天数/现价距离由锚点标注）
    market_regime_block: dict[str, Any] | None = None
    auction_recent: dict[str, Any] | None = None
    pending_theses: list[dict[str, Any]] = []
    async with (
        recorder.step(
            "input.evolution",
            "演化输入（regime 全景+竞价趋势+挂起 thesis 全景）",
            payload_builder=lambda: {
                "market_regime": market_regime_block,
                "auction_recent": auction_recent,
                "pending_theses": pending_theses,
            },
        )
        if recorder
        else nullcontext()
    ):
        market_regime_block = await _regime_block(session, trade_date)
        auction_recent = await _auction_recent(session)
        pending_theses = _pending_theses_payload(theses, thesis_plan_rows, trade_date, anchors)

    return (
        {
            "trade_date": trade_date.isoformat(),
            "market_review": review.get("sections") or review,
            "limit_up_attribution": attribution,
            "stock_anomalies": anomalies,
            "price_anchors": anchors,
            "unanchored_codes": unanchored,
            "positions": positions,
            "manual_removed_codes": manual_removed,
            "methodology": methodology,
            "memories": memories,
            "long_term_pillars": long_term_pillars,
            "market_regime": market_regime_block,
            "pending_theses": pending_theses,
            "auction_recent": auction_recent,
        },
        manual_removed,
    )


def _relevant_counts(methodology: dict[str, Any] | None) -> dict[str, int]:
    """四类检索命中数（method/theorem/concept/case），relevant 为合流 list 按
    point_type 分组计数；无命中返回空表。"""
    if not methodology:
        return {}
    relevant = methodology.get("relevant") or []
    if not isinstance(relevant, list):
        return {}
    counts: dict[str, int] = {}
    for item in relevant:
        if isinstance(item, dict) and isinstance(item.get("point_type"), str):
            counts[item["point_type"]] = counts.get(item["point_type"], 0) + 1
    return counts
