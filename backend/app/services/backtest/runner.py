"""回放回测：schema 隔离运行器（docs/arch/12-agent-replay-backtest.md §4.1）。

每实验一个独立 schema ``backtest_exp_<id>``：进化/审计表在 schema 内克隆重建
（序列独立），行情/日历表经 search_path 回落 public 只读；回放链路整子树通过
``session_factory_override`` 上下文切换 session 工厂（contextvars 按协程隔离，
支持并行实验），产品 service 代码零改动。跑完评分即弃 schema，结构化输出摘要
固化进 public.backtest_day_log（自包含可视化）。
"""

import asyncio
import json
import logging
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.clock import utc_now
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, session_factory_override
from app.models.backtest import BacktestBenchmark, BacktestDayLog, BacktestExperiment

logger = logging.getLogger(__name__)

# schema 内克隆的表：进化 9 张 + 运行审计 2 张 + 计划持久化触达的自选分组。
# LIKE 重建不含 FK（PG 特性），回放数据不需要跨表完整性约束。
CLONE_TABLES = [
    "agent_trade_plan",
    "agent_trade_plan_amendment",
    "paper_trade_exec_observation",
    "agent_thesis",
    "agent_prediction_ledger",
    "agent_market_regime",
    "agent_stock_selection",
    "agent_memory",
    "agent_llm_input_snapshot",
    "ai_analysis_result",
    "agent_run",
    "agent_run_step",
    "user_watchlist_group",
]

AGENTS = ("short-line", "long-line")


def schema_name(experiment_id: int) -> str:
    return f"backtest_exp_{experiment_id}"


def backtest_session_factory(schema: str) -> async_sessionmaker[AsyncSession]:
    """回放专用 session 工厂：进化表落 schema，行情表回落 public 只读。"""
    settings = get_settings()
    engine = create_async_engine(
        str(settings.database_url),
        connect_args={"server_settings": {"search_path": f"{schema},public"}},
        future=True,
    )
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )


async def prepare_schema(schema: str) -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        for t in CLONE_TABLES:
            # INCLUDING ALL 不复制 FK；id 默认仍指 public 序列，须重指 schema 内新序列
            await s.execute(
                text(f"CREATE TABLE IF NOT EXISTS {schema}.{t} (LIKE public.{t} INCLUDING ALL)")
            )
            await s.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {schema}.{t}_bt_id_seq START 1"))
            await s.execute(
                text(
                    f"ALTER TABLE {schema}.{t} ALTER COLUMN id "
                    f"SET DEFAULT nextval('{schema}.{t}_bt_id_seq')"
                )
            )
        # 纪律卡是静态行为约束（非未来信息），预填使计划提示词贴近真实系统；
        # 回插行保留原 id，克隆序列必须对齐 max(id)，否则 sediment 落库撞主键
        await s.execute(
            text(
                f"INSERT INTO {schema}.agent_memory "
                f"SELECT * FROM public.agent_memory "
                f"WHERE domain = 'trading_discipline'"
            )
        )
        await s.execute(
            text(
                f"SELECT setval('{schema}.agent_memory_bt_id_seq', "
                f"coalesce((SELECT max(id) FROM {schema}.agent_memory), 1), true)"
            )
        )
        await s.commit()


async def drop_schema(schema: str) -> None:
    async with AsyncSessionLocal() as s:
        await s.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        await s.commit()


async def _trading_days(start: date, end: date) -> list[date]:
    async with AsyncSessionLocal() as s:
        rows = await s.execute(
            text(
                "SELECT calendar_date FROM market_trade_calendar "
                "WHERE calendar_date BETWEEN :a AND :b AND is_trading AND market='cn' "
                "ORDER BY calendar_date"
            ),
            {"a": start, "b": end},
        )
        return [r[0] for r in rows]


def _plan_summary(r: Any) -> dict:
    content = r.content
    return {
        "cached": r.cached,
        "selections": [
            {"code": x.stock_code, "reason": x.reason[:60], "conf": x.confidence}
            for x in content.selections
        ],
        "plans": [
            {
                "type": p.plan_type,
                "code": p.stock_code,
                "zone": [p.buy_zone_low, p.buy_zone_high],
                "target": p.target_price,
                "stop": p.stop_loss,
                "pos_pct": p.position_pct,
            }
            for p in content.plans
        ],
        "stand_aside": content.stand_aside_reason,
        "regime_check": ({"stance": content.regime_check.stance} if content.regime_check else None),
    }


async def _log_day(experiment_id: int, trade_date: date, step: str, metrics: dict) -> None:
    # day_log 永远写 public（显式用全局工厂，不经 override）；day 级重试会重写
    # 同日步骤，upsert 覆盖 metrics
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    async with AsyncSessionLocal() as s:
        stmt = (
            pg_insert(BacktestDayLog)
            .values(
                experiment_id=experiment_id,
                trade_date=trade_date,
                step=step,
                status="ok",
                metrics=metrics,
            )
            .on_conflict_do_update(
                constraint="uq_backtest_day_log",
                set_={"status": "ok", "metrics": metrics},
            )
        )
        await s.execute(stmt)
        await s.commit()


async def run_day(
    factory: async_sessionmaker[AsyncSession], t: date, force_weekly: bool = False
) -> dict:
    """回放 T 日晚间链路（顺序同生产：18:35 复盘 → 20:10 周度 → 19:30 计划）。"""
    from app.services.review.market_review_generator import generate_market_review
    from app.services.review.market_weekly_review_generator import generate_weekly_review
    from app.services.trading import agent_plan_service, agent_registry
    from app.services.trading.agent_review_periods import is_period_end

    steps: dict[str, dict] = {}
    async with factory() as s:
        review = await generate_market_review(s, trade_date=t, regenerate=True)
        steps["review"] = {"cached": review.cached}
        if force_weekly or await is_period_end(s, "week", t):
            weekly = await generate_weekly_review(s, trade_date=t, force=force_weekly)
            steps["weekly_force" if force_weekly else "weekly_auto"] = weekly

        for key in AGENTS:
            agent = await agent_registry.get_agent(s, key)
            if agent is None or agent.status != "active":
                steps[f"plan_{key}"] = {"skipped": True}
                continue
            r = await agent_plan_service.generate_daily_plan(
                s, agent, trade_date=t, regenerate=True, trigger="manual"
            )
            steps[f"plan_{key}"] = _plan_summary(r)
    return steps


async def run_experiment(experiment_id: int) -> dict:
    """执行实验：schema 准备 → 逐日回放 → 评分 → 弃 schema。"""
    from app.services.backtest.scoring import score_schema

    async with AsyncSessionLocal() as s:
        exp = await s.get(BacktestExperiment, experiment_id)
        if exp is None:
            raise ValueError(f"experiment {experiment_id} not found")
        exp.status = "running"
        exp.started_at = utc_now()
        window = (exp.window_start, exp.window_end)
        benchmark = None
        if exp.benchmark_id is not None:
            benchmark = await s.get(BacktestBenchmark, exp.benchmark_id)
        await s.commit()

    schema = schema_name(experiment_id)
    factory = backtest_session_factory(schema)
    try:
        await prepare_schema(schema)
        days = await _trading_days(*window)
        if not days:
            raise ValueError(f"窗口 {window} 无交易日")
        with session_factory_override(factory):
            for i, t in enumerate(days):
                # 链路幂等（regenerate 覆盖 / ledger、plan upsert / settle 跳过已结算），
                # LLM 偶发「tool call 缺失」类失败整日重跑一次兜底（生产靠 celery 重试）
                try:
                    steps = await run_day(factory, t, force_weekly=(i == 0))
                except Exception:
                    await asyncio.sleep(20)
                    steps = await run_day(factory, t, force_weekly=(i == 0))
                for step, metrics in steps.items():
                    await _log_day(experiment_id, t, step, metrics)
                logger.info("backtest day done exp=%s date=%s", experiment_id, t)

        summary = await score_schema(factory, window, benchmark)
    except Exception as exc:
        async with AsyncSessionLocal() as s:
            exp = await s.get(BacktestExperiment, experiment_id)
            assert exp is not None
            exp.status = "failed"
            exp.error_msg = str(exc)[:4000]
            exp.finished_at = utc_now()
            await s.commit()
        await drop_schema(schema)
        raise

    async with AsyncSessionLocal() as s:
        exp = await s.get(BacktestExperiment, experiment_id)
        assert exp is not None
        exp.status = "done"
        exp.score_summary = summary
        exp.finished_at = utc_now()
        await s.commit()
    await drop_schema(schema)
    return summary


def dump_summary(summary: dict) -> str:
    return json.dumps(summary, ensure_ascii=False, default=str, indent=2)
