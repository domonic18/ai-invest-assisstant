"""Agent 进化链路时间回放驱动（staging 历史演练用）。

假装只知道 T 日收盘前的数据，逐日重放真实晚间链路
（复盘 → [周期末/首日强制 周度重判] → 预测登记/机械结算 →
regime 日度核对 → 双 Agent 计划），事后用实际行情机械评分。
全程只清空/恢复快照 9 张进化表 + 回滚 3 张审计表水位，生产数据不动。

用法（celery-worker-heavy 容器内，宿主侧 docker compose exec）：
  python scripts/replay_pipeline.py verify 2026-09-28 2026-10-20   # 跑前检查
  python scripts/replay_pipeline.py backup
  python scripts/replay_pipeline.py reset
  python scripts/replay_pipeline.py day 2026-09-28 fw               # fw=强制周度建立基线
  python scripts/replay_pipeline.py day 2026-09-29                   # 之后逐日
  python scripts/replay_pipeline.py score
  python scripts/replay_pipeline.py restore

时段纪律：回放会清空实盘进化表，只在「晚间链路结束后～次日 09:00 前」或
白天 10:00-18:00 跑，避开 09:26 盘前 / 18:35 复盘 / 19:30 计划 / 20:10 周度
调度点；跑完 score 先落盘再 restore，结果拷回工作区 ledger/replay/ 留底。
"""

import argparse
import asyncio
import json
from datetime import date

from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.services.trading.anchor_qfq_fetcher import fetch_qfq_daily

# 恢复插入必须父表在前（amendment.plan_id → agent_trade_plan 等 FK）
BAK_TABLES = [
    "agent_trade_plan",
    "agent_trade_plan_amendment",
    "paper_trade_exec_observation",
    "agent_thesis",
    "agent_prediction_ledger",
    "agent_market_regime",
    "agent_stock_selection",
    "agent_memory",
    "agent_llm_input_snapshot",
]
AUDIT_TABLES = ["ai_analysis_result", "agent_run", "collector_log"]
STATE = "/tmp/replay_state.json"


def _dump(obj: object) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str), flush=True)


async def phase_verify(start_iso: str, end_iso: str) -> None:
    start, end = date.fromisoformat(start_iso), date.fromisoformat(end_iso)
    problems: list[str] = []
    async with AsyncSessionLocal() as s:
        leftover = (
            await s.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_name LIKE '\\_replay\\_bak%' ESCAPE '\\'"
                )
            )
        ).scalars()
        if leftover:
            problems.append(f"残留 _replay_bak 表（上次回放未清理干净）: {list(leftover)}")

        days = [
            r[0]
            for r in (
                await s.execute(
                    text(
                        "SELECT calendar_date FROM market_trade_calendar "
                        "WHERE calendar_date BETWEEN :a AND :b AND is_trading "
                        "AND market='cn' ORDER BY calendar_date"
                    ),
                    {"a": start, "b": end},
                )
            ).scalars()
        ]
        if not days:
            problems.append(f"交易日历未覆盖 [{start}, {end}]")
        n_kline = (
            await s.execute(
                text(
                    "SELECT count(DISTINCT trade_date) FROM quote_kline_stock_daily "
                    "WHERE trade_date BETWEEN :a AND :b"
                ),
                {"a": start, "b": end},
            )
        ).scalar()
        n_sector = (
            await s.execute(
                text(
                    "SELECT count(DISTINCT trade_date) FROM quote_kline_sector_daily "
                    "WHERE trade_date BETWEEN :a AND :b"
                ),
                {"a": start, "b": end},
            )
        ).scalar()
        if days and n_kline < len(days) * 0.9:
            problems.append(f"个股日 K 覆盖不足：{n_kline} 个交易日有数据 < 90%×{len(days)}")
        if days and n_sector < len(days):
            problems.append(f"板块日 K 缺日：{n_sector}/{len(days)}（复盘资金面依赖板块数据）")
    _dump(
        {
            "verify": "ok" if not problems else "PROBLEMS",
            "trading_days": [str(d) for d in days],
            "kline_days": n_kline,
            "sector_kline_days": n_sector,
            "problems": problems,
            "note": "时段纪律：避开 09:26/18:35/19:30/20:10 调度点；score 落盘后再 restore",
        }
    )


async def phase_backup() -> None:
    state: dict = {"tables": {}, "watermark": {}}
    async with AsyncSessionLocal() as s:
        for t in BAK_TABLES:
            await s.execute(text(f"DROP TABLE IF EXISTS _replay_bak_{t}"))
            await s.execute(text(f"CREATE TABLE _replay_bak_{t} AS SELECT * FROM {t}"))
            state["tables"][t] = (await s.execute(text(f"SELECT count(*) FROM {t}"))).scalar()
        for a in AUDIT_TABLES:
            state["watermark"][a] = (
                await s.execute(text(f"SELECT coalesce(max(id), 0) FROM {a}"))
            ).scalar()
        await s.commit()
    with open(STATE, "w") as f:
        json.dump(state, f)
    _dump({"backup": state})


async def phase_reset() -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(text(f"TRUNCATE {', '.join(BAK_TABLES)} RESTART IDENTITY"))
        # 纪律卡是静态行为约束（非未来信息），回放期间保留，使计划提示词贴近真实系统
        await s.execute(
            text(
                "INSERT INTO agent_memory SELECT * FROM _replay_bak_agent_memory "
                "WHERE domain = 'trading_discipline'"
            )
        )
        # 回插行保留原 id，RESTART IDENTITY 不推进序列 → 后续 INSERT 撞主键。
        # 必须在 reset 内对齐序列（2026-12-02 演练实测踩坑）
        for t in BAK_TABLES:
            await s.execute(
                text(
                    f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), "
                    f"coalesce((SELECT max(id) FROM {t}), 1), true)"
                )
            )
        await s.commit()
    _dump({"reset": "ok", "kept_discipline": True, "sequences_aligned": True})


async def phase_day(iso: str, force_weekly: bool = False) -> None:
    from app.services.review.market_review_generator import generate_market_review
    from app.services.review.market_weekly_review_generator import generate_weekly_review
    from app.services.trading import agent_plan_service, agent_registry
    from app.services.trading.agent_review_periods import is_period_end

    t = date.fromisoformat(iso)
    # 真实晚间顺序：18:35 复盘（此时 regime 尚不存在/为昨日状态）→ 20:10 周度重判
    async with AsyncSessionLocal() as s:
        review = await generate_market_review(s, trade_date=t, regenerate=True)
        _dump({"step": "review", "trade_date": iso, "cached": review.cached})
        if force_weekly or await is_period_end(s, "week", t):
            weekly = await generate_weekly_review(s, trade_date=t, force=force_weekly)
            _dump({"step": "weekly_force" if force_weekly else "weekly_auto", **weekly})

        for key in ("short-line", "long-line"):
            agent = await agent_registry.get_agent(s, key)
            if agent is None or agent.status != "active":
                _dump({"step": "plan_skip", "agent": key, "status": getattr(agent, "status", None)})
                continue
            # trigger 必须是合法枚举：chk_agent_run_trigger 仅认 scheduled/manual
            r = await agent_plan_service.generate_daily_plan(
                s, agent, trade_date=t, regenerate=True, trigger="manual"
            )
            _dump(
                {
                    "step": "plan",
                    "agent": key,
                    "trade_date": iso,
                    "cached": r.cached,
                    "n_selections": len(r.content.selections),
                    "selections": [
                        {"code": x.stock_code, "reason": x.reason[:60], "conf": x.confidence}
                        for x in r.content.selections
                    ],
                    "n_plans": len(r.content.plans),
                    "plans": [
                        {
                            "type": p.plan_type,
                            "code": p.stock_code,
                            "strategy": p.strategy,
                            "zone": [p.buy_zone_low, p.buy_zone_high],
                            "target": p.target_price,
                            "stop": p.stop_loss,
                            "pos_pct": p.position_pct,
                            "basis": p.basis[:80],
                        }
                        for p in r.content.plans
                    ],
                    "stand_aside": r.content.stand_aside_reason,
                    "regime_check": {
                        "stance": r.content.regime_check.stance,
                        "rationale": r.content.regime_check.rationale[:80],
                    }
                    if r.content.regime_check
                    else None,
                    "theses": [
                        {
                            "ref": x.ref,
                            "direction": x.direction,
                            "scope": x.scope,
                            "target": x.target,
                            "thesis": x.thesis[:100],
                        }
                        for x in r.content.theses
                    ],
                }
            )


def _is_suspicious(zone_low: float, zone_high: float, ohlc: list[float]) -> bool:
    """买区与当日行情明显错位（>25%）：疑数据异常/停牌残留，剔出损益汇总。"""
    typical = (ohlc[0] + ohlc[3]) / 2
    ref = (zone_low + zone_high) / 2
    return abs(typical - ref) / ref > 0.25


async def _fetch_exec_day_qfq(
    cache: dict[str, list[dict] | None], code: str, exec_day: date
) -> dict | None:
    """public 缺柱时的执行日补数（与 backtest/scoring.py 同口径）。"""
    if code not in cache:
        try:
            cache[code] = await fetch_qfq_daily(code, end_date=exec_day, limit=10)
        except Exception as exc:  # noqa: BLE001 —— 补数失败按缺柱处理
            print(f"[score] qfq backfill failed {code}@{exec_day}: {exc}", flush=True)
            cache[code] = None
    rows = cache[code] or []
    return next((r for r in rows if r["trade_date"] == exec_day), None)


async def phase_score() -> None:
    out: dict = {}
    async with AsyncSessionLocal() as s:
        out["predictions"] = [
            dict(r)
            for r in (
                await s.execute(
                    text(
                        "SELECT trade_date, verify_date, category, left(prediction, 100) AS pred, "
                        "status, verdict, left(coalesce(actual_outcome, ''), 130) AS outcome "
                        "FROM agent_prediction_ledger ORDER BY verify_date, id"
                    )
                )
            ).mappings()
        ]
        out["regime"] = [
            dict(r)
            for r in (
                await s.execute(
                    text(
                        "SELECT id, phase, phase_label, started_at::date, status, confidence "
                        "FROM agent_market_regime ORDER BY id"
                    )
                )
            ).mappings()
        ]
        checks = []
        rows = (
            await s.execute(
                text(
                    "SELECT DISTINCT skill_id FROM ai_analysis_result "
                    "WHERE skill_id ILIKE '%regime%'"
                )
            )
        ).scalars()
        for sk in rows:
            checks += [
                dict(r)
                for r in (
                    await s.execute(
                        text(
                            "SELECT skill_id, structured_output->>'trade_date' AS td, "
                            "structured_output->'stance' AS stance, "
                            "left(structured_output->>'rationale', 120) AS rationale "
                            "FROM ai_analysis_result WHERE skill_id = :sk "
                            "AND structured_output->>'trade_date' >= :start ORDER BY id"
                        ),
                        {"sk": sk, "start": "2026-01-01"},
                    )
                ).mappings()
            ]
        out["regime_daily_checks"] = checks

        plans = (
            await s.execute(
                text(
                    "SELECT id, agent_key, plan_date, plan_type, stock_code, buy_zone_low, "
                    "buy_zone_high, target_price, stop_loss, position_pct, status "
                    "FROM agent_trade_plan ORDER BY id"
                )
            )
        ).mappings()
        scored = []
        qfq_cache: dict[str, list[dict] | None] = {}
        for p in plans:
            item = dict(p)
            nxt = (
                await s.execute(
                    text(
                        "SELECT min(calendar_date) FROM market_trade_calendar "
                        "WHERE calendar_date > :d AND is_trading AND market='cn'"
                    ),
                    {"d": p["plan_date"]},
                )
            ).scalar()
            item["exec_day"] = str(nxt) if nxt else None
            if nxt is None:
                scored.append(item)
                continue
            bar = (
                await s.execute(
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
                    scored.append(item)
                    continue
                ohlc = [
                    float(row["open"]),
                    float(row["high"]),
                    float(row["low"]),
                    float(row["close"]),
                ]
                item["bar_source"] = "qfq_live"
            else:
                ohlc = [float(bar.open), float(bar.high), float(bar.low), float(bar.close)]
            item["actual_ohlc"] = ohlc
            if p["plan_type"] == "buy" and p["buy_zone_high"] is not None:
                zone_low = float(p["buy_zone_low"] or 0)
                zone_high = float(p["buy_zone_high"])
                if _is_suspicious(zone_low, zone_high, ohlc):
                    item["suspicious"] = "买区与行情偏离>25%（疑数据异常/停牌残留），不计损益"
                    scored.append(item)
                    continue
                touched = ohlc[2] <= zone_high
                entry = min(zone_high, max(ohlc[0], zone_low))
                item["entry_touched"] = touched
                item["approx_entry"] = round(entry, 3) if touched else None
                if touched:
                    tg, st = p["target_price"], p["stop_loss"]
                    item["target_hit"] = tg is not None and ohlc[1] >= float(tg)
                    item["stop_hit"] = ohlc[2] <= float(st)
                    if item["target_hit"] and not item["stop_hit"]:
                        item["pnl_pct"] = round((float(tg) - entry) / entry * 100, 2)
                    elif item["stop_hit"] and not item["target_hit"]:
                        item["pnl_pct"] = round((float(st) - entry) / entry * 100, 2)
                    elif not item["target_hit"] and not item["stop_hit"]:
                        item["pnl_pct"] = round((ohlc[3] - entry) / entry * 100, 2)
                    else:
                        item["pnl_pct"] = "ambiguous(同日both)"
            elif p["plan_type"] == "sell":
                item["target_hit"] = p["target_price"] is not None and ohlc[1] >= float(
                    p["target_price"]
                )
                item["stop_hit"] = ohlc[2] <= float(p["stop_loss"])
            scored.append(item)
        out["plans_scored"] = scored
    _dump(out)


async def phase_restore() -> None:
    with open(STATE) as f:
        state = json.load(f)
    # 数据恢复独立成事务：任一步失败可直接重跑（TRUNCATE+INSERT 同事务回滚）
    async with AsyncSessionLocal() as s:
        await s.execute(text(f"TRUNCATE {', '.join(BAK_TABLES)} RESTART IDENTITY"))
        for t in BAK_TABLES:
            await s.execute(text(f"INSERT INTO {t} SELECT * FROM _replay_bak_{t}"))
            n = (await s.execute(text(f"SELECT count(*) FROM {t}"))).scalar()
            assert n == state["tables"][t], f"{t}: {n} != {state['tables'][t]}"
            seq = (
                await s.execute(text("SELECT pg_get_serial_sequence(:t, 'id')"), {"t": t})
            ).scalar()
            if seq:
                mx = (await s.execute(text(f"SELECT coalesce(max(id), 1) FROM {t}"))).scalar()
                await s.execute(text(f"SELECT setval('{seq}', {mx}, true)"))
        for a, wm in state["watermark"].items():
            await s.execute(text(f"DELETE FROM {a} WHERE id > :wm"), {"wm": wm})
        await s.commit()
    # DROP 在数据事务提交之后单独执行并提交（同事务混排曾致回滚残留 bak 表）
    async with AsyncSessionLocal() as s:
        for t in BAK_TABLES:
            await s.execute(text(f"DROP TABLE IF EXISTS _replay_bak_{t}"))
        await s.commit()
    _dump({"restore": "ok", "counts": state["tables"], "watermark": state["watermark"]})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("phase", choices=["verify", "backup", "reset", "day", "score", "restore"])
    ap.add_argument("iso", nargs="?", default=None)
    ap.add_argument("fw", nargs="?", default=None, help="'fw' = 强制周度重判建立 regime 基线")
    ap.add_argument("--end", default=None, help="verify 的区间终点")
    args = ap.parse_args()
    if args.phase == "verify":
        asyncio.run(phase_verify(args.iso, args.end or args.iso))
    elif args.phase == "backup":
        asyncio.run(phase_backup())
    elif args.phase == "reset":
        asyncio.run(phase_reset())
    elif args.phase == "day":
        asyncio.run(phase_day(args.iso, args.fw == "fw"))
    elif args.phase == "score":
        asyncio.run(phase_score())
    elif args.phase == "restore":
        asyncio.run(phase_restore())


if __name__ == "__main__":
    main()
