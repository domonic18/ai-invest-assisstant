"""周度行情复盘生成器单测：transfer 证伪校验、周历窗口、门控与缓存/落库编排。"""

from contextlib import ExitStack, asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from app.services.review import market_weekly_review_generator as weekly_gen
from app.services.review.market_review_generator import ReviewInputDataNotReadyError
from app.services.review.market_weekly_review_generator import (
    MarketWeeklyReviewContent,
    WeeklyRegimeDecision,
    resolve_week_window,
)
from app.services.trading import market_regime

pytestmark = pytest.mark.unit

_TRADE_DATE = date(2026, 12, 4)  # 周五
_WINDOW = [date(2026, 11, 30) + timedelta(days=i) for i in range(5)]


def _decision(**overrides: object) -> WeeklyRegimeDecision:
    payload: dict[str, object] = {
        "action": "maintain",
        "phase": "bull_trend",
        "phase_label": "趋势上行",
        "confidence": 0.7,
        "evidence": ["12-01 放量突破 60 日线"],
        "falsify_evidence": None,
        "transfer_conditions": [],
    }
    payload.update(overrides)
    return WeeklyRegimeDecision(**payload)  # type: ignore[arg-type]


def _content() -> MarketWeeklyReviewContent:
    return MarketWeeklyReviewContent(
        trade_date=_TRADE_DATE.isoformat(),
        regime_decision=_decision(
            action="transfer",
            phase="range_bottom",
            phase_label="底部区间震荡",
            falsify_evidence="11-28 跌破 60 日线（收盘 3120 < 3155）",
            transfer_conditions=["放量跌破区间下沿"],
        ),
        narrative="本周先抑后扬……",
    )


# ---------- 契约：transfer 必须附证伪证据 ----------


class TestWeeklyRegimeDecisionContract:
    def test_transfer_requires_falsify_evidence(self) -> None:
        with pytest.raises(ValidationError, match="falsify_evidence"):
            _decision(action="transfer", phase="range_bottom", phase_label="底部震荡")

    def test_transfer_with_falsify_evidence_valid(self) -> None:
        d = _decision(
            action="transfer",
            phase="range_bottom",
            phase_label="底部震荡",
            falsify_evidence="11-28 跌破 60 日线",
        )
        assert d.action == "transfer"

    def test_maintain_without_falsify_valid(self) -> None:
        assert _decision().falsify_evidence is None

    def test_blank_falsify_evidence_rejected_for_transfer(self) -> None:
        with pytest.raises(ValidationError):
            _decision(action="transfer", phase="x", phase_label="x", falsify_evidence="  ")


# ---------- 窗口解析与周度统计 ----------


class TestResolveWeekWindow:
    @pytest.mark.asyncio
    async def test_filters_to_iso_week(self) -> None:
        rows = [
            SimpleNamespace(calendar_date=date(2026, 11, 27), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 11, 30), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 12, 1), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 12, 2), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 12, 3), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 12, 4), is_trading=True),
        ]
        with patch(
            "app.repositories.market.trade_calendar_repository.get_range",
            AsyncMock(return_value=rows),
        ):
            window = await resolve_week_window(AsyncMock(), _TRADE_DATE)
        assert window == [date(2026, 11, 30) + timedelta(days=i) for i in range(5)]

    @pytest.mark.asyncio
    async def test_calendar_gap_falls_back_to_trade_date(self) -> None:
        with patch(
            "app.repositories.market.trade_calendar_repository.get_range",
            AsyncMock(return_value=[]),
        ):
            window = await resolve_week_window(AsyncMock(), _TRADE_DATE)
        assert window == [_TRADE_DATE]


class TestIndexWeekStats:
    def test_computes_week_stats(self) -> None:
        bars = [
            SimpleNamespace(
                trade_date=d,
                open=10.0 + i,
                close=10.5 + i,
                high=11.0 + i,
                low=9.8 + i,
                volume=100 + i,
            )
            for i, d in enumerate(_WINDOW)
        ]
        stats = weekly_gen._index_week_stats(bars, _WINDOW)
        assert stats is not None
        assert stats["days"] == 5
        assert stats["close"] == 14.5
        assert stats["week_change_pct"] == pytest.approx(45.0)
        assert stats["week_high"] == 15.0
        assert stats["week_low"] == 9.8

    def test_empty_bars_returns_none(self) -> None:
        assert weekly_gen._index_week_stats([], _WINDOW) is None


# ---------- generate_weekly_review：门控与编排 ----------


def _patch_gates(trading: bool = True, period_end: bool = True) -> tuple[patch, patch]:
    return (
        patch(
            "app.services.market.trade_calendar_service.is_trading_day",
            AsyncMock(return_value=trading),
        ),
        patch(
            "app.services.trading.agent_review_periods.is_period_end",
            AsyncMock(return_value=period_end),
        ),
    )


def _payload() -> dict:
    return {
        "window": [d.isoformat() for d in _WINDOW],
        "daily_reviews": [{"trade_date": "2026-12-04", "sections": {"overall": "缩量整理"}}],
        "regime_checks": [],
        "index_week": {"week_change_pct": 1.2},
        "sector_rotation": [],
        "auction_trend": {"dates": [], "series": []},
        "current_regime": {"phase": "bull_trend", "phase_label": "趋势上行"},
    }


def _fake_lock() -> patch:
    @asynccontextmanager
    async def _lock(*args: object, **kwargs: object):
        yield True

    return patch.object(weekly_gen, "redis_lock", _lock)


class TestGenerateWeeklyReviewGates:
    @pytest.mark.asyncio
    async def test_non_trading_day_rejected(self) -> None:
        trading, _ = _patch_gates(trading=False)
        with trading, _:
            with pytest.raises(ReviewInputDataNotReadyError, match="不是交易日"):
                await weekly_gen.generate_weekly_review(AsyncMock(), trade_date=_TRADE_DATE)

    @pytest.mark.asyncio
    async def test_non_period_end_rejected(self) -> None:
        trading, period_end = _patch_gates(period_end=False)
        with trading, period_end:
            with pytest.raises(ReviewInputDataNotReadyError, match="不是本周最后一个交易日"):
                await weekly_gen.generate_weekly_review(AsyncMock(), trade_date=_TRADE_DATE)


class TestResolveForcedWindow:
    @pytest.mark.asyncio
    async def test_takes_last_five_trading_days(self) -> None:
        rows = [
            SimpleNamespace(calendar_date=date(2026, 11, 24), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 11, 25), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 11, 26), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 11, 27), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 11, 30), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 12, 1), is_trading=True),
            SimpleNamespace(calendar_date=date(2026, 12, 2), is_trading=True),
        ]
        with patch(
            "app.repositories.market.trade_calendar_repository.get_range",
            AsyncMock(return_value=rows),
        ):
            window = await weekly_gen.resolve_forced_window(AsyncMock(), date(2026, 12, 2))
        assert window == [
            date(2026, 11, 26),
            date(2026, 11, 27),
            date(2026, 11, 30),
            date(2026, 12, 1),
            date(2026, 12, 2),
        ]

    @pytest.mark.asyncio
    async def test_empty_calendar_falls_back_to_trade_date(self) -> None:
        with patch(
            "app.repositories.market.trade_calendar_repository.get_range",
            AsyncMock(return_value=[]),
        ):
            window = await weekly_gen.resolve_forced_window(AsyncMock(), _TRADE_DATE)
        assert window == [_TRADE_DATE]


def _flow_mocks(run_structured: AsyncMock | None = None) -> tuple:
    """force 路径共用编排 mocks：绕过门控后直达 LLM→落库→regime。"""
    return (
        patch(
            "app.repositories.review.ai_analysis_repository.load_latest_success",
            AsyncMock(return_value=None),
        ),
        _fake_lock(),
        patch(
            "app.agent.runtime.structured.run_structured",
            run_structured or AsyncMock(return_value=_content()),
        ),
        patch(
            "app.repositories.review.ai_analysis_repository.insert_result",
            AsyncMock(return_value=42),
        ),
        patch.object(
            market_regime, "apply_weekly_decision", AsyncMock(return_value=SimpleNamespace(id=9))
        ),
        patch(
            "app.services.trading.agent_llm_snapshot.record_snapshot",
            AsyncMock(),
        ),
    )


class TestGenerateWeeklyReviewForce:
    @pytest.mark.asyncio
    async def test_force_bypasses_period_end_gate(self) -> None:
        trading, period_end = _patch_gates(period_end=False)
        with ExitStack() as stack:
            for cm in (
                trading,
                period_end,
                patch.object(weekly_gen, "resolve_forced_window", AsyncMock(return_value=_WINDOW)),
                patch.object(
                    weekly_gen,
                    "collect_weekly_input",
                    AsyncMock(return_value=(_payload(), _WINDOW)),
                ),
                *_flow_mocks(AsyncMock()),
            ):
                stack.enter_context(cm)
            result = await weekly_gen.generate_weekly_review(
                AsyncMock(), trade_date=_TRADE_DATE, force=True
            )
        assert result["forced"] is True
        assert result["cached"] is False
        assert result["regime_id"] == 9

    @pytest.mark.asyncio
    async def test_force_uses_rolling_window_override(self) -> None:
        forced_days = [date(2026, 12, 2) - timedelta(days=i) for i in range(4, -1, -1)]
        trading, period_end = _patch_gates(period_end=False)
        collect = AsyncMock(return_value=(_payload(), forced_days))
        with ExitStack() as stack:
            for cm in (
                trading,
                period_end,
                patch.object(
                    weekly_gen, "resolve_forced_window", AsyncMock(return_value=forced_days)
                ),
                patch.object(weekly_gen, "collect_weekly_input", collect),
                *_flow_mocks(AsyncMock()),
            ):
                stack.enter_context(cm)
            await weekly_gen.generate_weekly_review(AsyncMock(), trade_date=_TRADE_DATE, force=True)
        assert collect.await_args.kwargs["window_override"] == forced_days

    @pytest.mark.asyncio
    async def test_force_ignores_cache_and_regenerates(self) -> None:
        cached_row = SimpleNamespace(
            structured_output={
                "trade_date": _TRADE_DATE.isoformat(),
                "regime_decision": {"action": "maintain", "phase": "bull_trend"},
            }
        )
        trading, period_end = _patch_gates()
        run_structured = AsyncMock(return_value=_content())
        load_latest = AsyncMock(return_value=cached_row)
        with ExitStack() as stack:
            for cm in (
                trading,
                period_end,
                patch.object(weekly_gen, "resolve_forced_window", AsyncMock(return_value=_WINDOW)),
                patch.object(
                    weekly_gen,
                    "collect_weekly_input",
                    AsyncMock(return_value=(_payload(), _WINDOW)),
                ),
                *_flow_mocks(run_structured),
                # load_latest 置于 _flow_mocks 之后（内层生效）：force 路径应完全绕开缓存读取
                patch(
                    "app.repositories.review.ai_analysis_repository.load_latest_success",
                    load_latest,
                ),
            ):
                stack.enter_context(cm)
            result = await weekly_gen.generate_weekly_review(
                AsyncMock(), trade_date=_TRADE_DATE, force=True
            )
        assert result["cached"] is False
        run_structured.assert_awaited_once()
        load_latest.assert_not_awaited()


class TestGenerateWeeklyReviewFlow:
    @pytest.mark.asyncio
    async def test_window_without_daily_reviews_not_ready(self) -> None:
        trading, period_end = _patch_gates()
        with (
            trading,
            period_end,
            patch.object(
                weekly_gen,
                "collect_weekly_input",
                AsyncMock(side_effect=ReviewInputDataNotReadyError("窗口内无复盘")),
            ),
        ):
            with pytest.raises(ReviewInputDataNotReadyError):
                await weekly_gen.generate_weekly_review(AsyncMock(), trade_date=_TRADE_DATE)

    @pytest.mark.asyncio
    async def test_cache_hit_skips_llm_and_regime_write(self) -> None:
        cached_row = SimpleNamespace(
            structured_output={
                "trade_date": _TRADE_DATE.isoformat(),
                "regime_decision": {"action": "maintain", "phase": "bull_trend"},
            }
        )
        trading, period_end = _patch_gates()
        run_structured = AsyncMock()
        with (
            trading,
            period_end,
            patch.object(
                weekly_gen, "collect_weekly_input", AsyncMock(return_value=(_payload(), _WINDOW))
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=cached_row),
            ),
            patch("app.agent.runtime.structured.run_structured", run_structured),
            patch.object(market_regime, "apply_weekly_decision", AsyncMock()),
        ):
            result = await weekly_gen.generate_weekly_review(AsyncMock(), trade_date=_TRADE_DATE)

        assert result == {
            "trade_date": _TRADE_DATE.isoformat(),
            "cached": True,
            "forced": False,
            "regime_action": "maintain",
            "phase": "bull_trend",
            "regime_id": None,
        }
        run_structured.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fresh_generate_persists_and_applies_decision(self) -> None:
        decision_row = SimpleNamespace(id=7)
        trading, period_end = _patch_gates()
        with (
            trading,
            period_end,
            patch.object(
                weekly_gen, "collect_weekly_input", AsyncMock(return_value=(_payload(), _WINDOW))
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            _fake_lock(),
            patch(
                "app.agent.runtime.structured.run_structured",
                AsyncMock(return_value=_content()),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                AsyncMock(return_value=42),
            ) as insert_mock,
            patch.object(
                market_regime, "apply_weekly_decision", AsyncMock(return_value=decision_row)
            ) as apply_mock,
            patch(
                "app.services.trading.agent_llm_snapshot.record_snapshot",
                AsyncMock(),
            ),
        ):
            result = await weekly_gen.generate_weekly_review(AsyncMock(), trade_date=_TRADE_DATE)

        assert result == {
            "trade_date": _TRADE_DATE.isoformat(),
            "cached": False,
            "forced": False,
            "regime_action": "transfer",
            "phase": "range_bottom",
            "regime_id": 7,
        }
        assert insert_mock.await_args.kwargs["skill_id"] == "market-weekly-review"
        apply_kwargs = apply_mock.await_args.kwargs
        assert apply_kwargs["action"] == "transfer"
        assert apply_kwargs["decided_at"] == _TRADE_DATE
        assert apply_kwargs["evidence"]["falsify_evidence"].startswith("11-28")
        assert apply_kwargs["transfer_conditions"] == {"conditions": ["放量跌破区间下沿"]}
        assert apply_kwargs["source_review_id"] == 42
