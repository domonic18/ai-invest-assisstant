"""回测 celery 任务基类契约：_ensure_loop 来自 LogAwareTask，漏 base 即 received 即崩。"""

import pytest


@pytest.mark.unit
class TestBacktestTaskBase:
    def test_backtest_tasks_use_log_aware_base(self) -> None:
        from collector.celery_app import app
        from collector.celery_tasks import LogAwareTask

        for name in (
            "collector.celery_tasks.run_backtest_experiment",
            "collector.celery_tasks.analyze_backtest_experiment",
        ):
            task = app.tasks[name]
            assert isinstance(task, LogAwareTask), f"{name} 缺 base=LogAwareTask"
            assert hasattr(task, "_ensure_loop")
