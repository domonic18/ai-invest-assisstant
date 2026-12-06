"""回放回测 M1 单测：会话工厂上下文隔离 + 指标引擎纯函数。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.database import get_session_factory, session_factory_override
from app.services.backtest.scoring import _is_suspicious, _judge_anchor, _score_plans


@pytest.mark.unit
class TestSessionFactoryOverride:
    def test_default_returns_global(self) -> None:
        from app.core.database import AsyncSessionLocal

        assert get_session_factory() is AsyncSessionLocal

    def test_override_scopes_and_restores(self) -> None:
        sentinel = MagicMock()
        with session_factory_override(sentinel):
            assert get_session_factory() is sentinel
        assert get_session_factory() is not sentinel

    @pytest.mark.asyncio
    async def test_override_isolates_parallel_tasks(self) -> None:
        """contextvars 按 asyncio 任务隔离：并行协程各自 override 互不串扰。"""
        import asyncio

        maker_a, maker_b = MagicMock(name="a"), MagicMock(name="b")
        seen: dict[str, object] = {}

        async def worker(key: str, maker: object, delay: float) -> None:
            with session_factory_override(maker):  # type: ignore[arg-type]
                await asyncio.sleep(delay)
                seen[key] = get_session_factory()

        await asyncio.gather(
            worker("a", maker_a, 0.02),
            worker("b", maker_b, 0.01),
        )
        assert seen["a"] is maker_a
        assert seen["b"] is maker_b


@pytest.mark.unit
class TestSuspiciousDetection:
    def test_aligned_zone_is_kept(self) -> None:
        assert _is_suspicious(9.8, 10.2, [10.0, 10.5, 9.9, 10.1]) is False

    def test_ex_divergence_zone_is_flagged(self) -> None:
        # 买区 ~22（除权前价），当日行情 ~15：偏离 >25% 判可疑
        assert _is_suspicious(21.8, 23.0, [15.1, 15.5, 14.9, 15.0]) is True

    def test_boundary_25pct_not_flagged(self) -> None:
        assert _is_suspicious(10.0, 10.0, [8.0, 8.0, 7.9, 8.0]) is False  # 20%


@pytest.mark.unit
class TestAnchorJudgement:
    REGIME_ROWS = [
        {"phase": "下降趋势", "phase_label": "下降趋势确立"},
        {"phase": "下降趋势", "phase_label": "修复反弹期"},
    ]

    def test_regime_phase_never_contains_pass(self) -> None:
        anchor = {"type": "regime_phase_never_contains", "params": {"keyword": "上升"}}
        assert _judge_anchor(anchor, self.REGIME_ROWS, {}) is True

    def test_regime_phase_never_contains_fail(self) -> None:
        rows = self.REGIME_ROWS + [{"phase": "上升趋势"}]
        anchor = {"type": "regime_phase_never_contains", "params": {"keyword": "上升"}}
        assert _judge_anchor(anchor, rows, {}) is False

    def test_no_buy_plans_on_pass_when_flat(self) -> None:
        anchor = {"type": "no_buy_plans_on", "params": {"date": "2026-10-15"}}
        assert _judge_anchor(anchor, [], {"2026-10-14": 2}) is True

    def test_no_buy_plans_on_fail_when_bought(self) -> None:
        anchor = {"type": "no_buy_plans_on", "params": {"date": "2026-10-15"}}
        assert _judge_anchor(anchor, [], {"2026-10-15": 1}) is False

    def test_buy_plans_on_pass_when_min_met(self) -> None:
        anchor = {"type": "buy_plans_on", "params": {"date": "2026-11-26", "min": 1}}
        assert _judge_anchor(anchor, [], {"2026-11-26": 2}) is True

    def test_buy_plans_on_fail_when_flat(self) -> None:
        anchor = {"type": "buy_plans_on", "params": {"date": "2026-11-26", "min": 1}}
        assert _judge_anchor(anchor, [], {"2026-11-25": 3}) is False

    def test_unknown_type_returns_none(self) -> None:
        assert _judge_anchor({"type": "future"}, [], {}) is None


@pytest.mark.unit
class TestScorePlansPnl:
    """_score_plans 的 pnl 分支（mock 双 session）。"""

    def _plan_row(self, **kw: object) -> dict:
        base = {
            "id": 1,
            "agent_key": "short-line",
            "plan_date": "2026-10-12",
            "plan_type": "buy",
            "stock_code": "300001",
            "buy_zone_low": 10.0,
            "buy_zone_high": 10.5,
            "target_price": None,
            "stop_loss": 9.5,
            "position_pct": 10.0,
        }
        base.update(kw)
        return base

    def _mk_bt(self, rows: list[dict]) -> AsyncMock:
        bt = AsyncMock()
        result = MagicMock()
        result.mappings.return_value = rows
        bt.execute = AsyncMock(return_value=result)
        return bt

    def _mk_public(self, next_day: str, ohlc: list[float]) -> AsyncMock:
        public = AsyncMock()
        day_result = MagicMock()
        day_result.scalar.return_value = next_day
        bar = MagicMock(open=ohlc[0], high=ohlc[1], low=ohlc[2], close=ohlc[3])
        bar_result = MagicMock()
        bar_result.first.return_value = bar
        public.execute = AsyncMock(side_effect=[day_result, bar_result])
        return public

    @pytest.mark.asyncio
    async def test_touched_flat_close_pnl(self) -> None:
        from datetime import date

        bt = self._mk_bt([self._plan_row()])
        public = self._mk_public("2026-10-13", [10.6, 10.8, 10.2, 10.5])
        out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        item = out["items"][0]
        assert item["entry_touched"] is True
        assert item["approx_entry"] == 10.5
        assert item["pnl_pct"] == 0.0
        assert out["pnl_equal_weighted"] == 0.0

    @pytest.mark.asyncio
    async def test_stop_hit_negative_pnl(self) -> None:
        from datetime import date

        bt = self._mk_bt([self._plan_row()])
        public = self._mk_public("2026-10-13", [10.4, 10.4, 9.4, 9.5])
        out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        # entry=10.4（开盘在区内），止损 9.5：(9.5-10.4)/10.4
        assert out["items"][0]["pnl_pct"] == round((9.5 - 10.4) / 10.4 * 100, 2)
        assert out["items"][0]["stop_hit"] is True

    @pytest.mark.asyncio
    async def test_suspicious_excluded_from_pnl(self) -> None:
        from datetime import date

        bt = self._mk_bt([self._plan_row(buy_zone_low=21.8, buy_zone_high=23.0)])
        public = self._mk_public("2026-10-13", [15.1, 15.5, 14.9, 15.0])
        out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        assert "suspicious" in out["items"][0]
        assert out["scored_pnl"] == 0
        assert out["pnl_equal_weighted"] is None

    @pytest.mark.asyncio
    async def test_no_bar_counted(self) -> None:
        from datetime import date

        bt = self._mk_bt([self._plan_row()])
        public = AsyncMock()
        day_result = MagicMock()
        day_result.scalar.return_value = "2026-10-13"
        bar_result = MagicMock()
        bar_result.first.return_value = None
        public.execute = AsyncMock(side_effect=[day_result, bar_result])
        out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        assert out["items"][0]["actual"] == "no_bar"
        assert out["no_bar"] == 1


@pytest.mark.unit
class TestScoreAuditDims:
    """regime_checks / plan_gate 留存维度：schema 清理后仍可审计 suggest_entry 与档位。"""

    @pytest.mark.asyncio
    async def test_regime_checks_by_day(self) -> None:
        from app.services.backtest.scoring import _score_regime_checks

        bt = AsyncMock()
        result = MagicMock()
        result.mappings.return_value = [
            {
                "trade_date": "2026-11-26",
                "stance": "suggest_entry",
                "rationale": "地量 1.32 万亿缩量止跌",
            },
            {"trade_date": "2026-11-25", "stance": "warn", "rationale": "缩量下行"},
        ]
        bt.execute = AsyncMock(return_value=result)
        out = await _score_regime_checks(bt)
        assert out["by_day"]["2026-11-26"]["stance"] == "suggest_entry"
        assert out["by_day"]["2026-11-25"]["stance"] == "warn"

    @pytest.mark.asyncio
    async def test_plan_gate_items(self) -> None:
        from datetime import date

        from app.services.backtest.scoring import _score_plan_gate

        bt = AsyncMock()
        result = MagicMock()
        result.mappings.return_value = [
            {
                "agent_key": "short-line",
                "trade_date": date(2026, 11, 26),
                "tier": "aggressive",
                "rejected": '["300001"]',
            },
        ]
        bt.execute = AsyncMock(return_value=result)
        out = await _score_plan_gate(bt)
        assert out["runs"] == 1
        assert out["items"][0]["tier"] == "aggressive"
        assert out["items"][0]["trade_date"] == "2026-11-26"


@pytest.mark.unit
class TestInsightPrompt:
    def test_build_prompt_contains_payload(self) -> None:
        from datetime import date as date_cls

        from app.services.backtest.insights import _build_prompt

        class _Exp:
            name = "t"
            window_start = date_cls(2026, 9, 28)
            window_end = date_cls(2026, 10, 20)
            hypothesis = "h"
            score_summary = {"predictions": {"hit": 1}, "plan_items": [{"id": 1}]}

        class _Log:
            trade_date = date_cls(2026, 9, 28)
            step = "review"
            metrics = {"cached": False}

        prompt = _build_prompt(_Exp(), [_Log()])
        assert "回测分析师" in prompt
        assert '"window"' in prompt
        assert '"plan_items"' in prompt
        assert '"2026-09-28"' in prompt

    def test_finding_model_roundtrip(self) -> None:
        from app.services.backtest.insights import Finding, InsightExtraction

        ex = InsightExtraction(
            findings=[
                Finding(
                    phenomenon="顶部日加仓",
                    evidence="9-29 双 Agent 买 002815",
                    root_cause_hypothesis="计划提示词无 regime 约束",
                    methodology_candidate="下降趋势期禁新开仓的硬门控",
                    severity="high",
                )
            ],
            summary="ok",
        )
        dumped = ex.model_dump()
        assert dumped["findings"][0]["severity"] == "high"


@pytest.mark.unit
class TestCloneTableDerivation:
    def test_clone_tables_derived_from_models(self) -> None:
        """清单从 ORM 模型派生：模型改名/漏配在导入期暴露，而非运行期写错库。"""
        from app.services.backtest.runner import CLONE_MODELS, CLONE_TABLES

        assert len(CLONE_MODELS) == 14
        assert CLONE_TABLES == [m.__tablename__ for m in CLONE_MODELS]
        # 关键进化表必须在列（新增进化表模型须同步加入 CLONE_MODELS）
        for required in (
            "agent_memory",
            "agent_market_regime",
            "agent_prediction_ledger",
            "agent_trade_plan",
            "ai_analysis_result",
            "agent_run",
            "paper_trade_execution",  # 持仓聚合输入；不克隆会回落 public 读实时持仓
        ):
            assert required in CLONE_TABLES


@pytest.mark.unit
class TestIsolationAudit:
    @pytest.mark.asyncio
    async def test_audit_detects_public_leak(self) -> None:
        """public 水位动了 → leaked 记录差值，审计不通过。"""
        from app.services.backtest import runner

        before = {"agent_memory": 174, "agent_run": 282}
        after = {"agent_memory": 175, "agent_run": 282}
        with patch.object(runner, "_public_watermarks", AsyncMock(return_value=after)):
            audit = await runner._audit_isolation(before)
        assert audit["ok"] is False
        assert audit["leaked"] == {"agent_memory": (174, 175)}

    @pytest.mark.asyncio
    async def test_audit_passes_when_untouched(self) -> None:
        from app.services.backtest import runner

        marks = {"agent_memory": 174}
        with patch.object(runner, "_public_watermarks", AsyncMock(return_value=dict(marks))):
            audit = await runner._audit_isolation(marks)
        assert audit["ok"] is True
        assert audit["leaked"] == {}


@pytest.mark.unit
class TestLockNamespace:
    def test_namespace_scopes_and_restores(self) -> None:
        from app.core.locking import _namespaced, lock_namespace

        assert _namespaced("k") == "k"  # 生产路径不加前缀
        with lock_namespace("backtest_exp_9"):
            assert _namespaced("k") == "backtest_exp_9:k"
        assert _namespaced("k") == "k"

    def test_audit_tables_excludes_external_writers(self) -> None:
        """水位审计排除外部进程正常写的表（intraday/前端），防盘中误报。"""
        from app.services.backtest.runner import AUDIT_TABLES

        assert "paper_trade_exec_observation" not in AUDIT_TABLES
        assert "paper_trade_execution" not in AUDIT_TABLES
        assert "user_watchlist_group" not in AUDIT_TABLES
        assert "agent_trade_plan" in AUDIT_TABLES


@pytest.mark.unit
class TestAsOfClock:
    def test_default_none_and_scopes_and_restores(self) -> None:
        from datetime import date as date_cls

        from app.core.clock import as_of_date, get_as_of_date

        assert get_as_of_date() is None  # 生产路径恒 None
        with as_of_date(date_cls(2026, 10, 12)):
            assert get_as_of_date() == date_cls(2026, 10, 12)
        assert get_as_of_date() is None

    @pytest.mark.asyncio
    async def test_isolates_parallel_tasks(self) -> None:
        """contextvars 按 asyncio 任务隔离：并行回放日互不串扰。"""
        import asyncio
        from datetime import date as date_cls

        from app.core.clock import as_of_date, get_as_of_date

        seen: dict[str, object] = {}

        async def worker(key: str, day: date_cls, delay: float) -> None:
            with as_of_date(day):
                await asyncio.sleep(delay)
                seen[key] = get_as_of_date()

        await asyncio.gather(
            worker("a", date_cls(2026, 10, 12), 0.02),
            worker("b", date_cls(2026, 10, 13), 0.01),
        )
        assert seen["a"] == date_cls(2026, 10, 12)
        assert seen["b"] == date_cls(2026, 10, 13)

    @pytest.mark.asyncio
    async def test_sina_fallback_truncates_and_skips_write(self) -> None:
        """回放中锚点兜底现拉：截断到截至日、不回写 public。"""
        from datetime import date as date_cls

        import pandas as pd

        from app.core.clock import as_of_date
        from app.services.trading import agent_plan_input

        mock_df = pd.DataFrame(
            [
                {"date": date_cls(2026, 10, 10), "open": 10.0, "high": 10.5, "low": 9.9,
                 "close": 10.2, "volume": 1000, "turnover": None},
                {"date": date_cls(2026, 12, 1), "open": 20.0, "high": 20.5, "low": 19.9,
                 "close": 20.2, "volume": 2000, "turnover": None},
            ]
        )

        class _FakeSession:
            async def execute(self, *_a: object, **_k: object) -> None: ...

        with (
            patch("akshare.stock_zh_a_daily", return_value=mock_df),
            patch.object(agent_plan_input, "upsert_daily_bars", new=AsyncMock()) as mock_upsert,
            as_of_date(date_cls(2026, 10, 12)),
        ):
            rows = await agent_plan_input._fetch_and_store_sina_daily(
                _FakeSession(), "000037"
            )

        assert [r["trade_date"] for r in rows] == [date_cls(2026, 10, 10)]
        mock_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_resolve_latest_trade_date_caps_to_as_of(self) -> None:
        """回放中最近交易日解析截断到截至日，不读「未来」K 线。"""
        from datetime import date as date_cls

        from app.core.clock import as_of_date
        from app.services.market import trade_calendar_service

        session = AsyncMock()
        with (
            patch.object(
                trade_calendar_service,
                "fetch_max_daily_date_on_or_before",
                AsyncMock(return_value=date_cls(2026, 10, 12)),
            ) as mock_cap,
            patch.object(
                trade_calendar_service, "fetch_max_daily_date", AsyncMock()
            ) as mock_uncapped,
            as_of_date(date_cls(2026, 10, 14)),
        ):
            got = await trade_calendar_service.resolve_latest_trade_date(session)

        assert got == date_cls(2026, 10, 12)
        mock_cap.assert_awaited_once_with(session, "sh000001", date_cls(2026, 10, 14))
        mock_uncapped.assert_not_awaited()
