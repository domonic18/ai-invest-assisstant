"""周度行情复盘采集器契约测试（交易日/周期末门控、force 强制通道、缓存映射、未就绪重试）。"""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.review.market_review_generator import ReviewInputDataNotReadyError
from collector.core.base import CollectStatus
from collector.spiders.market_weekly_review import MarketWeeklyReviewCollector

_TRADE_DATE = date(2026, 12, 4)

_GENERATED = {
    "trade_date": _TRADE_DATE.isoformat(),
    "cached": False,
    "regime_action": "transfer",
    "phase": "range_bottom",
    "regime_id": 7,
}


def _collector() -> MarketWeeklyReviewCollector:
    return MarketWeeklyReviewCollector({"source": "internal", "data_type": "market-weekly-review"})


def _patches(generate: AsyncMock, period_end: bool = True):
    return (
        patch(
            "collector.spiders.market_weekly_review.is_trading_day",
            return_value=True,
        ),
        patch(
            "collector.spiders.market_weekly_review.latest_trading_day",
            return_value=_TRADE_DATE,
        ),
        patch(
            "collector.spiders.market_weekly_review.AsyncSessionLocal",
            MagicMock(return_value=AsyncMock()),
        ),
        patch(
            "collector.spiders.market_weekly_review.is_period_end",
            AsyncMock(return_value=period_end),
        ),
        patch(
            "collector.spiders.market_weekly_review.generate_weekly_review",
            generate,
        ),
    )


@pytest.mark.unit
class TestMarketWeeklyReviewCollector:
    @pytest.mark.asyncio
    async def test_skips_non_trading_day(self) -> None:
        with patch(
            "collector.spiders.market_weekly_review.is_trading_day",
            return_value=False,
        ):
            result = await _collector().run()
        assert result.status == CollectStatus.SKIPPED
        assert "不是交易日" in (result.message or "")

    @pytest.mark.asyncio
    async def test_skips_non_period_end(self) -> None:
        generate = AsyncMock()
        trading, latest, db, period_end, _ = _patches(generate, period_end=False)
        with trading, latest, db, period_end:
            result = await _collector().run()
        assert result.status == CollectStatus.SKIPPED
        assert "不是本周最后一个交易日" in (result.message or "")
        generate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_force_bypasses_period_end(self) -> None:
        generate = AsyncMock(return_value=dict(_GENERATED))
        trading, latest, db, period_end, generate_patch = _patches(generate, period_end=False)
        with trading, latest, db, period_end, generate_patch:
            result = await _collector().run(force=True)
        assert result.status == CollectStatus.SUCCESS
        period_end.new.assert_not_awaited()
        assert result.metadata["forced"] is True
        assert generate.await_args.kwargs["force"] is True
        assert generate.await_args.kwargs["regenerate"] is True

    @pytest.mark.asyncio
    async def test_force_does_not_bypass_trading_day_gate(self) -> None:
        generate = AsyncMock()
        with patch(
            "collector.spiders.market_weekly_review.is_trading_day",
            return_value=False,
        ):
            result = await _collector().run(force=True)
        assert result.status == CollectStatus.SKIPPED
        assert "不是交易日" in (result.message or "")
        generate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success_maps_regime_metadata(self) -> None:
        generate = AsyncMock(return_value=dict(_GENERATED))
        trading, latest, db, period_end, generate_patch = _patches(generate)
        with trading, latest, db, period_end, generate_patch:
            result = await _collector().run()
        assert result.status == CollectStatus.SUCCESS
        assert result.items_stored == 1
        assert result.metadata["trade_date"] == _TRADE_DATE.isoformat()
        assert result.metadata["regime_action"] == "transfer"
        assert result.metadata["regime_id"] == 7

    @pytest.mark.asyncio
    async def test_cached_maps_to_skipped(self) -> None:
        cached = dict(_GENERATED, cached=True, regime_id=None)
        generate = AsyncMock(return_value=cached)
        trading, latest, db, period_end, generate_patch = _patches(generate)
        with trading, latest, db, period_end, generate_patch:
            result = await _collector().run()
        assert result.status == CollectStatus.SKIPPED
        assert "缓存命中" in (result.message or "")

    @pytest.mark.asyncio
    async def test_not_ready_reraises_for_celery_backoff(self) -> None:
        generate = AsyncMock(side_effect=ReviewInputDataNotReadyError("窗口内无复盘"))
        trading, latest, db, period_end, generate_patch = _patches(generate)
        with trading, latest, db, period_end, generate_patch:
            with pytest.raises(ReviewInputDataNotReadyError):
                await _collector().run()

    @pytest.mark.asyncio
    async def test_error_maps_to_failed(self) -> None:
        generate = AsyncMock(side_effect=RuntimeError("llm 出口不可用"))
        trading, latest, db, period_end, generate_patch = _patches(generate)
        with trading, latest, db, period_end, generate_patch:
            result = await _collector().run()
        assert result.status == CollectStatus.FAILED
        assert "llm 出口不可用" in result.errors[0]
