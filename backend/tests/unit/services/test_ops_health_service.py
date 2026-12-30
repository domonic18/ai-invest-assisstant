"""运营健康快照服务单元测试（市场时段 + 纯判定函数 + 连败任务跳过原因取数）。"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services.admin.ops_health_service import (
    OpsHealthSnapshotService,
    judge_db,
    judge_freshness_lag,
    judge_queue,
    judge_source_failures,
    market_session,
)

pytestmark = pytest.mark.unit


class _FakeDt:
    """market_session 只看 hour/minute，用 SimpleNamespace 级替身即可。"""

    def __init__(self, hm: int) -> None:
        self.hour, self.minute = divmod(hm, 100)


class TestMarketSession:
    def test_non_trade_day_always_closed(self) -> None:
        assert market_session(_FakeDt(1000), is_trade_day=False) == "closed"

    def test_pre_open_break_closed(self) -> None:
        assert market_session(_FakeDt(920), True) == "pre"
        assert market_session(_FakeDt(930), True) == "open"
        assert market_session(_FakeDt(1129), True) == "open"
        assert market_session(_FakeDt(1200), True) == "break"
        assert market_session(_FakeDt(1305), True) == "open"
        assert market_session(_FakeDt(1500), True) == "closed"
        assert market_session(_FakeDt(800), True) == "closed"


class TestJudgeFreshnessLag:
    def test_within_threshold_no_problem(self) -> None:
        items = [{"target": "stock_minute", "lag_seconds": 120}]
        assert judge_freshness_lag(items, "open") == []

    def test_lag_warning_and_critical(self) -> None:
        items = [
            {"target": "stock_minute", "lag_seconds": 100},
            {"target": "index_minute", "lag_seconds": 300},
            {"target": "index_spot", "lag_seconds": 700},
        ]
        problems = judge_freshness_lag(items, "open")
        by_target = {p.target: p for p in problems}
        # 100s < 3min 不报；300s≥3min 报 warning；700s≥10min 报 critical
        assert set(by_target) == {"index_minute", "index_spot"}
        assert by_target["index_minute"].severity == "warning"
        assert by_target["index_spot"].severity == "critical"
        assert all(p.kind == "source_stale" for p in problems)

    def test_missing_data_is_warning(self) -> None:
        items = [{"target": "index_spot", "lag_seconds": None, "error": "无缓存数据"}]
        problems = judge_freshness_lag(items, "open")
        assert len(problems) == 1
        assert problems[0].severity == "warning"
        assert "无缓存数据" in (problems[0].evidence or "")

    def test_closed_session_exempt(self) -> None:
        items = [{"target": "stock_minute", "lag_seconds": 10_000}]
        assert judge_freshness_lag(items, "closed") == []
        assert judge_freshness_lag(items, "break") == []

    def test_auction_only_in_pre(self) -> None:
        empty = [{"target": "auction_index", "lag_seconds": None, "error": "今日无竞价数据"}]
        assert judge_freshness_lag(empty, "open") == []
        problems = judge_freshness_lag(empty, "pre")
        assert len(problems) == 1
        assert problems[0].target == "auction_index"


class TestJudgeSourceFailures:
    @staticmethod
    def _task(failures: int, *, last_status: str = "failed", **extra: str) -> dict:
        return {
            "task_name": "index-minute",
            "source": "sina",
            "consecutive_failures": failures,
            "last_status": last_status,
            "last_error": "connection reset",
            **extra,
        }

    def test_below_threshold_no_problem(self) -> None:
        assert judge_source_failures([self._task(1)]) == []

    def test_warning_at_two_critical_at_three(self) -> None:
        warning = judge_source_failures([self._task(2)])
        critical = judge_source_failures([self._task(3)])
        assert warning[0].severity == "warning"
        assert critical[0].severity == "critical"
        assert warning[0].domain == "freshness"
        assert warning[0].kind == "source_consecutive_failures"
        assert "index-minute(sina)" == warning[0].target
        assert "connection reset" == warning[0].evidence

    def test_skipped_streak_is_warning_with_reason(self) -> None:
        """连败残留 + 最近一次跳过：不判 critical，跳过原因随 evidence 带出。"""
        task = self._task(
            2243, last_status="skipped", skip_reason="没有待物化变更（三类脏行均为空）"
        )

        problems = judge_source_failures([task])

        assert len(problems) == 1
        assert problems[0].severity == "warning"
        assert problems[0].kind == "source_skipped_after_failures"
        assert problems[0].domain == "freshness"
        assert "2243" in problems[0].summary
        assert "没有待物化变更（三类脏行均为空）" in (problems[0].evidence or "")

    def test_skipped_streak_without_reason_is_warning(self) -> None:
        problems = judge_source_failures([self._task(3, last_status="skipped")])

        assert problems[0].severity == "warning"
        assert "未知" in (problems[0].evidence or "")

    def test_skipped_streak_below_threshold_no_problem(self) -> None:
        assert judge_source_failures([self._task(1, last_status="skipped")]) == []

    def test_failed_task_stays_critical(self) -> None:
        problems = judge_source_failures([self._task(3, last_status="failed")])

        assert problems[0].severity == "critical"
        assert problems[0].kind == "source_consecutive_failures"


class TestGatherCollectorTasksSkipReason:
    """取数阶段：跳过原因只挂到最近一次为 skipped 的连败任务上，按任务类型查日志。"""

    @staticmethod
    def _task_row(name: str, task_type: str, *, failures: int, last_status: str) -> SimpleNamespace:
        return SimpleNamespace(
            task_name=name,
            task_type=task_type,
            source="internal",
            consecutive_failures=failures,
            last_status=last_status,
            last_run_at=None,
            last_success_at=None,
            last_error=None,
        )

    @staticmethod
    def _tasks_result(rows: list[SimpleNamespace]) -> MagicMock:
        result = MagicMock()
        result.scalars.return_value.all.return_value = rows
        return result

    @staticmethod
    def _session(*results: Any) -> MagicMock:
        session = MagicMock()
        session.execute = AsyncMock(side_effect=list(results))
        session.rollback = AsyncMock()
        return session

    @staticmethod
    def _gather(session: MagicMock) -> list[dict[str, Any]]:
        gathered = asyncio.run(OpsHealthSnapshotService(session)._gather_collector_tasks())
        return gathered["offenders"]

    def test_skip_reason_attached_only_to_skipped_offenders(self) -> None:
        session = self._session(
            self._tasks_result(
                [
                    self._task_row(
                        "kb_index_scan", "kb-index", failures=2243, last_status="skipped"
                    ),
                    self._task_row(
                        "eastmoney_hk_stock_list",
                        "hk-stock-list",
                        failures=30,
                        last_status="failed",
                    ),
                    self._task_row("sina_quote", "quote", failures=0, last_status="skipped"),
                ]
            ),
            MagicMock(
                all=MagicMock(return_value=[("kb-index", "没有待物化变更（三类脏行均为空）")])
            ),
        )

        by_name = {task["task_name"]: task for task in self._gather(session)}

        assert list(by_name) == ["kb_index_scan", "eastmoney_hk_stock_list"]
        assert by_name["kb_index_scan"]["skip_reason"] == "没有待物化变更（三类脏行均为空）"
        assert "skip_reason" not in by_name["eastmoney_hk_stock_list"]

    def test_skip_reason_query_targets_skipped_logs_of_skipped_types(self) -> None:
        session = self._session(
            self._tasks_result(
                [
                    self._task_row(
                        "kb_index_scan", "kb-index", failures=2243, last_status="skipped"
                    ),
                    self._task_row("news_topic", "news-topic", failures=2, last_status="skipped"),
                    self._task_row(
                        "eastmoney_hk_stock_list",
                        "hk-stock-list",
                        failures=30,
                        last_status="failed",
                    ),
                ]
            ),
            MagicMock(all=MagicMock(return_value=[])),
        )

        self._gather(session)

        stmt = session.execute.await_args_list[1].args[0]
        sql = " ".join(
            str(
                stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
            ).split()
        )
        assert "SELECT DISTINCT ON (collector_log.task_name)" in sql
        assert "WHERE collector_log.task_name IN ('kb-index', 'news-topic')" in sql
        assert "collector_log.status = 'skipped'" in sql
        assert "ORDER BY collector_log.task_name, collector_log.started_at DESC" in sql

    def test_no_skip_reason_query_without_skipped_offenders(self) -> None:
        session = self._session(
            self._tasks_result(
                [
                    self._task_row(
                        "eastmoney_hk_stock_list",
                        "hk-stock-list",
                        failures=30,
                        last_status="failed",
                    )
                ]
            )
        )

        offenders = self._gather(session)

        assert [task["task_name"] for task in offenders] == ["eastmoney_hk_stock_list"]
        session.execute.assert_awaited_once()

    def test_skip_reason_lookup_failure_only_drops_reason(self) -> None:
        """原因取数失败：连败清单照常返回，并回滚会话让后续取数能继续。"""
        session = self._session(
            self._tasks_result(
                [self._task_row("kb_index_scan", "kb-index", failures=2243, last_status="skipped")]
            ),
            RuntimeError("boom"),
        )

        offenders = self._gather(session)

        assert [task["task_name"] for task in offenders] == ["kb_index_scan"]
        assert "skip_reason" not in offenders[0]
        session.rollback.assert_awaited_once()


class TestJudgeDb:
    def test_utilization_thresholds(self) -> None:
        assert judge_db(0.5, False) == []
        assert judge_db(0.85, False)[0].severity == "warning"
        assert judge_db(0.96, False)[0].severity == "critical"
        assert judge_db(0.96, False)[0].kind == "connection_saturation"

    def test_none_utilization_skipped(self) -> None:
        assert judge_db(None, False) == []

    def test_pool_overflow_warns(self) -> None:
        problems = judge_db(None, True)
        assert len(problems) == 1
        assert problems[0].kind == "pool_overflow_in_use"
        assert problems[0].severity == "warning"


class TestJudgeQueue:
    def test_broker_down_critical(self) -> None:
        # 服务层在 broker 挂时把 missing 清空（探测被跳过），judge 只看入参
        problems = judge_queue(False, [], 0)
        assert len(problems) == 1
        assert problems[0].kind == "broker_unreachable"
        assert problems[0].severity == "critical"

    def test_missing_workers_critical(self) -> None:
        problems = judge_queue(True, ["heavy"], 0)
        assert len(problems) == 1
        assert problems[0].kind == "worker_offline"
        assert problems[0].severity == "critical"
        assert problems[0].target == "heavy"

    def test_failed_24h_thresholds(self) -> None:
        assert judge_queue(True, [], 5) == []
        assert judge_queue(True, [], 12)[0].severity == "warning"
        assert judge_queue(True, [], 60)[0].severity == "critical"
        assert judge_queue(True, [], 12)[0].kind == "failed_tasks_24h"

    def test_none_failed_skipped(self) -> None:
        assert judge_queue(True, [], None) == []
