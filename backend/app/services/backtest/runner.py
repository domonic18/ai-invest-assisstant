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

from app.core.clock import as_of_date, utc_now
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, Base, session_factory_override
from app.core.locking import lock_namespace
from app.models.agent_evolution import (
    AgentLLMInputSnapshot,
    AgentMarketRegime,
    AgentPredictionLedger,
    AgentThesis,
)
from app.models.agent_run import AgentRun, AgentRunStep
from app.models.agent_trading import (
    AgentMemory,
    AgentStockSelection,
    AgentTradePlan,
    AgentTradePlanAmendment,
)
from app.models.ai_analysis_result import AiAnalysisResult
from app.models.backtest import BacktestBenchmark, BacktestDayLog, BacktestExperiment
from app.models.paper_trade import PaperTradeExecObservation, PaperTradeExecution
from app.models.watchlist import UserWatchlistGroup

logger = logging.getLogger(__name__)

# schema 内克隆的表：进化 9 张 + 运行审计 2 张 + 计划持久化触达的自选分组 +
# 持仓聚合表（计划输入 _local_positions 读它；不克隆会回落 public 读到生产实时
# 持仓——回放应当从空仓起点开始，盘中执行环不在回放范围，schema 内恒空）。
# 从 ORM 模型类派生（非裸表名）：模型改名/漏配在导入期即暴露，而非运行期写错库。
# LIKE 重建不含 FK（PG 特性），回放数据不需要跨表完整性约束。
CLONE_MODELS: tuple[type[Base], ...] = (  # ORM 模型类，取 __tablename__
    AgentTradePlan,
    AgentTradePlanAmendment,
    PaperTradeExecObservation,
    PaperTradeExecution,
    AgentThesis,
    AgentPredictionLedger,
    AgentMarketRegime,
    AgentStockSelection,
    AgentMemory,
    AgentLLMInputSnapshot,
    AiAnalysisResult,
    AgentRun,
    AgentRunStep,
    UserWatchlistGroup,
)
CLONE_TABLES = [m.__tablename__ for m in CLONE_MODELS]

# 水位审计表：晚间链路回放子树确实会写、且实验时段（白天/深夜）生产静默的表。
# paper_trade_exec_observation / paper_trade_execution（盘中 intraday 服务写）
# 与 user_watchlist_group（前端写）被外部进程正常写入，纳入必误报（nov-rebound
# 三实验实测），排除。
AUDIT_TABLES = tuple(
    t
    for t in CLONE_TABLES
    if t not in ("paper_trade_exec_observation", "paper_trade_execution", "user_watchlist_group")
)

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
        # 回插行保留原 id，克隆序列必须对齐 max(id)，否则 sediment 落库撞主键。
        # ON CONFLICT：残留 schema 重跑（进程被杀后直接重派）时幂等
        await s.execute(
            text(
                f"INSERT INTO {schema}.agent_memory "
                f"SELECT * FROM public.agent_memory "
                f"WHERE domain = 'trading_discipline' "
                f"ON CONFLICT (id) DO NOTHING"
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
    """回放 T 日晚间链路（顺序同生产：18:35 复盘 → 20:10 周度 → 19:30 计划）。

    整日包在 ``as_of_date(t)`` 内：所有「读最新数据」的路径（最近交易日解析、
    锚点兜底现拉、竞价近 N 日）截断到 T，杜绝回放读到回放日之后的真实行情。
    """
    from app.services.review.market_review_generator import generate_market_review
    from app.services.review.market_weekly_review_generator import generate_weekly_review
    from app.services.trading import agent_plan_service, agent_registry
    from app.services.trading.agent_review_periods import is_period_end

    steps: dict[str, dict] = {}
    with as_of_date(t):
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


async def _public_watermarks() -> dict[str, int]:
    """public 侧克隆清单各表的水位（max id）：隔离审计的前后对照。"""
    async with AsyncSessionLocal() as s:
        marks: dict[str, int] = {}
        for t in AUDIT_TABLES:
            v = (await s.execute(text(f"SELECT coalesce(max(id), 0) FROM public.{t}"))).scalar()
            marks[t] = int(v or 0)
        return marks


async def _audit_isolation(before: dict[str, int]) -> dict:
    """核对 public 水位未动 + schema 内确有写入；异常即 contaminated。

    search_path 静默回落是本方案的结构性风险（克隆清单漏表/绕过注入的
    写入会无声落进 public），水位断言把「相信设计」变成「每次实验实测」。
    """
    after = await _public_watermarks()
    leaked = {t: (before[t], after[t]) for t in before if after[t] > before[t]}
    return {"ok": not leaked, "before": before, "after": after, "leaked": leaked}


ORPHAN_RUNNING_TIMEOUT_HOURS = 6  # 任务时限 4h + 余量；超时 running 视为进程死亡


async def cleanup_orphan_schemas(exclude_experiment_ids: set[int]) -> list[str]:
    """清理孤儿 schema：不存在对应实验，或实验已终态，或 running 超时。

    强杀进程（kill -9 类非异常路径）不会走 drop_schema，此巡检兜底；
    每次新实验启动前自动执行。
    """
    async with AsyncSessionLocal() as s:
        rows = (
            await s.execute(
                text("SELECT nspname FROM pg_namespace WHERE nspname LIKE 'backtest\\_exp\\_%'")
            )
        ).scalars()
        dropped: list[str] = []
        for ns in rows:
            try:
                exp_id = int(ns.rsplit("_", 1)[-1])
            except ValueError:
                continue
            if exp_id in exclude_experiment_ids:
                continue
            exp = await s.get(BacktestExperiment, exp_id)
            expired = (
                exp is None
                or exp.status in ("done", "failed", "cancelled")
                or (
                    exp.status == "running"
                    and exp.started_at is not None
                    and (utc_now() - exp.started_at).total_seconds()
                    > ORPHAN_RUNNING_TIMEOUT_HOURS * 3600
                )
            )
            if expired:
                await s.execute(text(f"DROP SCHEMA IF EXISTS {ns} CASCADE"))
                dropped.append(ns)
        if dropped:
            await s.commit()
            logger.warning("backtest_orphan_schemas_dropped schemas=%s", dropped)
        return dropped


async def run_experiment(experiment_id: int) -> dict:
    """执行实验：schema 准备 → 逐日回放 → 评分 → 隔离审计 → 弃 schema。"""
    from app.services.backtest.scoring import score_schema

    async with AsyncSessionLocal() as s:
        exp = await s.get(BacktestExperiment, experiment_id)
        if exp is None:
            raise ValueError(f"experiment {experiment_id} not found")
        exp.status = "running"
        exp.started_at = utc_now()
        exp.error_msg = None  # 重派时清掉上次失败残留，避免与本次状态矛盾
        window = (exp.window_start, exp.window_end)
        benchmark = None
        if exp.benchmark_id is not None:
            benchmark = await s.get(BacktestBenchmark, exp.benchmark_id)
        await s.commit()

    await cleanup_orphan_schemas(exclude_experiment_ids={experiment_id})
    watermarks_before = await _public_watermarks()
    schema = schema_name(experiment_id)
    factory = backtest_session_factory(schema)
    try:
        await prepare_schema(schema)
        days = await _trading_days(*window)
        if not days:
            raise ValueError(f"窗口 {window} 无交易日")
        with session_factory_override(factory), lock_namespace(schema):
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
        audit = await _audit_isolation(watermarks_before)
        summary["isolation_audit"] = audit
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
        exp.status = "done" if audit["ok"] else "contaminated"
        exp.score_summary = summary
        exp.finished_at = utc_now()
        await s.commit()
    await drop_schema(schema)
    return summary


def dump_summary(summary: dict) -> str:
    return json.dumps(summary, ensure_ascii=False, default=str, indent=2)
