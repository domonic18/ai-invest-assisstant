"""P4-b 计划价位基准折算单测（盘中止损跨除权误判修复）。

核心真源：300146（汤臣倍健）2026-04-21 除权除息（10派4.50）真实数值——
ifzq 前复权/不复权两序列实测：
    2026-04-20  raw close 11.13   qfq close 10.684   比值 0.959928
    2026-04-21  raw close 10.72   qfq close 10.72    比值 1.0（除权日末端归一）

计划止损 10.70（04-20 raw 基准）在 04-21 未折算会被现价 10.68 假击穿；
折算后 10.27 → 正常不触发。
"""

import time
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.trading import plan_price_adjust as ppa
from app.services.trading.agent_intraday_decision import (
    L0_NO_ACTION,
    L0_TRIGGERED,
    REASON_BUY_ZONE,
    REASON_STOP_LOSS,
    effective_levels,
    evaluate_l0,
    evaluate_plan_sanity,
    plan_sanity_reason,
)

_BASIS = date(2026, 4, 20)
_EX_DIV_DAY = date(2026, 4, 21)
#: 04-20 raw 收盘（除权前）
_RAW_CLOSE_0420 = 11.13
#: 04-21 除权参考价（前收盘 11.13 派息 0.45 → 10.68）
_EX_REF_PRICE = 10.68
#: 折算后止损（10.70 × 0.959928 ≈ 10.27）
_ADJUSTED_STOP = 10.70 * 0.959928


def _rows(pairs: list[tuple[date, float]]) -> list[dict]:
    return [
        {"stock_code": "300146", "trade_date": day, "close": close, "open": close,
         "high": close, "low": close, "volume": 1000, "amount": None}
        for day, close in pairs
    ]


#: 收盘后（源已含 04-21 bar）：qfq 序列已按除权事件回溯调整
_QFQ_AFTER_CLOSE = _rows(
    [(date(2026, 4, 17), 10.644), (_BASIS, 10.684), (_EX_DIV_DAY, 10.72)]
)
_RAW_AFTER_CLOSE = _rows(
    [(date(2026, 4, 17), 11.09), (_BASIS, _RAW_CLOSE_0420), (_EX_DIV_DAY, 10.72)]
)
#: 盘中（当日 bar 未入库）：qfq 序列止于 04-20 且仍为 raw 值
_QFQ_INTRADAY = _rows([(date(2026, 4, 17), 11.09), (_BASIS, _RAW_CLOSE_0420)])
_RAW_INTRADAY = _rows([(date(2026, 4, 17), 11.09), (_BASIS, _RAW_CLOSE_0420)])


def _plan(**overrides: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": 1,
        "plan_date": _BASIS,
        "stock_code": "300146",
        "plan_type": "buy",
        "buy_zone_low": Decimal("10.00"),
        "buy_zone_high": Decimal("10.50"),
        "target_price": Decimal("11.50"),
        "stop_loss": Decimal("9.60"),
        "price_basis_date": _BASIS,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.unit
class TestComputeAdjustRatio:
    def test_real_ex_div_ratio_after_close(self) -> None:
        """真实除权日：k = qfq(基准日)/raw(基准日) = 0.959928。"""
        ratio = ppa.compute_adjust_ratio(
            _QFQ_AFTER_CLOSE, _RAW_AFTER_CLOSE, basis_date=_BASIS, today=_EX_DIV_DAY
        )
        assert ratio == pytest.approx(0.959928, abs=1e-6)

    def test_intraday_applies_today_factor(self) -> None:
        """盘中当日 bar 未入库：补当日因子 prev_close/raw_close(上一交易日)。"""
        ratio = ppa.compute_adjust_ratio(
            _QFQ_INTRADAY,
            _RAW_INTRADAY,
            basis_date=_BASIS,
            today=_EX_DIV_DAY,
            prev_close=_EX_REF_PRICE,
        )
        assert ratio == pytest.approx(_EX_REF_PRICE / _RAW_CLOSE_0420, abs=1e-6)

    def test_no_event_normalized_to_one(self) -> None:
        """无除权事件：qfq ≡ raw → k=1（|k−1|<0.005 归一）。"""
        rows = _rows([(_BASIS, 11.13)])
        ratio = ppa.compute_adjust_ratio(
            rows, rows, basis_date=_BASIS, today=_EX_DIV_DAY, prev_close=11.13
        )
        assert ratio == 1.0

    def test_intraday_without_prev_close_is_unknown(self) -> None:
        """盘中当日因子不可知（缺昨收）→ 不可算（宁缺毋假）。"""
        ratio = ppa.compute_adjust_ratio(
            _QFQ_INTRADAY, _RAW_INTRADAY, basis_date=_BASIS, today=_EX_DIV_DAY
        )
        assert ratio is None

    def test_empty_series_unknown(self) -> None:
        assert (
            ppa.compute_adjust_ratio([], [], basis_date=_BASIS, today=_EX_DIV_DAY) is None
        )

    def test_basis_before_common_bars_unknown(self) -> None:
        ratio = ppa.compute_adjust_ratio(
            _QFQ_AFTER_CLOSE,
            _RAW_AFTER_CLOSE,
            basis_date=date(2026, 4, 1),
            today=_EX_DIV_DAY,
        )
        assert ratio is None


@pytest.mark.unit
class TestAdjustRatio:
    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> None:
        ppa._RATIO_CACHE.clear()

    @pytest.mark.asyncio
    async def test_same_key_fetches_once(self) -> None:
        with (
            patch.object(ppa, "fetch_qfq_daily", AsyncMock(return_value=_QFQ_AFTER_CLOSE)) as qfq,
            patch.object(ppa, "fetch_raw_daily", AsyncMock(return_value=_RAW_AFTER_CLOSE)) as raw,
        ):
            first = await ppa.adjust_ratio("300146", _BASIS, _EX_DIV_DAY)
            second = await ppa.adjust_ratio("300146", _BASIS, _EX_DIV_DAY)
        assert first == second == pytest.approx(0.959928, abs=1e-6)
        assert qfq.await_count == 1
        assert raw.await_count == 1

    @pytest.mark.asyncio
    async def test_basis_today_skips_fetch(self) -> None:
        """基准日=今日（同基准）→ k=1 且不取数。"""
        with (
            patch.object(ppa, "fetch_qfq_daily", AsyncMock()) as qfq,
            patch.object(ppa, "fetch_raw_daily", AsyncMock()) as raw,
        ):
            ratio = await ppa.adjust_ratio("300146", _EX_DIV_DAY, _EX_DIV_DAY)
        assert ratio == 1.0
        qfq.assert_not_awaited()
        raw.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_negative_result_cached_then_retryable(self) -> None:
        """负结果只缓存 30 分钟（取数失败允许当班重试）。"""
        fetch = AsyncMock(return_value=[])
        with (
            patch.object(ppa, "fetch_qfq_daily", fetch),
            patch.object(ppa, "fetch_raw_daily", AsyncMock(return_value=[])),
        ):
            assert await ppa.adjust_ratio("300146", _BASIS, _EX_DIV_DAY) is None
            assert await ppa.adjust_ratio("300146", _BASIS, _EX_DIV_DAY) is None
            assert fetch.await_count == 1
            # 时钟推进超过负结果 TTL → 重新取数
            ppa._RATIO_CACHE[("300146", _BASIS, _EX_DIV_DAY, False)] = (
                None,
                time.monotonic() - 1,
            )
            assert await ppa.adjust_ratio("300146", _BASIS, _EX_DIV_DAY) is None
            assert fetch.await_count == 2

    @pytest.mark.asyncio
    async def test_negative_without_prev_close_does_not_block_retry(self) -> None:
        """缺昨收导致的负结果与「已知昨收」的调用分开缓存，互不顶掉。"""
        fetch = AsyncMock(return_value=[])
        with (
            patch.object(ppa, "fetch_qfq_daily", fetch),
            patch.object(ppa, "fetch_raw_daily", AsyncMock(return_value=[])),
        ):
            assert await ppa.adjust_ratio("300146", _BASIS, _EX_DIV_DAY) is None
            assert (
                await ppa.adjust_ratio(
                    "300146", _BASIS, _EX_DIV_DAY, prev_close=_EX_REF_PRICE
                )
                is None
            )
            assert fetch.await_count == 2


@pytest.mark.unit
class TestEffectiveLevels:
    def test_levels_scaled_by_ratio(self) -> None:
        levels = effective_levels(
            _plan(stop_loss=Decimal("10.70")), adjust_ratio=0.959928, basis_date=_BASIS
        )
        assert levels.stop_loss == pytest.approx(_ADJUSTED_STOP, abs=1e-4)
        assert levels.buy_zone_low == pytest.approx(10.00 * 0.959928, abs=1e-4)
        assert levels.ex_div_detected is True
        assert levels.basis_date == "2026-04-20"

    def test_unknown_ratio_keeps_stored_levels_and_marks_stop(self) -> None:
        levels = effective_levels(
            _plan(stop_loss=Decimal("10.70")),
            adjust_ratio=None,
            ratio_known=False,
            basis_date=_BASIS,
        )
        assert levels.stop_loss == pytest.approx(10.70)
        assert levels.stop_comparable is False
        assert levels.ex_div_detected is False


@pytest.mark.unit
class TestL0WithAdjustedLevels:
    def test_real_false_stop_avoided(self) -> None:
        """真实场景：04-21 现价 10.68 未折算假止损；折算后（10.27）不触发。"""
        plan = _plan(plan_type="sell", target_price=Decimal("12.00"), stop_loss=Decimal("10.70"))
        raw_levels = effective_levels(plan, basis_date=_BASIS)
        assert raw_levels.stop_loss == pytest.approx(10.70)
        unadjusted = evaluate_l0(plan, price=10.68, prev_close=_EX_REF_PRICE, levels=raw_levels)
        assert unadjusted.verdict == L0_TRIGGERED
        assert unadjusted.trigger_reason == REASON_STOP_LOSS

        adjusted_levels = effective_levels(
            plan, adjust_ratio=0.959928, basis_date=_BASIS
        )
        adjusted = evaluate_l0(
            plan, price=10.68, prev_close=_EX_REF_PRICE, levels=adjusted_levels
        )
        assert adjusted.verdict == L0_NO_ACTION

    def test_sell_real_break_still_triggers(self) -> None:
        plan = _plan(plan_type="sell", target_price=Decimal("12.00"), stop_loss=Decimal("10.70"))
        levels = effective_levels(plan, adjust_ratio=0.959928, basis_date=_BASIS)
        result = evaluate_l0(plan, price=10.20, prev_close=_EX_REF_PRICE, levels=levels)
        assert result.verdict == L0_TRIGGERED
        assert result.trigger_reason == REASON_STOP_LOSS

    def test_buy_zone_shifted_down_by_ratio(self) -> None:
        """除权后买区整体下移：现价落在折算后买区内才触发。"""
        plan = _plan()
        levels = effective_levels(plan, adjust_ratio=0.959928, basis_date=_BASIS)
        # 折算后买区 [9.599, 10.078]：10.00 触发，10.10 不触发
        assert evaluate_l0(plan, price=10.00, prev_close=10.0, levels=levels).verdict == (
            L0_TRIGGERED
        )
        assert evaluate_l0(plan, price=10.00, prev_close=10.0, levels=levels).trigger_reason == (
            REASON_BUY_ZONE
        )
        assert evaluate_l0(plan, price=10.10, prev_close=10.0, levels=levels).verdict == (
            L0_NO_ACTION
        )

    def test_unknown_ratio_skips_stop_reject(self) -> None:
        """折算系数不可知 → 止损不参与比价（不再因未折算价位否决买入）。"""
        plan = _plan()
        # 未折算：现价 9.50 已跌破存量止损 9.60 → 纪律否决
        unadjusted = effective_levels(
            plan, adjust_ratio=None, ratio_known=True, basis_date=_BASIS
        )
        assert evaluate_l0(plan, price=9.50, prev_close=10.0, levels=unadjusted).reject is True
        unknown = evaluate_l0(
            plan,
            price=9.50,
            prev_close=10.0,
            levels=effective_levels(
                plan, adjust_ratio=None, ratio_known=False, basis_date=_BASIS
            ),
        )
        assert unknown.reject is False
        assert unknown.verdict != L0_TRIGGERED


@pytest.mark.unit
class TestSanityWithAdjustedLevels:
    def test_deep_break_not_judged_on_unadjusted_stop(self) -> None:
        """除权跳空不是深度破位：折算后不判死单（invalid 终态不可逆）。

        存量止损 10.70（04-20 基准）：现价 8.50 未折算时 8.50 < 10.70×0.8=8.56
        → 误判深度破位；折算后止损 10.27 → 8.50 > 10.27×0.8=8.22 → 不判死单。
        """
        plan = _plan(stop_loss=Decimal("10.70"))
        raw_levels = effective_levels(plan, basis_date=_BASIS)
        assert (
            evaluate_plan_sanity(plan, price=8.50, levels=raw_levels) is not None
        )  # 未折算 → 误判深度破位
        levels = effective_levels(plan, adjust_ratio=0.959928, basis_date=_BASIS)
        assert evaluate_plan_sanity(plan, price=8.50, levels=levels) is None

    def test_unknown_ratio_skips_break_rule_but_keeps_chase_rule(self) -> None:
        # 深度破位规则跳过
        assert plan_sanity_reason(
            plan_type="buy",
            buy_zone_high=Decimal("10.50"),
            stop_loss=Decimal("10.70"),
            price=7.0,
            skip_stop_rule=True,
        ) is None
        # 追高规则保留
        reason = plan_sanity_reason(
            plan_type="buy",
            buy_zone_high=Decimal("10.50"),
            stop_loss=Decimal("10.70"),
            price=20.0,
            skip_stop_rule=True,
        )
        assert reason is not None and "追高无意义" in reason
