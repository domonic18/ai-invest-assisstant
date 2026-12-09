"""运营健康快照服务单元测试（市场时段 + 纯判定函数）。"""

import pytest

from app.services.admin.ops_health_service import (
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
    def _task(failures: int) -> dict:
        return {
            "task_name": "index-minute",
            "source": "sina",
            "consecutive_failures": failures,
            "last_error": "connection reset",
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
