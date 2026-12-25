"""按需复盘派发入口单测（B4）：周期/Agent/交易日校验 + 派发参数形状。"""

from contextlib import ExitStack
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import BadRequestError, NotFoundError
from app.services.market.trade_calendar_service import NonTradingDayError
from app.services.trading.agent_review_periods import ReviewWindow
from app.services.trading.agent_review_service import ReviewWindowNotReadyError
from app.services.trading.agent_review_triggers import (
    REVIEW_TASK_NAME,
    enqueue_review_generation,
)

_TRADE_DATE = date(2026, 7, 17)


def _window(
    period: str = "day",
    start: date = _TRADE_DATE,
    end: date = _TRADE_DATE,
    *,
    trading_days: tuple[date, ...] | None = None,
) -> ReviewWindow:
    """已收边的复盘窗口替身（解析本身由 agent_review_periods 单测覆盖）。"""
    days = trading_days if trading_days is not None else (
        (start,) if start == end else (start, end)
    )
    return ReviewWindow(
        period=period,  # type: ignore[arg-type]
        requested_start=start,
        requested_end=end,
        start=start,
        end=end,
        trading_days=days,
    )


def _patch_env(
    *,
    trading_day: bool = True,
    agent_missing: bool = False,
    window: ReviewWindow | None = None,
):
    """返回 (打桩栈, mocks)：日历/Agent 注册表/窗口预检/派发器全部替身。"""
    get_agent = AsyncMock(return_value=MagicMock(agent_key="short-line"))
    if agent_missing:
        get_agent.side_effect = NotFoundError("交易 Agent ghost 不存在")
    resolve_window = AsyncMock(return_value=window or _window())
    if not trading_day:
        resolve_window.side_effect = NonTradingDayError(
            f"{_TRADE_DATE.isoformat()} 不是交易日，复盘只对交易日有效"
        )
    ensure_ready = AsyncMock()
    dispatch = AsyncMock(return_value=MagicMock(id=42, celery_task_id="celery-42"))

    stack = ExitStack()
    stack.enter_context(patch("app.services.trading.agent_registry.get_agent", get_agent))
    stack.enter_context(
        patch(
            "app.services.trading.agent_review_service.resolve_requested_window",
            resolve_window,
        )
    )
    stack.enter_context(
        patch(
            "app.services.trading.agent_review_service.ensure_window_ready",
            ensure_ready,
        )
    )
    stack.enter_context(
        patch("collector.runtime.dispatcher.dispatch_collector_task", dispatch)
    )
    return stack, {
        "get_agent": get_agent,
        "resolve_window": resolve_window,
        "ensure_ready": ensure_ready,
        "dispatch": dispatch,
    }


@pytest.mark.unit
class TestEnqueueReviewGeneration:
    @pytest.mark.asyncio
    async def test_dispatches_with_expected_params(self) -> None:
        window = _window("quarter", start=date(2026, 7, 1), end=_TRADE_DATE)
        stack, mocks = _patch_env(window=window)
        with stack:
            log = await enqueue_review_generation(
                MagicMock(),
                "short-line",
                period="quarter",
                trade_date=_TRADE_DATE,
                regenerate=True,
            )

        assert log.id == 42
        assert log.celery_task_id == "celery-42"
        mocks["get_agent"].assert_awaited_once()
        assert mocks["get_agent"].await_args.args[1] == "short-line"
        args = mocks["dispatch"].await_args.args
        assert args[1] == REVIEW_TASK_NAME
        assert args[2] == {
            "agent_key": "short-line",
            "period": "quarter",
            "regenerate": True,
            "start_date": "2026-07-01",
            "end_date": "2026-07-17",
        }

    @pytest.mark.asyncio
    async def test_pins_resolved_window_when_trade_date_absent(self) -> None:
        """未传基准日时：派发参数钉住解析后的窗口，worker 不再重取 latest。"""
        window = _window("day", start=date(2026, 7, 17), end=date(2026, 7, 17))
        stack, mocks = _patch_env(window=window)
        with stack:
            await enqueue_review_generation(MagicMock(), "short-line", period="day")

        assert mocks["dispatch"].await_args.args[2] == {
            "agent_key": "short-line",
            "period": "day",
            "regenerate": False,
            "start_date": "2026-07-17",
            "end_date": "2026-07-17",
        }
        mocks["resolve_window"].assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rejects_unknown_period_before_dispatch(self) -> None:
        stack, mocks = _patch_env()
        with stack:
            with pytest.raises(BadRequestError, match="未知复盘周期"):
                await enqueue_review_generation(
                    MagicMock(), "short-line", period="decade"
                )

        mocks["get_agent"].assert_not_awaited()
        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_raises_when_agent_missing(self) -> None:
        stack, mocks = _patch_env(agent_missing=True)
        with stack:
            with pytest.raises(NotFoundError):
                await enqueue_review_generation(MagicMock(), "ghost", period="week")

        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_non_trading_day(self) -> None:
        stack, mocks = _patch_env(trading_day=False)
        with stack:
            with pytest.raises(NonTradingDayError):
                await enqueue_review_generation(
                    MagicMock(), "short-line", period="month", trade_date=_TRADE_DATE
                )

        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_custom_range_pins_mapped_window(self) -> None:
        """B5：仅区间时由服务层按跨度映射周期并收边，派发钉住映射后的周期与收边日。"""
        window = _window(
            "month", start=date(2026, 6, 1), end=date(2026, 7, 17)
        )
        stack, mocks = _patch_env(window=window)
        with stack:
            await enqueue_review_generation(
                MagicMock(),
                "short-line",
                start_date=date(2026, 6, 1),
                end_date=date(2026, 7, 17),
                scope="previous",
            )

        assert mocks["dispatch"].await_args.args[2] == {
            "agent_key": "short-line",
            "regenerate": False,
            "period": "month",
            "start_date": "2026-06-01",
            "end_date": "2026-07-17",
        }
        request = mocks["resolve_window"].await_args.args[1]
        assert request.period is None
        assert request.start_date == date(2026, 6, 1)
        assert request.end_date == date(2026, 7, 17)

    @pytest.mark.asyncio
    async def test_rejects_empty_window_before_dispatch(self) -> None:
        """窗口内无交易日（如春节周的上期）：派发前 400，不进重试队列。"""
        empty = _window(
            "week",
            start=date(2026, 2, 16),
            end=date(2026, 2, 20),
            trading_days=(),
        )
        stack, mocks = _patch_env(window=empty)
        with stack:
            with pytest.raises(BadRequestError, match="没有交易日"):
                await enqueue_review_generation(
                    MagicMock(), "short-line", period="week", scope="previous"
                )

        mocks["ensure_ready"].assert_not_awaited()
        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_unpaired_range(self) -> None:
        stack, mocks = _patch_env()
        with stack:
            with pytest.raises(BadRequestError, match="须同时提供"):
                await enqueue_review_generation(
                    MagicMock(), "short-line", start_date=date(2026, 6, 1)
                )

        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_reversed_range(self) -> None:
        stack, mocks = _patch_env()
        with stack:
            with pytest.raises(BadRequestError, match="早于"):
                await enqueue_review_generation(
                    MagicMock(),
                    "short-line",
                    start_date=date(2026, 7, 17),
                    end_date=date(2026, 6, 1),
                )

        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_requires_period_or_range(self) -> None:
        stack, mocks = _patch_env()
        with stack:
            with pytest.raises(BadRequestError, match="缺少复盘周期"):
                await enqueue_review_generation(MagicMock(), "short-line")

        mocks["get_agent"].assert_not_awaited()
        mocks["dispatch"].assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_when_window_sync_pending(self) -> None:
        """窗口末日盘后同步未落库：派发前直接拒绝，不产生注定失败的任务。"""
        stack, mocks = _patch_env()
        mocks["ensure_ready"].side_effect = ReviewWindowNotReadyError(
            "2026-07-17 盘后同步（16:00）尚未落库，复盘输入未就绪"
        )
        with stack:
            with pytest.raises(ReviewWindowNotReadyError, match="16:00"):
                await enqueue_review_generation(
                    MagicMock(), "short-line", period="month"
                )

        mocks["resolve_window"].assert_awaited_once()
        mocks["dispatch"].assert_not_awaited()
