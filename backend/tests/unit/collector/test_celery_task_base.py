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

    def test_loop_shared_across_task_classes(self) -> None:
        """进程内所有任务类共享同一事件循环：全局引擎连接池跨任务复用，
        各持一循环会让后跑任务检出别的循环的连接（different loop 崩溃）。"""
        from collector.celery_app import app

        heavy = app.tasks["collector.celery_tasks.run_backtest_experiment"]
        analyze = app.tasks["collector.celery_tasks.analyze_backtest_experiment"]
        loop_a = heavy._ensure_loop()
        loop_b = analyze._ensure_loop()
        try:
            assert loop_a is loop_b
        finally:
            loop_a.close()

    def test_prepare_schema_seed_insert_idempotent(self) -> None:
        """纪律卡预填带 ON CONFLICT：残留 schema 直接重派不再撞主键。"""
        import inspect

        from app.services.backtest import runner

        src = inspect.getsource(runner.prepare_schema)
        assert "ON CONFLICT (id) DO NOTHING" in src
