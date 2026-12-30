"""运营健康快照服务（MCP ``get_health_snapshot`` 数据源）。

面向 ops 助手巡检与按需排障：一次调用取齐 freshness / db / queue 三域
事实并产出 ``problems[]``，阈值口径与 ops-assistant ``thresholds.md`` 对齐：

- freshness：盘中数据滞后 ≥3min🟡 / ≥10min🔴；采集源连败 ≥2🟡 / ≥3🔴
  （连败计数由 collector 连败跟踪维护，与是否盘中无关；含自动重试，一轮
  调度失败记 3~4 次）；最近一次调度为 skipped 的连败残留一律🟡 并带出
  跳过原因（计数在跳过时保持原值）
- db：PG 连接占用 >80%🟡 / >95%🔴；应用连接池溢出使用🟡
- queue：broker 不可达🔴、期望 worker 掉线🔴、24h 失败任务 ≥10🟡 / ≥50🔴

判定全部为纯函数（阈值常量集中在本模块，可单测），IO 只在
:class:`OpsHealthSnapshotService` 取数阶段；任何单域探测失败只降级该域
（error 标注），观测接口不允许因基础设施故障打挂。非交易时段盘中新鲜度
阈值自动豁免（``market_session`` 消费方可据此复判）。
"""

import asyncio
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import redis.asyncio as aioredis
import sqlalchemy as sa
import structlog
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import QueuePool

from app.core.cache import get_redis
from app.core.clock import now_cn, utc_now
from app.core.config import get_settings
from app.core.constants import INDEX_CODES
from app.core.database import engine
from app.models.collector_log import CollectorLog
from app.models.collector_task import CollectorTask
from app.models.kline import KlineMinute
from app.models.quote_auction_index import IndexAuction
from app.services.admin.system_status_service import (
    BROKER_SOCKET_TIMEOUT,
    EXPECTED_WORKER_PREFIXES,
    INSPECT_PING_TIMEOUT,
)
from app.services.market.trade_calendar_service import is_trading_day

logger = structlog.get_logger(__name__)

# 阈值口径：与 ops-assistant thresholds.md 对齐（巡检 09:07/20:37 消费）
FRESHNESS_LAG_WARNING_S = 3 * 60
FRESHNESS_LAG_CRITICAL_S = 10 * 60
SOURCE_FAIL_WARNING = 2
SOURCE_FAIL_CRITICAL = 3
DB_UTIL_WARNING = 0.80
DB_UTIL_CRITICAL = 0.95
FAILED_24H_WARNING = 10
FAILED_24H_CRITICAL = 50

QUEUE_NAMES = ("collector.realtime", "collector.batch", "collector.heavy")
INDEX_SPOT_KEY = "market:index_spot"
ERROR_TEXT_MAX = 200
TASK_STATUS_SKIPPED = "skipped"

# 各市场时段做新鲜度判定的目标子集：break 分时暂停正常，closed 一律豁免
_SESSION_FRESHNESS_TARGETS: dict[str, tuple[str, ...]] = {
    "pre": ("auction_index",),
    "open": ("stock_minute", "index_minute", "index_spot"),
}


@dataclass(frozen=True)
class HealthProblem:
    """单条健康问题（与 aitech-hub get_health_snapshot 的 problem 结构对齐）。"""

    domain: str
    kind: str
    severity: str
    target: str
    summary: str
    evidence: str | None = None
    suggest: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "domain": self.domain,
            "kind": self.kind,
            "severity": self.severity,
            "target": self.target,
            "summary": self.summary,
        }
        if self.evidence is not None:
            payload["evidence"] = self.evidence
        if self.suggest is not None:
            payload["suggest"] = self.suggest
        return payload


def market_session(now: datetime, is_trade_day: bool) -> str:
    """A 股市场时段：pre(09:15-09:30) / open / break(11:30-13:00) / closed。"""
    if not is_trade_day:
        return "closed"
    hm = now.hour * 100 + now.minute
    if 915 <= hm < 930:
        return "pre"
    if 930 <= hm < 1130 or 1300 <= hm < 1500:
        return "open"
    if 1130 <= hm < 1300:
        return "break"
    return "closed"


def _seconds_since(latest: datetime, now: datetime) -> int:
    if latest.tzinfo is None:
        latest = latest.replace(tzinfo=timezone.utc)
    return max(0, int((now - latest).total_seconds()))


def _lag_item(target: str, latest: datetime | None, now: datetime) -> dict[str, Any]:
    item: dict[str, Any] = {"target": target}
    if latest is None:
        item["lag_seconds"] = None
        item["error"] = "表内无数据"
    else:
        item["lag_seconds"] = _seconds_since(latest, now)
        item["latest"] = latest.isoformat()
    return item


def judge_freshness_lag(
    items: list[dict[str, Any]], session: str
) -> list[HealthProblem]:
    """盘中数据滞后判定（break/closed 豁免；无数据视同滞后到顶）。"""
    active = _SESSION_FRESHNESS_TARGETS.get(session, ())
    problems: list[HealthProblem] = []
    for item in items:
        target = item["target"]
        if target not in active:
            continue
        lag = item.get("lag_seconds")
        if lag is None:
            problems.append(
                HealthProblem(
                    domain="freshness",
                    kind="source_stale",
                    severity="warning",
                    target=target,
                    summary=f"盘中 {target} 无可用数据",
                    evidence=str(item.get("error") or "未取到数据"),
                    suggest="检查对应采集任务（collector_task.last_error / 死信队列）",
                )
            )
            continue
        if lag >= FRESHNESS_LAG_CRITICAL_S:
            severity, label = "critical", "严重滞后"
        elif lag >= FRESHNESS_LAG_WARNING_S:
            severity, label = "warning", "滞后"
        else:
            continue
        problems.append(
            HealthProblem(
                domain="freshness",
                kind="source_stale",
                severity=severity,
                target=target,
                summary=f"盘中 {target} 数据{label} {lag // 60} 分钟",
                evidence=(
                    f"最新数据距当前 {lag}s"
                    f"（阈值 warning≥{FRESHNESS_LAG_WARNING_S}s / critical≥{FRESHNESS_LAG_CRITICAL_S}s）"
                ),
                suggest="确认采集任务是否卡住或数据源被封禁，必要时人工补跑",
            )
        )
    return problems


def judge_source_failures(tasks: list[dict[str, Any]]) -> list[HealthProblem]:
    """采集源连败判定（≥2🟡 / ≥3🔴，与市场时段无关）。

    最近一次调度为 skipped 时一律🟡：连败计数在跳过时保持原值，按🔴上报会让
    故障早已停止复现的任务永久挂顶。跳过原因随 evidence 带出，调用方据此区分
    良性跳过（非交易日/无待处理数据）与配置类跳过（模型未配置/无可用渠道）。
    """
    problems: list[HealthProblem] = []
    for task in tasks:
        failures = task["consecutive_failures"]
        if failures >= SOURCE_FAIL_CRITICAL:
            severity = "critical"
        elif failures >= SOURCE_FAIL_WARNING:
            severity = "warning"
        else:
            continue
        target = f"{task['task_name']}({task['source']})"
        if task.get("last_status") == TASK_STATUS_SKIPPED:
            problems.append(
                HealthProblem(
                    domain="freshness",
                    kind="source_skipped_after_failures",
                    severity="warning",
                    target=target,
                    summary=f"此前连续失败 {failures} 次，最近一次调度已跳过",
                    evidence=(
                        f"跳过原因：{task.get('skip_reason') or '未知（未取到最近一条跳过日志）'}"
                    ),
                    suggest=(
                        "非交易日/无待处理数据等良性跳过可忽略，下一轮真实运行后计数自然更新；"
                        "模型未配置/无可用渠道等配置类跳过需处理"
                    ),
                )
            )
            continue
        problems.append(
            HealthProblem(
                domain="freshness",
                kind="source_consecutive_failures",
                severity=severity,
                target=target,
                summary=f"采集源连续失败 {failures} 次",
                evidence=task.get("last_error"),
                suggest="确认备用渠道是否自动接管（collector_channel_data_type 优先级），必要时人工补跑",
            )
        )
    return problems


def judge_db(
    pg_utilization: float | None, pool_overflow_in_use: bool
) -> list[HealthProblem]:
    """数据库连接占用判定（>80%🟡 / >95%🔴；池溢出使用🟡）。"""
    problems: list[HealthProblem] = []
    if pg_utilization is not None:
        if pg_utilization >= DB_UTIL_CRITICAL:
            severity = "critical"
        elif pg_utilization >= DB_UTIL_WARNING:
            severity = "warning"
        else:
            severity = None
        if severity:
            problems.append(
                HealthProblem(
                    domain="db",
                    kind="connection_saturation",
                    severity=severity,
                    target="postgres",
                    summary=f"PG 连接占用 {pg_utilization:.0%}",
                    suggest="排查连接泄漏或调大 max_connections",
                )
            )
    if pool_overflow_in_use:
        problems.append(
            HealthProblem(
                domain="db",
                kind="pool_overflow_in_use",
                severity="warning",
                target="sqlalchemy-pool",
                summary="应用连接池已溢出（checkedout 超过 pool_size）",
                suggest="检查慢查询/长事务占用，或调大 engine pool_size",
            )
        )
    return problems


def judge_queue(
    broker_ok: bool,
    missing_workers: list[str],
    failed_24h: int | None,
) -> list[HealthProblem]:
    """队列域判定：broker 可达、worker 在线、24h 失败量。"""
    problems: list[HealthProblem] = []
    if not broker_ok:
        problems.append(
            HealthProblem(
                domain="queue",
                kind="broker_unreachable",
                severity="critical",
                target="celery-broker",
                summary="Celery broker 不可达",
                suggest="检查 broker Redis 服务与连接配置",
            )
        )
    if missing_workers:
        problems.append(
            HealthProblem(
                domain="queue",
                kind="worker_offline",
                severity="critical",
                target="、".join(missing_workers),
                summary="期望 worker 节点离线",
                evidence=f"应答节点缺少前缀：{'、'.join(missing_workers)}",
                suggest="检查 worker 容器是否存活、是否假活（不消费也不应答）",
            )
        )
    if failed_24h is not None:
        if failed_24h >= FAILED_24H_CRITICAL:
            severity = "critical"
        elif failed_24h >= FAILED_24H_WARNING:
            severity = "warning"
        else:
            severity = None
        if severity:
            problems.append(
                HealthProblem(
                    domain="queue",
                    kind="failed_tasks_24h",
                    severity=severity,
                    target="collector_log",
                    summary=f"近 24h 失败任务 {failed_24h} 次",
                    suggest="查看采集死信与 collector_log failed 明细，确认是否单源故障扩散",
                )
            )
    return problems


class OpsHealthSnapshotService:
    """组装三域事实并判定 problems[]；单域探测失败只降级不打挂。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_snapshot(self) -> dict[str, Any]:
        now = utc_now()
        now_cn_dt = now_cn()
        today = now_cn_dt.date()
        is_trade_day = False
        try:
            # 交易日历行权威（种子覆盖全年）；不能用 sh000001 当日日 K 判定——
            # 日 K 盘后才落库，交易时段内会误判非交易日、豁免掉盘中新鲜度告警
            is_trade_day = await is_trading_day(self._session, today)
        except Exception as exc:  # noqa: BLE001 - 交易日历失败降级为 closed
            logger.warning("health_snapshot_calendar_failed", error=str(exc))
        session_str = market_session(now_cn_dt, is_trade_day)

        problems: list[HealthProblem] = []

        freshness = await self._gather_freshness()
        problems.extend(judge_freshness_lag(freshness["items"], session_str))

        sources = await self._gather_collector_tasks()
        freshness["source_failures"] = sources["offenders"]
        problems.extend(judge_source_failures(sources["offenders"]))

        db_info = await self._gather_db()
        problems.extend(
            judge_db(db_info["pg_utilization"], db_info["pool_overflow_in_use"])
        )

        queue_info = await self._gather_queue()
        problems.extend(
            judge_queue(
                queue_info["broker_ok"],
                queue_info["workers_missing"],
                queue_info["failed_24h"],
            )
        )

        problems.sort(key=lambda p: p.severity != "critical")
        return {
            "generated_at": now.isoformat(),
            "market_session": session_str,
            "is_trade_day": is_trade_day,
            "domains": {
                "freshness": freshness,
                "db": db_info,
                "queue": queue_info,
            },
            "problems": [p.to_payload() for p in problems],
            "problem_counts": {
                "critical": sum(1 for p in problems if p.severity == "critical"),
                "warning": sum(1 for p in problems if p.severity == "warning"),
            },
        }

    async def _gather_freshness(self) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        now = utc_now()
        try:
            overall = (
                await self._session.execute(select(func.max(KlineMinute.trade_time)))
            ).scalar()
            items.append(_lag_item("stock_minute", overall, now))
            index_max = (
                await self._session.execute(
                    select(func.max(KlineMinute.trade_time)).where(
                        KlineMinute.stock_code.in_(list(INDEX_CODES))
                    )
                )
            ).scalar()
            items.append(_lag_item("index_minute", index_max, now))
        except Exception as exc:  # noqa: BLE001 - 单域失败降级
            logger.warning("health_snapshot_freshness_db_failed", error=str(exc))
            for target in ("stock_minute", "index_minute"):
                items.append({"target": target, "lag_seconds": None, "error": str(exc)})

        spot_lag, spot_error = await self._index_spot_lag()
        spot_item: dict[str, Any] = {"target": "index_spot", "lag_seconds": spot_lag}
        if spot_error:
            spot_item["error"] = spot_error
        items.append(spot_item)

        try:
            today = now_cn().date()
            row = (
                await self._session.execute(
                    select(func.count(), func.max(IndexAuction.created_at)).where(
                        IndexAuction.trade_date == today
                    )
                )
            ).one()
            count, latest = int(row[0]), row[1]
            item: dict[str, Any] = {"target": "auction_index", "count_today": count}
            if count == 0:
                item["lag_seconds"] = None
                item["error"] = "今日无竞价数据"
            else:
                item["lag_seconds"] = _seconds_since(latest, now)
            items.append(item)
        except Exception as exc:  # noqa: BLE001
            logger.warning("health_snapshot_auction_failed", error=str(exc))
            items.append({"target": "auction_index", "lag_seconds": None, "error": str(exc)})

        return {"items": items}

    async def _index_spot_lag(self) -> tuple[int | None, str | None]:
        try:
            raw = await get_redis().get(INDEX_SPOT_KEY)
        except RedisError as exc:
            return None, f"redis 不可达: {exc}"
        if not raw:
            return None, "无缓存数据"
        try:
            entries = json.loads(raw)
            latest = max(
                (
                    datetime.fromisoformat(entry["updated_at"])
                    for entry in entries
                    if entry.get("updated_at")
                ),
                default=None,
            )
        except (ValueError, TypeError, KeyError) as exc:
            return None, f"载荷解析失败: {exc}"
        if latest is None:
            return None, "载荷无 updated_at"
        return _seconds_since(latest, utc_now()), None

    async def _gather_collector_tasks(self) -> dict[str, Any]:
        try:
            rows = (
                await self._session.execute(
                    select(CollectorTask).where(CollectorTask.is_active.is_(True))
                )
            ).scalars().all()
        except Exception as exc:  # noqa: BLE001
            logger.warning("health_snapshot_tasks_failed", error=str(exc))
            return {"offenders": [], "error": str(exc)}
        offenders: list[dict[str, Any]] = []
        # 实例名 → 任务类型：跳过原因按任务类型查 collector_log
        skipped_types: dict[str, str] = {}
        for row in rows:
            if row.consecutive_failures < SOURCE_FAIL_WARNING:
                continue
            offenders.append(
                {
                    "task_name": row.task_name,
                    "source": row.source,
                    "consecutive_failures": row.consecutive_failures,
                    "last_status": row.last_status,
                    "last_run_at": (
                        row.last_run_at.isoformat() if row.last_run_at else None
                    ),
                    "last_success_at": (
                        row.last_success_at.isoformat()
                        if row.last_success_at
                        else None
                    ),
                    "last_error": (row.last_error or "")[:ERROR_TEXT_MAX] or None,
                }
            )
            if row.last_status == TASK_STATUS_SKIPPED:
                skipped_types[row.task_name] = row.task_type
        offenders.sort(key=lambda t: -t["consecutive_failures"])
        if skipped_types:
            reasons = await self._latest_skip_reasons(
                sorted(set(skipped_types.values()))
            )
            for task in offenders:
                reason = reasons.get(skipped_types.get(task["task_name"], ""))
                if reason:
                    task["skip_reason"] = reason
        return {"offenders": offenders}

    async def _latest_skip_reasons(self, task_types: Iterable[str]) -> dict[str, str]:
        """按任务类型取最近一条 skipped 日志的 message（即跳过原因）。

        ``collector_log.task_name`` 存的是任务类型键，同类型多实例时取到的是该类型
        最近一次跳过的原因。取数失败只丢原因，不影响连败判定。
        """
        try:
            rows = (
                await self._session.execute(
                    select(CollectorLog.task_name, CollectorLog.message)
                    .where(
                        CollectorLog.task_name.in_(task_types),
                        CollectorLog.status == TASK_STATUS_SKIPPED,
                    )
                    .distinct(CollectorLog.task_name)
                    .order_by(CollectorLog.task_name, CollectorLog.started_at.desc())
                )
            ).all()
        except Exception as exc:  # noqa: BLE001
            logger.warning("health_snapshot_skip_reasons_failed", error=str(exc))
            # 出错语句会让 PG 事务进入 aborted 态，回滚后同一会话的后续取数才能继续
            await self._session.rollback()
            return {}
        return {
            task_type: message[:ERROR_TEXT_MAX]
            for task_type, message in rows
            if message
        }

    async def _gather_db(self) -> dict[str, Any]:
        pool = cast(QueuePool, engine.pool)
        pool_info = {
            "size": pool.size(),
            "checked_out": pool.checkedout(),
            "checked_in": pool.checkedin(),
            "overflow": pool.overflow(),
        }
        pg: dict[str, Any] = {}
        try:
            row = (
                await self._session.execute(
                    sa.text(
                        "SELECT (SELECT count(*) FROM pg_stat_activity),"
                        " (SELECT setting::int FROM pg_settings"
                        "   WHERE name = 'max_connections')"
                    )
                )
            ).one()
            total, max_conn = int(row[0]), int(row[1])
            utilization = total / max_conn if max_conn else None
            pg = {
                "connections": total,
                "max_connections": max_conn,
                "utilization": round(utilization, 4) if utilization is not None else None,
            }
            pg["database_size"] = (
                await self._session.execute(
                    sa.text("SELECT pg_size_pretty(pg_database_size(current_database()))")
                )
            ).scalar_one()
        except Exception as exc:  # noqa: BLE001
            logger.warning("health_snapshot_db_failed", error=str(exc))
            pg = {"error": str(exc), "utilization": None}
        return {
            "pool": pool_info,
            "pool_overflow_in_use": pool_info["checked_out"] > pool_info["size"],
            "pg": pg,
            "pg_utilization": pg.get("utilization"),
        }

    async def _gather_queue(self) -> dict[str, Any]:
        settings = get_settings()
        broker_ok = True
        depths: dict[str, int] = {}
        try:
            client = aioredis.from_url(
                str(settings.celery_broker_url),
                socket_connect_timeout=BROKER_SOCKET_TIMEOUT,
                socket_timeout=BROKER_SOCKET_TIMEOUT,
            )
            try:
                for name in QUEUE_NAMES:
                    depths[name] = int(await client.llen(name) or 0)
            finally:
                await client.aclose()
        except RedisError as exc:
            broker_ok = False
            logger.warning("health_snapshot_broker_unreachable", error=str(exc))

        online: list[str] = []
        worker_error: str | None = None
        if broker_ok:
            try:
                online = await self._ping_workers()
            except Exception as exc:  # noqa: BLE001 - inspect 失败按全掉线降级
                worker_error = str(exc)

        missing: list[str] = []
        if broker_ok:
            if online:
                missing = [
                    prefix
                    for prefix in EXPECTED_WORKER_PREFIXES
                    if not any(
                        node.split("@", 1)[0] == prefix for node in online
                    )
                ]
            else:
                missing = list(EXPECTED_WORKER_PREFIXES)

        failed_24h: int | None = None
        try:
            since = utc_now() - timedelta(hours=24)
            failed_24h = int(
                (
                    await self._session.execute(
                        select(func.count())
                        .select_from(CollectorLog)
                        .where(
                            CollectorLog.status == "failed",
                            CollectorLog.finished_at >= since,
                        )
                    )
                ).scalar_one()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("health_snapshot_failed_24h_error", error=str(exc))

        info: dict[str, Any] = {
            "broker_ok": broker_ok,
            "queue_depths": depths,
            "workers_online": online,
            "workers_missing": missing,
            "failed_24h": failed_24h,
        }
        if worker_error:
            info["worker_probe_error"] = worker_error
        return info

    @staticmethod
    async def _ping_workers() -> list[str]:
        from collector.celery_app import (
            app as celery_app,  # 函数内延迟导入（services↔collector 解环同规）
        )

        def _ping() -> dict[str, object]:
            return dict(
                celery_app.control.inspect(timeout=INSPECT_PING_TIMEOUT).ping() or {}
            )

        replies = await asyncio.to_thread(_ping)
        return sorted(replies.keys())
