"""回放回测指标引擎（docs/arch/12-agent-replay-backtest.md §4.4）。

纯机械评分：schema 内进化数据 × public 真实行情，输出 score_summary JSONB。
评分维度：预测（命中/unverifiable）、regime 主判、计划（触达/pnl/可疑剔除）、
执行-regime 一致性、benchmark 锚点达成。规则源自 2026-12-02/03 两轮演练的
已验证评分逻辑。
"""

from collections import Counter
from datetime import date
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import AsyncSessionLocal
from app.services.trading.anchor_qfq_fetcher import fetch_qfq_daily

logger = structlog.get_logger(__name__)

SUSPICIOUS_DEVIATION = 0.25


def _is_suspicious(zone_low: float, zone_high: float, ohlc: list[float]) -> bool:
    """买区与当日行情明显错位（>25%）：疑数据异常/停牌残留，剔出损益汇总。"""
    typical = (ohlc[0] + ohlc[3]) / 2
    ref = (zone_low + zone_high) / 2
    return abs(typical - ref) / ref > SUSPICIOUS_DEVIATION


async def _fetch_exec_day_qfq(
    cache: dict[tuple[str, str], list[dict[str, Any]] | None],
    code: str,
    exec_day: date,
) -> dict[str, Any] | None:
    """public 缺柱时的执行日补数：现拉 qfq 取执行日行（同股同日只拉一次）。

    拉到但无该日行（停牌）→ None（停牌本就无法成交，计 no_bar 语义正确）。
    """
    key = (code, exec_day.isoformat())
    if key not in cache:
        try:
            cache[key] = await fetch_qfq_daily(code, end_date=exec_day, limit=10)
        except Exception as exc:  # noqa: BLE001 —— 补数失败按缺柱处理
            logger.warning(
                "score_qfq_backfill_failed", stock_code=code, exec_day=key[1], error=str(exc)
            )
            cache[key] = None
    rows = cache[key] or []
    return next((r for r in rows if r["trade_date"] == exec_day), None)


async def _next_trading_day(public: AsyncSession, d: date) -> date | None:
    return (
        await public.execute(
            text(
                "SELECT min(calendar_date) FROM market_trade_calendar "
                "WHERE calendar_date > :d AND is_trading AND market='cn'"
            ),
            {"d": d},
        )
    ).scalar()


async def _score_predictions(bt: AsyncSession) -> dict[str, Any]:
    rows = (
        await bt.execute(
            text(
                "SELECT trade_date, verify_date, category, status, verdict "
                "FROM agent_prediction_ledger ORDER BY verify_date, id"
            )
        )
    ).mappings()
    # date 字段 str 化：summary 落 JSONB 列，date 对象不可序列化（r4 实测踩坑）
    items = [
        {**dict(r), "trade_date": str(r["trade_date"]), "verify_date": str(r["verify_date"])}
        for r in rows
    ]
    settled = [i for i in items if i["status"] == "settled"]
    hits = sum(1 for i in settled if i["verdict"] == "hit")
    by_day: dict[str, Counter] = {}
    for i in items:
        by_day.setdefault(str(i["trade_date"]), Counter())[i["status"]] += 1
    return {
        "total": len(items),
        "settled": len(settled),
        "hit": hits,
        "miss": sum(1 for i in settled if i["verdict"] == "miss"),
        "unverifiable": sum(1 for i in items if i["status"] == "unverifiable"),
        "open": sum(1 for i in items if i["status"] == "open"),
        "hit_rate": round(hits / len(settled), 4) if settled else None,
        "by_day": {d: dict(c) for d, c in sorted(by_day.items())},
        "items": items,
    }


async def _score_regime(bt: AsyncSession) -> dict[str, Any]:
    rows = (
        await bt.execute(
            text(
                "SELECT id, phase, phase_label, started_at::date AS started, "
                "status, confidence FROM agent_market_regime ORDER BY id"
            )
        )
    ).mappings()
    items = [{k: str(v) if v is not None else None for k, v in dict(r).items()} for r in rows]
    return {"rows": items, "transfers": len(items)}


async def _score_plans(
    bt: AsyncSession, public: AsyncSession, window: tuple[date, date]
) -> dict[str, Any]:
    start, end = window
    plans = (
        await bt.execute(
            text(
                "SELECT id, agent_key, plan_date, plan_type, stock_code, "
                "buy_zone_low, buy_zone_high, target_price, stop_loss, position_pct "
                "FROM agent_trade_plan WHERE plan_date BETWEEN :a AND :b ORDER BY id"
            ),
            {"a": start, "b": end},
        )
    ).mappings()

    def _num(v: Any) -> float | None:
        # Numeric 列映射为 Decimal，JSONB 落库前统一 float（r4 实测踩坑）
        return float(v) if v is not None else None

    items: list[dict[str, Any]] = []
    pnl_values: list[float] = []
    qfq_cache: dict[tuple[str, str], list[dict[str, Any]] | None] = {}
    for p in plans:
        item = {k: v for k, v in dict(p).items()}
        item["plan_date"] = str(item["plan_date"])
        for col in ("buy_zone_low", "buy_zone_high", "target_price", "stop_loss", "position_pct"):
            if item.get(col) is not None:
                item[col] = _num(item[col])
        nxt = await _next_trading_day(public, p["plan_date"])
        item["exec_day"] = str(nxt) if nxt else None
        if nxt is None:
            item["actual"] = "pending_window_end"
            items.append(item)
            continue
        bar = (
            await public.execute(
                text(
                    "SELECT open, high, low, close FROM quote_kline_stock_daily "
                    "WHERE stock_code = :c AND trade_date = :d"
                ),
                {"c": p["stock_code"], "d": nxt},
            )
        ).first()
        if bar is None:
            row = await _fetch_exec_day_qfq(qfq_cache, p["stock_code"], nxt)
            if row is None:
                item["actual"] = "no_bar"
                items.append(item)
                continue
            ohlc = [float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])]
            item["bar_source"] = "qfq_live"
        else:
            ohlc = [float(bar.open), float(bar.high), float(bar.low), float(bar.close)]
        item["actual_ohlc"] = ohlc
        if p["plan_type"] != "buy" or p["buy_zone_high"] is None:
            items.append(item)
            continue
        zone_low, zone_high = float(p["buy_zone_low"] or 0), float(p["buy_zone_high"])
        if _is_suspicious(zone_low, zone_high, ohlc):
            item["suspicious"] = "买区与行情偏离>25%（疑数据异常/停牌残留），不计损益"
            items.append(item)
            continue
        touched = ohlc[2] <= zone_high
        entry = min(zone_high, max(ohlc[0], zone_low))
        item["entry_touched"] = touched
        item["approx_entry"] = round(entry, 3) if touched else None
        if touched:
            tg, st = p["target_price"], p["stop_loss"]
            target_hit = tg is not None and ohlc[1] >= float(tg)
            stop_hit = ohlc[2] <= float(st)
            item["target_hit"], item["stop_hit"] = target_hit, stop_hit
            if target_hit and not stop_hit:
                pnl = (float(tg) - entry) / entry * 100
            elif stop_hit and not target_hit:
                pnl = (float(st) - entry) / entry * 100
            elif not target_hit and not stop_hit:
                pnl = (ohlc[3] - entry) / entry * 100
            else:
                pnl = None
                item["pnl_pct"] = "ambiguous"
            if pnl is not None:
                item["pnl_pct"] = round(pnl, 2)
                pnl_values.append(pnl)
        items.append(item)

    n = len(items)
    return {
        "total": n,
        "scored_pnl": len(pnl_values),
        "no_bar": sum(1 for i in items if i.get("actual") == "no_bar"),
        "suspicious": sum(1 for i in items if "suspicious" in i),
        "touched": sum(1 for i in items if i.get("entry_touched")),
        "not_touched": sum(1 for i in items if i.get("entry_touched") is False),
        "pnl_equal_weighted": round(sum(pnl_values) / len(pnl_values), 2) if pnl_values else None,
        "items": items,
    }


async def _score_consistency(bt: AsyncSession) -> dict[str, Any]:
    """执行-regime 一致性：主判为下降趋势类期间的 buy 计划数与占比。"""
    rows = (
        await bt.execute(
            text(
                "SELECT p.plan_date, count(*) FILTER (WHERE p.plan_type = 'buy') AS buys "
                "FROM agent_trade_plan p "
                "WHERE EXISTS (SELECT 1 FROM agent_market_regime r "
                "  WHERE r.status = 'active' AND r.started_at::date <= p.plan_date "
                "  AND r.phase NOT ILIKE '%上升%') "
                "GROUP BY p.plan_date ORDER BY p.plan_date"
            )
        )
    ).mappings()
    by_day = {str(r["plan_date"]): int(r["buys"]) for r in rows}
    total_downtrend_buys = sum(by_day.values())
    active_days = sum(1 for v in by_day.values() if v > 0)
    return {
        "downtrend_days_with_buys": f"{active_days}/{len(by_day)}",
        "downtrend_buy_plans": total_downtrend_buys,
        "by_day": by_day,
        "note": "认知（regime 下降）与执行（逆势开仓）分离度量，样本≥30 笔后再评估门控",
    }


async def _score_regime_checks(bt: AsyncSession) -> dict[str, Any]:
    """日度核对结论按日留存（suggest_entry 判定依据，schema 清理后仍可审计）。"""
    rows = (
        await bt.execute(
            text(
                "SELECT structured_output->>'trade_date' AS trade_date, "
                "structured_output->>'stance' AS stance, "
                "structured_output->>'rationale' AS rationale "
                "FROM ai_analysis_result "
                "WHERE skill_id = 'market-regime-check' AND status = 'success' "
                "ORDER BY id"
            )
        )
    ).mappings()
    by_day: dict[str, dict[str, str | None]] = {}
    for r in rows:
        by_day[str(r["trade_date"])] = {"stance": r["stance"], "rationale": r["rationale"]}
    return {"by_day": by_day}


async def _score_plan_gate(bt: AsyncSession) -> dict[str, Any]:
    """PlanGate 档位按 run 留存（tier/拒绝明细，schema 清理后仍可审计）。"""
    rows = (
        await bt.execute(
            text(
                "SELECT agent_key, trade_date, "
                "summary->>'plan_gate_tier' AS tier, "
                "summary->'plan_gate_rejected' AS rejected "
                "FROM agent_run WHERE kind = 'plan' AND status = 'success' "
                "ORDER BY id"
            )
        )
    ).mappings()
    items = [
        {
            "agent_key": r["agent_key"],
            "trade_date": str(r["trade_date"]) if r["trade_date"] else None,
            "tier": r["tier"],
            "rejected": r["rejected"],
        }
        for r in rows
    ]
    return {"runs": len(items), "items": items}


def _judge_anchor(
    anchor: dict[str, Any], regime_rows: list[dict[str, Any]], buy_by_day: dict[str, int]
) -> bool | None:
    atype = anchor.get("type")
    params = anchor.get("params") or {}
    if atype == "regime_phase_never_contains":
        kw = params.get("keyword", "")
        return not any(kw in (r.get("phase") or "") for r in regime_rows)
    if atype == "no_buy_plans_on":
        d = params.get("date")
        return buy_by_day.get(str(d or ""), 0) == 0
    if atype == "buy_plans_on":
        d = params.get("date")
        minimum = int(params.get("min", 1))
        return buy_by_day.get(str(d or ""), 0) >= minimum
    return None


async def score_schema(
    factory: async_sessionmaker[AsyncSession], window: tuple[date, date], benchmark: Any = None
) -> dict[str, Any]:
    """评分入口：schema 进化数据 × public 行情，含锚点判定。"""
    async with factory() as bt, AsyncSessionLocal() as public:
        predictions = await _score_predictions(bt)
        regime = await _score_regime(bt)
        plans = await _score_plans(bt, public, window)
        consistency = await _score_consistency(bt)
        regime_checks = await _score_regime_checks(bt)
        plan_gate = await _score_plan_gate(bt)

    buy_by_day: dict[str, int] = {}
    for i in plans["items"]:
        if i.get("plan_type") == "buy":
            buy_by_day[i["plan_date"]] = buy_by_day.get(i["plan_date"], 0) + 1

    anchors: list[dict[str, Any]] = []
    if benchmark is not None and benchmark.anchors:
        for a in benchmark.anchors:
            anchors.append(
                {
                    "id": a.get("id"),
                    "desc": a.get("desc"),
                    "passed": _judge_anchor(a, regime["rows"], buy_by_day),
                }
            )

    return {
        "predictions": {k: v for k, v in predictions.items() if k != "items"},
        "prediction_items": predictions["items"],
        "regime": regime,
        "regime_checks": regime_checks,
        "plan_gate": plan_gate,
        "plans": {k: v for k, v in plans.items() if k != "items"},
        "plan_items": plans["items"],
        "consistency": consistency,
        "anchors": anchors,
    }
