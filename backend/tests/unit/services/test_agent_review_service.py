"""模拟盘分层复盘服务契约测试（生成/缓存/预检/周期末判定）。"""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from app.services.market.trade_calendar_service import NonTradingDayError
from app.services.review.market_review_service import ReviewInputDataNotReadyError
from app.services.trading import (
    agent_review_cache,
    agent_review_inputs,
    agent_review_llm,
    agent_review_periods,
    agent_review_service,
)
from app.services.trading.agent_review_content import PaperTradeReviewContent
from app.services.trading.agent_review_periods import ReviewWindow
from app.services.trading.agent_review_service import PaperTradeReviewLockedError
from app.services.trading.agent_review_window import ReviewWindowRequest
from app.services.trading.errors import AgentAccountNotDesignatedError

_TRADE_DATE = date(2026, 7, 15)  # Wednesday


def _window(period: str = "day") -> ReviewWindow:
    """已对齐交易日的窗口替身（窗口解析本身由 agent_review_periods 单测覆盖）。"""
    return ReviewWindow(
        period=period,  # type: ignore[arg-type]
        requested_start=_TRADE_DATE,
        requested_end=_TRADE_DATE,
        start=_TRADE_DATE,
        end=_TRADE_DATE,
        trading_days=(_TRADE_DATE,),
    )


@pytest.fixture(autouse=True)
def _stub_window_services():
    """窗口解析与指标计算触库，服务层单测统一替身。"""
    metrics = MagicMock()
    metrics.to_dict.return_value = {"period": "day", "notes": []}
    with (
        patch(
            "app.services.market.trade_calendar_service.is_trading_day",
            AsyncMock(return_value=True),
        ),
        patch(
            "app.services.trading.agent_review_window.resolve_review_window",
            AsyncMock(side_effect=lambda _s, period, _d: _window(period)),
        ),
        patch(
            "app.services.trading.agent_review_generate.compute_window_metrics",
            AsyncMock(return_value=metrics),
        ),
        patch(
            "app.services.trading.agent_review_queries.compute_window_metrics",
            AsyncMock(return_value=metrics),
        ),
    ):
        yield


def _agent() -> SimpleNamespace:
    """注册行替身（generate_review 消费的字段）。"""
    return SimpleNamespace(
        agent_key="short-line", llm_config_id=None, methodology_source_id=None
    )


def _cached_row(structured: dict | None):
    """构造 ai_analysis_repository.load_latest_success 的返回值。"""
    if structured is None:
        return None
    row = MagicMock()
    row.structured_output = {"agent_key": "short-line", **structured}
    return row


_SECTIONS = {
    "day": [{"key": "execution_discipline", "title": "执行偏差", "body": "追高一次"}],
    "quarter": [
        {"key": "return_attribution", "title": "收益归因", "body": "选股贡献为主"},
        {"key": "system_review", "title": "体系评估", "body": "仓位管理偏弱"},
    ],
}


def _content_dict(period: str = "day") -> dict:
    return {
        "period": period,
        "trade_date": _TRADE_DATE.isoformat(),
        "sections": _SECTIONS[period],
        "overall": "整体执行纪律良好",
        "trades": [
            {
                "cl_ord_id": "A",
                "stock_code": "600000",
                "selection_verdict": "correct",
                "plan_verdict": "neutral",
                "execution_verdict": "wrong",
                "reason": "追高买入偏离计划买点",
            }
        ],
        "bias": "偏乐观",
        "suggestion": "严格执行买点纪律",
        "market_context": "主线板块发酵期，情绪偏进攻",
        "methodology_check": [
            {"title": "不追高", "verdict": "violated", "note": "A 笔偏离买点 3% 追高"}
        ],
        "experiences": [
            {"title": "禁止追高", "body": "偏离买点 3% 以上不追", "mem_type": "discipline"}
        ],
        "no_target_reason": None,
    }


def _content() -> PaperTradeReviewContent:
    return PaperTradeReviewContent.model_validate(_content_dict())


@pytest.mark.unit
class TestGetReview:
    @pytest.mark.asyncio
    async def test_returns_none_when_not_generated(self) -> None:
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
        ):
            assert (
                await agent_review_service.get_review(
                    AsyncMock(),
                    "short-line",
                    ReviewWindowRequest.from_values(
                        period="day", trade_date=_TRADE_DATE
                    ),
                )
                is None
            )

    @pytest.mark.asyncio
    async def test_reads_by_computed_input_hash(self) -> None:
        """同 trade_date 会并存 day/week/month 行：读取按 input_hash
        （agent_key+账户+周期+窗口确定性派生）定位，周期维度不得互串。"""
        mock_load = AsyncMock(return_value=_cached_row(_content_dict(period="day")))
        hashes: dict[str, str] = {}
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                mock_load,
            ),
        ):
            for period in ("day", "week"):
                await agent_review_service.get_review(
                    AsyncMock(),
                    "short-line",
                    ReviewWindowRequest.from_values(
                        period=period, trade_date=_TRADE_DATE
                    ),
                )
                hashes[period] = mock_load.await_args.kwargs["input_hash"]

        assert hashes["day"] != hashes["week"]
        assert mock_load.await_args.kwargs["trade_date"] == _TRADE_DATE

    @pytest.mark.asyncio
    async def test_returns_parsed_content(self) -> None:
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=_cached_row(_content_dict())),
            ),
        ):
            content = await agent_review_service.get_review(
                AsyncMock(),
                "short-line",
                ReviewWindowRequest.from_values(period="day", trade_date=_TRADE_DATE),
            )

        assert content is not None
        assert content.agent_key == "short-line"
        assert content.trades[0].cl_ord_id == "A"
        assert content.experiences[0].mem_type == "discipline"


def _window_over(period: str, start: date, end: date) -> ReviewWindow:
    """区间内按工作日构造交易日序列（单测替身，不触库）。"""
    day = start
    days: list[date] = []
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day = date.fromordinal(day.toordinal() + 1)
    return ReviewWindow(
        period=period,  # type: ignore[arg-type]
        requested_start=start,
        requested_end=end,
        start=days[0] if days else start,
        end=days[-1] if days else end,
        trading_days=tuple(days),
    )


@pytest.mark.unit
class TestResolveRequestedWindow:
    """三形态统一解析：显式区间（带/不带周期）、本期、上期。"""

    @pytest.mark.asyncio
    async def test_custom_range_maps_framework_by_span(self) -> None:
        window = _window_over("month", date(2026, 6, 1), date(2026, 7, 15))
        with patch(
            "app.services.trading.agent_review_window.resolve_custom_window",
            AsyncMock(return_value=window),
        ) as custom:
            resolved = await agent_review_service.resolve_requested_window(
                AsyncMock(),
                ReviewWindowRequest.from_values(
                    start_date=date(2026, 6, 1), end_date=date(2026, 7, 15)
                ),
            )

        assert resolved is window
        custom.assert_awaited_once()
        assert custom.await_args.args[1:] == (date(2026, 6, 1), date(2026, 7, 15))

    @pytest.mark.asyncio
    async def test_explicit_range_keeps_requested_period(self) -> None:
        window = _window_over("week", date(2026, 6, 1), date(2026, 7, 15))
        with patch(
            "app.services.trading.agent_review_window.resolve_explicit_window",
            AsyncMock(return_value=window),
        ) as explicit:
            resolved = await agent_review_service.resolve_requested_window(
                AsyncMock(),
                ReviewWindowRequest.from_values(
                    period="week",
                    start_date=date(2026, 6, 1),
                    end_date=date(2026, 7, 15),
                ),
            )

        assert resolved is window
        assert explicit.await_args.args[1] == "week"

    @pytest.mark.asyncio
    async def test_previous_scope_uses_previous_window(self) -> None:
        window = _window_over("week", date(2026, 7, 6), date(2026, 7, 10))
        with patch(
            "app.services.trading.agent_review_window.resolve_previous_window",
            AsyncMock(return_value=window),
        ) as previous:
            resolved = await agent_review_service.resolve_requested_window(
                AsyncMock(),
                ReviewWindowRequest.from_values(
                    period="week", trade_date=_TRADE_DATE, scope="previous"
                ),
            )

        assert resolved is window
        assert previous.await_args.args[1:] == ("week", _TRADE_DATE)

    @pytest.mark.asyncio
    async def test_current_scope_resolves_latest_trade_date(self) -> None:
        latest = AsyncMock(return_value=_TRADE_DATE)
        with patch(
            "app.services.market.trade_calendar_service.resolve_latest_trade_date",
            latest,
        ), patch(
            "app.services.trading.agent_review_window.resolve_review_window",
            AsyncMock(return_value=_window("day")),
        ) as current:
            await agent_review_service.resolve_requested_window(
                AsyncMock(), ReviewWindowRequest.from_values(period="day")
            )

        latest.assert_awaited_once()
        assert current.await_args.args[1:] == ("day", _TRADE_DATE)

    def test_rejects_unpaired_range(self) -> None:
        from app.core.exceptions import BadRequestError

        with pytest.raises(BadRequestError, match="须同时提供"):
            ReviewWindowRequest.from_values(period="day", start_date=date(2026, 6, 1))

    def test_rejects_reversed_range(self) -> None:
        from app.core.exceptions import BadRequestError

        with pytest.raises(BadRequestError, match="早于"):
            ReviewWindowRequest.from_values(
                start_date=date(2026, 7, 15),
                end_date=date(2026, 6, 1),
            )

    def test_requires_period_or_range(self) -> None:
        from app.core.exceptions import BadRequestError

        with pytest.raises(BadRequestError, match="缺少复盘周期"):
            ReviewWindowRequest.from_values()

    @pytest.mark.asyncio
    async def test_rejects_empty_explicit_range(self) -> None:
        from app.core.exceptions import BadRequestError

        empty = ReviewWindow(
            period="week",
            requested_start=date(2026, 10, 5),
            requested_end=date(2026, 10, 7),
            start=date(2026, 10, 5),
            end=date(2026, 10, 7),
            trading_days=(),
        )
        with patch(
            "app.services.trading.agent_review_window.resolve_custom_window",
            AsyncMock(return_value=empty),
        ), pytest.raises(BadRequestError, match="没有交易日"):
            await agent_review_service.resolve_requested_window(
                AsyncMock(),
                ReviewWindowRequest.from_values(
                    start_date=date(2026, 10, 5), end_date=date(2026, 10, 7)
                ),
            )


@pytest.mark.unit
class TestCompareReviews:
    """§4.5 跨窗口对比：等长交易日对齐 + 仅对比已生成窗口。"""

    @pytest.mark.asyncio
    async def test_truncates_to_shorter_window(self) -> None:
        window_a = _window_over("month", date(2026, 6, 1), date(2026, 7, 15))
        window_b = _window_over("week", date(2026, 7, 13), date(2026, 7, 15))
        metrics = [MagicMock(), MagicMock()]
        metrics[0].to_dict.return_value = {"period": "month", "trading_days": 1}
        metrics[1].to_dict.return_value = {"period": "week", "trading_days": 1}
        compute = AsyncMock(side_effect=metrics)

        with (
            patch(
                "app.services.trading.agent_review_queries.resolve_requested_window",
                AsyncMock(side_effect=[window_a, window_b]),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_queries.load_cached",
                AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "app.services.trading.agent_review_queries.compute_window_metrics",
                compute,
            ),
        ):
            result = await agent_review_service.compare_reviews(
                AsyncMock(),
                "short-line",
                window_a=agent_review_service.ReviewWindowRequest(period="month"),
                window_b=agent_review_service.ReviewWindowRequest(period="week"),
            )

        assert result.aligned_trading_days == 3  # 两窗口各 3 个工作日
        assert result.window_a == {"period": "month", "trading_days": 1}
        assert "3 个交易日" in result.note
        used = [c.kwargs["window"] for c in compute.await_args_list]
        assert all(w.trading_day_count == 3 for w in used)
        assert used[0].trading_days[-1] == window_a.trading_days[-1]

    @pytest.mark.asyncio
    async def test_aligns_on_smaller_window(self) -> None:
        window_a = _window_over("month", date(2026, 6, 1), date(2026, 7, 15))
        window_b = _window_over("day", date(2026, 7, 15), date(2026, 7, 15))
        metrics = [MagicMock(), MagicMock()]
        for m in metrics:
            m.to_dict.return_value = {"period": "day"}
        compute = AsyncMock(side_effect=metrics)

        with (
            patch(
                "app.services.trading.agent_review_queries.resolve_requested_window",
                AsyncMock(side_effect=[window_a, window_b]),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_queries.load_cached",
                AsyncMock(return_value=MagicMock()),
            ),
            patch(
                "app.services.trading.agent_review_queries.compute_window_metrics",
                compute,
            ),
        ):
            result = await agent_review_service.compare_reviews(
                AsyncMock(),
                "short-line",
                window_a=agent_review_service.ReviewWindowRequest(period="month"),
                window_b=agent_review_service.ReviewWindowRequest(period="day"),
            )

        assert result.aligned_trading_days == 1
        used = [c.kwargs["window"] for c in compute.await_args_list]
        assert [w.trading_days for w in used] == [
            (date(2026, 7, 15),),
            (date(2026, 7, 15),),
        ]

    @pytest.mark.asyncio
    async def test_requires_both_windows_generated(self) -> None:
        window = _window_over("day", date(2026, 7, 15), date(2026, 7, 15))
        with (
            patch(
                "app.services.trading.agent_review_queries.resolve_requested_window",
                AsyncMock(return_value=window),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_queries.load_cached",
                AsyncMock(return_value=None),
            ),
            pytest.raises(agent_review_service.TradingReviewNotFoundError),
        ):
            await agent_review_service.compare_reviews(
                AsyncMock(),
                "short-line",
                window_a=agent_review_service.ReviewWindowRequest(period="day"),
                window_b=agent_review_service.ReviewWindowRequest(period="week"),
            )

    @pytest.mark.asyncio
    async def test_rejects_empty_window(self) -> None:
        from app.core.exceptions import BadRequestError

        empty = ReviewWindow(
            period="week",
            requested_start=date(2026, 10, 5),
            requested_end=date(2026, 10, 7),
            start=date(2026, 10, 5),
            end=date(2026, 10, 7),
            trading_days=(),
        )
        with patch(
            "app.services.trading.agent_review_queries.resolve_requested_window",
            AsyncMock(return_value=empty),
        ), pytest.raises(BadRequestError, match="没有交易日"):
            await agent_review_service.compare_reviews(
                AsyncMock(),
                "short-line",
                window_a=agent_review_service.ReviewWindowRequest(period="week"),
                window_b=agent_review_service.ReviewWindowRequest(period="week"),
            )


@pytest.mark.unit
class TestTruncateWindow:
    def test_keeps_recent_days_and_warning(self) -> None:
        from app.services.trading.agent_review_queries import _truncate_window

        window = ReviewWindow(
            period="year",
            requested_start=date(2026, 1, 1),
            requested_end=date(2026, 7, 15),
            start=date(2026, 1, 2),
            end=date(2026, 7, 15),
            trading_days=(
                date(2026, 7, 13),
                date(2026, 7, 14),
                date(2026, 7, 15),
            ),
            warning="自定义区间跨度超过 12 个月，建议使用年档查看完整年度复盘",
        )

        truncated = _truncate_window(window, 2)

        assert truncated.trading_days == (date(2026, 7, 14), date(2026, 7, 15))
        assert truncated.start == date(2026, 7, 14)
        assert truncated.end == date(2026, 7, 15)
        assert truncated.period == "year"
        assert truncated.warning == window.warning


@pytest.mark.unit
class TestGenerateReview:
    @pytest.mark.asyncio
    async def test_rejects_non_trading_day(self) -> None:
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=False),
            ),
            pytest.raises(NonTradingDayError),
        ):
            await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
            )

    @pytest.mark.asyncio
    async def test_requires_agent_account(self) -> None:
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.market.trade_calendar_service.resolve_latest_trade_date",
                AsyncMock(return_value=_TRADE_DATE),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(side_effect=AgentAccountNotDesignatedError("未指定")),
            ),
            pytest.raises(AgentAccountNotDesignatedError),
        ):
            await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(period="day"),
            )

    @pytest.mark.asyncio
    async def test_returns_cached_before_readiness_check(self) -> None:
        """缓存命中直接返回，不再触发同步就绪/复盘对象预检。"""
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=_cached_row(_content_dict())),
            ),
        ):
            result = await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
            )

        assert result.cached is True

    @pytest.mark.asyncio
    async def test_raises_not_ready_before_sync_landed(self) -> None:
        """16:00 盘后同步未落库（当日资金快照缺失）→ 交由 Celery 退避重试。"""
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=False),
            ),
            pytest.raises(ReviewInputDataNotReadyError, match="尚未落库"),
        ):
            await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
            )

    @pytest.mark.asyncio
    async def test_manual_trigger_fails_fast_with_hint(self) -> None:
        """手动触发且窗口末日未同步：抛专项错误并引导上期/历史区间，不排队重试。"""
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=False),
            ),
            pytest.raises(
                agent_review_service.ReviewWindowNotReadyError,
                match="盘后同步（16:00）.*上期",
            ),
        ):
            await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="month", trade_date=_TRADE_DATE
                ),
                trigger="manual",
            )

    @pytest.mark.asyncio
    async def test_persists_no_target_marker_when_idle_account(self) -> None:
        """空仓无复盘对象：落「无对象」标记行（success）而非失败，展示层据此
        与「未执行」区分；不进 LLM、不沉淀经验。"""
        session = AsyncMock()
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.agent_review_generate.has_review_target",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                AsyncMock(),
            ) as insert_mock,
        ):
            result = await agent_review_service.generate_review(
                session,
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
                regenerate=True,
            )

        assert result.cached is False
        assert result.content.no_target_reason is not None
        assert result.content.trades == []
        assert result.content.agent_key == "short-line"
        insert_mock.assert_awaited_once()
        assert insert_mock.await_args.kwargs["status"] == "success"
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_raises_locked_when_lock_not_acquired(self) -> None:
        @asynccontextmanager
        async def _locked(*args, **kwargs):
            yield False

        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.agent_review_generate.has_review_target",
                AsyncMock(return_value=True),
            ),
            patch("app.services.trading.agent_review_generate.redis_lock", _locked),
            pytest.raises(PaperTradeReviewLockedError, match="正在生成"),
        ):
            await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
                regenerate=True,
            )

    @pytest.mark.asyncio
    async def test_generates_validates_and_persists(self) -> None:
        """就绪路径：LLM 输出 → 幻觉 cl_ord_id 剔除 → 落库（model=None）。"""

        @asynccontextmanager
        async def _locked(*args, **kwargs):
            yield True

        llm_content = _content().model_copy(
            update={
                "trades": _content().trades
                + [
                    _content().trades[0].model_copy(
                        update={"cl_ord_id": "HALLUCINATED", "stock_code": "999999"}
                    )
                ]
            }
        )

        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.agent_review_generate.has_review_target",
                AsyncMock(return_value=True),
            ),
            patch("app.services.trading.agent_review_generate.redis_lock", _locked),
            patch(
                "app.services.trading.agent_review_generate.collect_window_input",
                AsyncMock(
                    return_value={"orders": [{"cl_ord_id": "A"}, {"cl_ord_id": "B"}]}
                ),
            ),
            patch(
                "app.services.trading.agent_review_generate.market_review_optional",
                AsyncMock(return_value={"overall": "主线发酵"}),
            ),
            patch(
                "app.services.trading.agent_methodology.build_methodology_input",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.run_review_llm",
                AsyncMock(return_value=llm_content),
            ) as llm_mock,
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                AsyncMock(),
            ) as insert_mock,
            patch(
                "app.services.trading.agent_memory_service.sediment_experiences",
                AsyncMock(return_value=1),
            ) as sediment_mock,
        ):
            session = AsyncMock()
            result = await agent_review_service.generate_review(
                session,
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
                regenerate=True,
            )

        assert result.cached is False
        # 幻觉 cl_ord_id 被剔除，仅保留窗口内真实委托
        assert [t.cl_ord_id for t in result.content.trades] == ["A"]
        llm_mock.assert_awaited_once()
        insert_mock.assert_awaited_once()
        kwargs = insert_mock.await_args.kwargs
        assert kwargs["skill_id"] == agent_review_service.REVIEW_SKILL_ID
        assert kwargs["model"] is None
        assert kwargs["status"] == "success"
        # 批次 9：经验以缓存行 id 溯源沉淀，与缓存行同一事务提交
        sediment_mock.assert_awaited_once()
        assert sediment_mock.await_args.kwargs["source_result_id"] == insert_mock.return_value
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_long_period_filters_key_trades_and_experiences(self) -> None:
        """季/半年/年：输入筛关键交易，经验只留体系级（§4.2/§4.6）。"""

        @asynccontextmanager
        async def _locked(*args, **kwargs):
            yield True

        quarter = _content_dict("quarter")
        quarter["experiences"].append(
            {"title": "单笔教训", "body": "某笔追高", "mem_type": "lesson"}
        )
        llm_content = PaperTradeReviewContent.model_validate(quarter)
        selection = MagicMock()
        selection.to_wire.return_value = {
            "cl_ord_ids": ["A"],
            "tags": {"A": ["盈利前列"]},
            "total_candidates": 9,
        }

        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.agent_review_generate.has_review_target",
                AsyncMock(return_value=True),
            ),
            patch("app.services.trading.agent_review_generate.redis_lock", _locked),
            patch(
                "app.services.trading.agent_review_generate.collect_window_input",
                AsyncMock(return_value={"orders": [{"cl_ord_id": "A"}]}),
            ),
            patch(
                "app.services.trading.agent_review_generate.load_key_trade_selection",
                AsyncMock(return_value=selection),
            ) as key_mock,
            patch(
                "app.services.trading.agent_review_generate.filter_window_input",
                MagicMock(return_value={"orders": [{"cl_ord_id": "A"}]}),
            ) as filter_mock,
            patch(
                "app.services.trading.agent_review_generate.market_review_optional",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_methodology.build_methodology_input",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.run_review_llm",
                AsyncMock(return_value=llm_content),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                AsyncMock(),
            ),
            patch(
                "app.services.trading.agent_memory_service.sediment_experiences",
                AsyncMock(return_value=1),
            ) as sediment_mock,
        ):
            result = await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="quarter", trade_date=_TRADE_DATE
                ),
                regenerate=True,
            )

        key_mock.assert_awaited_once()
        filter_mock.assert_called_once()
        # 只沉淀 method/discipline 体系级经验，lesson 被过滤
        assert [e.mem_type for e in result.content.experiences] == ["discipline"]
        assert sediment_mock.await_args.kwargs["experiences"] == result.content.experiences
        # 专属板块原样落库（合法性由 agent_review_sections 单测覆盖）
        assert [s.key for s in result.content.sections] == [
            "return_attribution",
            "system_review",
        ]


@pytest.mark.unit
class TestEnsureWindowReady:
    """派发前预检：窗口末日盘后同步未落库直接拒绝（不进重试队列）。"""

    @pytest.mark.asyncio
    async def test_raises_with_manual_hint_when_sync_missing(self) -> None:
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_window.sync_landed",
                AsyncMock(return_value=False),
            ),
            pytest.raises(
                agent_review_service.ReviewWindowNotReadyError,
                match="16:00.*上期",
            ),
        ):
            await agent_review_service.ensure_window_ready(
                AsyncMock(), _agent(), _window()
            )

    @pytest.mark.asyncio
    async def test_passes_when_sync_landed(self) -> None:
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.services.trading.agent_review_window.sync_landed",
                AsyncMock(return_value=True),
            ),
        ):
            await agent_review_service.ensure_window_ready(
                AsyncMock(), _agent(), _window()
            )


@pytest.mark.unit
class TestRunLlmPersona:
    @pytest.mark.asyncio
    async def test_injects_registry_persona_into_user_prompt(self) -> None:
        """复盘 user_prompt 装载 per-agent 技能包契约（D34 skill 化）+ 注册行人设段。"""
        agent = SimpleNamespace(
            agent_key="short-line",
            llm_config_id=None,
            name="短线猎手",
            tagline="趋势短线：顺势而为，快进快出",
        )
        structured = AsyncMock(return_value=_content())
        with patch(
            "app.agent.runtime.structured.run_structured", structured
        ) as run_mock:
            await agent_review_llm.run_review_llm(
                AsyncMock(), agent, "day", _TRADE_DATE, {"orders": []}
            )

        user_prompt = run_mock.await_args.kwargs["user_prompt"]
        # 契约来自 skills/trading-short-line/review_prompt.yaml（真实文件装载）
        assert "复盘官" in user_prompt
        assert "盘面语境" in user_prompt
        assert "方法论验证" in user_prompt
        assert "短线猎手" in user_prompt
        assert "趋势短线：顺势而为，快进快出" in user_prompt
        assert run_mock.await_args.kwargs["config_id"] is None


@pytest.mark.unit
class TestReviewPromptSkillId:
    def test_specific_package_when_registered(self) -> None:
        assert agent_review_service.review_prompt_skill_id("short-line") == (
            "trading-short-line"
        )

    def test_shared_default_fallback_for_unregistered_agent(self) -> None:
        """未建专属技能目录的新 Agent 回退 trading-default（D28 扩展性镜像）。"""
        assert agent_review_service.review_prompt_skill_id("no-such-agent") == (
            "trading-default"
        )


@pytest.mark.unit
class TestMarketReviewOptional:
    @pytest.mark.asyncio
    async def test_returns_sections_when_ready(self) -> None:
        review = {"sections": {"emotion": "主线发酵"}, "date": "2026-07-15"}
        with patch(
            "app.services.trading.agent_plan_input.market_review_sections",
            AsyncMock(return_value=review),
        ):
            result = await agent_review_inputs.market_review_optional(
                AsyncMock(), _TRADE_DATE
            )
        assert result == {"emotion": "主线发酵"}

    @pytest.mark.asyncio
    async def test_degrades_to_none_when_missing(self) -> None:
        """补跑历史窗口时当日解读缺失：降级 None 不阻塞复盘。"""
        with patch(
            "app.services.trading.agent_plan_input.market_review_sections",
            AsyncMock(side_effect=ReviewInputDataNotReadyError("缺失")),
        ):
            result = await agent_review_inputs.market_review_optional(
                AsyncMock(), _TRADE_DATE
            )
        assert result is None


@pytest.mark.unit
class TestLegacyCacheCompat:
    def test_contract_version_is_part_of_cache_key(self) -> None:
        """契约版本进缓存键：升级后旧行失配重算，不再补空 sections 返回。"""
        import hashlib

        from app.services.trading.agent_review_content import REVIEW_CONTRACT_VERSION

        raw = (
            f"paper-trade-review:v{REVIEW_CONTRACT_VERSION}:short-line:7:day:"
            "2026-07-01:2026-07-15"
        )
        expected = hashlib.sha256(raw.encode()).hexdigest()
        assert (
            agent_review_cache.input_hash(
                "short-line", 7, "day", date(2026, 7, 1), _TRADE_DATE
            )
            == expected
        )

    def test_backfills_missing_d34_keys(self) -> None:
        """D34 前缓存行缺 market_context/methodology_check/no_target_reason：补空值可读。"""
        legacy = {
            k: v
            for k, v in _content_dict().items()
            if k not in ("market_context", "methodology_check", "no_target_reason")
        }
        content = PaperTradeReviewContent.model_validate(legacy)
        assert content.market_context == ""
        assert content.methodology_check == []
        assert content.no_target_reason is None
        assert content.overall == "整体执行纪律良好"

    def test_generated_content_carries_new_fields(self) -> None:
        content = _content()
        assert content.market_context == "主线板块发酵期，情绪偏进攻"
        assert content.methodology_check[0].verdict == "violated"
        assert content.no_target_reason is None


@pytest.mark.unit
class TestContentContract:
    """全空内容必须有 no_target_reason 标记：防 LLM 偷懒交空复盘（触发重试）。"""

    def _lazy_dict(self) -> dict:
        return {
            "period": "day",
            "trade_date": _TRADE_DATE.isoformat(),
            "overall": "",
            "trades": [],
            "bias": "",
            "suggestion": "",
            "market_context": "",
            "methodology_check": [],
            "experiences": [],
            "no_target_reason": None,
        }

    def test_empty_content_without_marker_raises(self) -> None:
        with pytest.raises(ValidationError, match="复盘内容全空"):
            PaperTradeReviewContent.model_validate(self._lazy_dict())

    def test_marker_allows_empty_content(self) -> None:
        lazy = {**self._lazy_dict(), "no_target_reason": "复盘窗口内无委托成交"}
        content = PaperTradeReviewContent.model_validate(lazy)
        assert content.no_target_reason == "复盘窗口内无委托成交"

    def test_any_text_field_saves_all_blank_content(self) -> None:
        """无交易窗口的持仓复盘（trades 空、overall 空）只要 suggestion 有内容即合法。"""
        lazy = {**self._lazy_dict(), "suggestion": "下周期维持观望纪律"}
        assert PaperTradeReviewContent.model_validate(lazy).suggestion.endswith("纪律")


@pytest.mark.unit
class TestValidate:
    def test_filters_hallucinated_cl_ord_ids(self) -> None:
        content = _content()
        patched = content.model_copy(
            update={"trades": content.trades + [content.trades[0].model_copy(update={"cl_ord_id": "X"})]}
        )

        result = agent_review_llm.validate_review_trades(patched, {"A"})

        assert [t.cl_ord_id for t in result.trades] == ["A"]

    def test_keeps_empty_trades(self) -> None:
        content = _content().model_copy(update={"trades": []})

        assert agent_review_llm.validate_review_trades(content, {"A"}).trades == []


@pytest.mark.unit
class TestPeriodEndChecks:
    def _patch_next(
        self, monkeypatch: pytest.MonkeyPatch, next_day: date | None
    ) -> AsyncMock:
        async def fake_next_trading_day(
            session: AsyncMock, day: date
        ) -> date | None:
            return next_day

        from app.services.market import trade_calendar_service

        monkeypatch.setattr(
            trade_calendar_service, "next_trading_day", fake_next_trading_day
        )
        return AsyncMock()

    @pytest.mark.asyncio
    async def test_week_false_when_next_day_same_iso_week(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 周三之后周四是交易日 → 未到周期末
        session = self._patch_next(monkeypatch, date(2026, 7, 16))
        assert await agent_review_periods.is_last_trading_day_of_week(
            session, _TRADE_DATE
        ) is False

    @pytest.mark.asyncio
    async def test_week_true_when_next_day_crosses_week(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 周五之后下一交易日是下周一 → 周期末
        session = self._patch_next(monkeypatch, date(2026, 7, 20))
        assert await agent_review_periods.is_last_trading_day_of_week(
            session, date(2026, 7, 17)
        ) is True

    @pytest.mark.asyncio
    async def test_week_true_when_no_next_trading_day(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert await agent_review_periods.is_last_trading_day_of_week(
            self._patch_next(monkeypatch, None), date(2026, 7, 17)
        ) is True

    @pytest.mark.asyncio
    async def test_month_false_when_next_day_same_month(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._patch_next(monkeypatch, date(2026, 7, 30))
        assert await agent_review_periods.is_last_trading_day_of_month(
            session, date(2026, 7, 29)
        ) is False

    @pytest.mark.asyncio
    async def test_month_true_when_next_day_crosses_month(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = self._patch_next(monkeypatch, date(2026, 8, 3))
        assert await agent_review_periods.is_last_trading_day_of_month(
            session, date(2026, 7, 31)
        ) is True


@pytest.mark.unit
class TestRecorderWiring:
    """D35 会话管理：generate_review 全程经 AgentRunRecorder 落执行轨迹。"""

    def _recorder(self) -> MagicMock:
        rec = MagicMock()
        rec.start = AsyncMock()
        rec.finish = AsyncMock()

        @asynccontextmanager
        async def _step(*args, **kwargs):
            yield

        rec.step = MagicMock(side_effect=_step)
        return rec

    @pytest.mark.asyncio
    async def test_cache_hit_finishes_skipped_without_steps(self) -> None:
        rec = self._recorder()
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=_cached_row(_content_dict())),
            ),
            patch(
                "app.services.trading.agent_review_generate.AgentRunRecorder",
                return_value=rec,
            ),
        ):
            result = await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
            )

        assert result.cached is True
        rec.start.assert_awaited_once()
        rec.finish.assert_awaited_once_with(
            "skipped", summary={"cache_hit": True, "stage": "pre_lock"}
        )
        rec.step.assert_not_called()

    @pytest.mark.asyncio
    async def test_not_ready_finishes_failed_then_raises(self) -> None:
        rec = self._recorder()
        with (
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_review_generate.sync_landed",
                AsyncMock(return_value=False),
            ),
            patch(
                "app.services.trading.agent_review_generate.AgentRunRecorder",
                return_value=rec,
            ),
            pytest.raises(ReviewInputDataNotReadyError, match="尚未落库"),
        ):
            await agent_review_service.generate_review(
                AsyncMock(),
                _agent(),
                ReviewWindowRequest.from_values(
                    period="day", trade_date=_TRADE_DATE
                ),
            )

        rec.finish.assert_awaited_once()
        args, kwargs = rec.finish.await_args
        assert args[0] == "failed"
        assert "尚未落库" in kwargs["error_msg"]
