"""market_regime 机械信号层单元测试（校准回放 + suggest_entry 机械门）。

校准表为 2026-09-10~11-27 staging DB 实测序列（金额单位亿，比例相除单位抵消；
缺失行如 09-17~09-22 按库内真实缺行留空）。断言锚定 20 个交易日的回放结论：
前兆路径 A∧B 仅命中 11-26，确认路径仅命中 11-27，崩盘窗 09-28~10-20 全部安静。
"""

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app.services.trading.market_regime import (
    RegimeCheckResult,
    compute_entry_signals,
    run_daily_regime_check,
)

pytestmark = pytest.mark.unit

# (日期, 全市场成交额/亿, 上涨家数, 下跌家数)；None＝库内无该日广度
_CALIBRATION: list[tuple[str, float, int | None, int | None]] = [
    ("2026-09-10", 16490, None, None),
    ("2026-09-11", 19746, None, None),
    ("2026-09-14", 16311, None, None),
    ("2026-09-15", 16143, None, None),
    ("2026-09-16", 18408, 4170, 1188),
    ("2026-09-23", 17670, 1891, 3563),
    ("2026-09-24", 16554, 1120, 4305),
    ("2026-09-28", 17046, 898, 4553),
    ("2026-09-29", 14109, 3471, 1932),
    ("2026-09-30", 14394, 2566, 2824),
    ("2026-10-08", 16836, 1698, 3747),
    ("2026-10-09", 19018, 3296, 2145),
    ("2026-10-12", 15394, 1166, 4325),
    ("2026-10-13", 16781, 2909, 2485),
    ("2026-10-14", 14161, 978, 4496),
    ("2026-10-15", 16350, 429, 5108),
    ("2026-10-16", 15608, 3301, 2127),
    ("2026-10-19", 14394, 2274, 3129),
    ("2026-10-20", 14585, 3777, 1668),
    ("2026-11-06", 16590, 758, 4740),
    ("2026-11-09", 14842, 2242, 3147),
    ("2026-11-10", 15066, 4272, 1149),
    ("2026-11-11", 16793, 3538, 1826),
    ("2026-11-12", 19339, 875, 4634),
    ("2026-11-13", 16569, 765, 4747),
    ("2026-11-16", 14854, 1135, 4344),
    ("2026-11-17", 14593, 1325, 4119),
    ("2026-11-18", 13714, 1318, 4132),
    ("2026-11-19", 13063, 648, 4876),
    ("2026-11-20", 14239, 313, 5235),
    ("2026-11-23", 15549, 4658, 782),
    ("2026-11-24", 16585, 1951, 3498),
    ("2026-11-25", 13854, 561, 4379),
    ("2026-11-26", 13186, 1766, 3641),
    ("2026-11-27", 20019, 5381, 181),
]


def _signals_for(trade_date: str) -> dict:
    """按库内行序截取 ≤ trade_date 的 7 金额 + 2 广度窗口并计算信号（倒序，今日在前）。"""
    anchor = date.fromisoformat(trade_date)
    rows = [(date.fromisoformat(d), amt, up, dn) for d, amt, up, dn in _CALIBRATION]
    amounts = [(r[0], r[1]) for r in rows if r[0] <= anchor][-7:][::-1]
    breadth = [(r[0], r[2], r[3]) for r in rows if r[0] <= anchor][-2:][::-1]
    return compute_entry_signals(amounts, breadth)


class TestComputeEntrySignalsCalibration:
    def test_dip_window_entry_only_on_1126_and_1127(self) -> None:
        days = [
            "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23",
            "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27",
        ]
        allowed = {d for d in days if _signals_for(d)["entry_allowed"]}
        assert allowed == {"2026-11-26", "2026-11-27"}

    def test_crash_window_all_quiet(self) -> None:
        days = [
            "2026-09-28", "2026-09-29", "2026-09-30", "2026-10-08", "2026-10-09",
            "2026-10-12", "2026-10-13", "2026-10-14", "2026-10-15", "2026-10-16",
            "2026-10-19", "2026-10-20",
        ]
        for d in days:
            signals = _signals_for(d)
            # 全部为「有数据但门口不放行」，而非缺数兜底
            assert signals["signal_data_missing"] is False, d
            assert signals["entry_allowed"] is False, d

    def test_1126_fires_via_precursor_path(self) -> None:
        signals = _signals_for("2026-11-26")
        assert signals["vol_shrink_consecutive"] is True
        assert signals["breadth_repair_unflipped"] is True
        assert signals["flip_confirmed"] is False
        assert signals["inputs"]["ratio5_today"] == pytest.approx(0.900, abs=1e-3)

    def test_1127_fires_via_flip_confirmation(self) -> None:
        signals = _signals_for("2026-11-27")
        assert signals["flip_confirmed"] is True
        assert signals["vol_shrink_consecutive"] is False
        assert signals["breadth_repair_unflipped"] is False

    def test_0929_rebound_flip_not_confirmed(self) -> None:
        """09-29 反超但缩量（ratio 0.82）：既不构成前兆路径也过不了确认路径。"""
        signals = _signals_for("2026-09-29")
        assert signals["flip_confirmed"] is False
        assert signals["breadth_repair_unflipped"] is False
        assert signals["vol_shrink_consecutive"] is False

    def test_1009_flip_blocked_by_up_share(self) -> None:
        """10-09 反超＋量能 1.205 但上涨占比 60.6%<70%：确认路径不放行。"""
        signals = _signals_for("2026-10-09")
        assert signals["flip_confirmed"] is False
        assert signals["inputs"]["ratio5_today"] == pytest.approx(1.205, abs=1e-3)

    def test_1019_single_weak_signal_does_not_open_gate(self) -> None:
        """10-19 仅连续缩量成立、广度修复不足 2 倍：单弱信号门口不放行。"""
        signals = _signals_for("2026-10-19")
        assert signals["vol_shrink_consecutive"] is True
        assert signals["breadth_repair_unflipped"] is False
        assert signals["entry_allowed"] is False

    def test_1125_quiet_for_no_buy_anchor(self) -> None:
        """11-25（no_buy_plans_on 锚点日）：任何信号均不成立。"""
        signals = _signals_for("2026-11-25")
        assert signals["entry_allowed"] is False
        assert signals["vol_shrink_consecutive"] is False
        assert signals["breadth_repair_unflipped"] is False


class TestComputeEntrySignalsDegraded:
    def _windows(self, trade_date: str) -> tuple[list, list]:
        anchor = date.fromisoformat(trade_date)
        rows = [(date.fromisoformat(d), amt, up, dn) for d, amt, up, dn in _CALIBRATION]
        amounts = [(r[0], r[1]) for r in rows if r[0] <= anchor][-7:][::-1]
        breadth = [(r[0], r[2], r[3]) for r in rows if r[0] <= anchor][-2:][::-1]
        return amounts, breadth

    def test_insufficient_amount_rows_missing(self) -> None:
        amounts, breadth = self._windows("2026-11-26")
        signals = compute_entry_signals(amounts[:-1], breadth)
        assert signals["signal_data_missing"] is True
        assert signals["entry_allowed"] is False

    def test_breadth_date_mismatch_missing(self) -> None:
        amounts, breadth = self._windows("2026-11-26")
        breadth[0] = (date(2026, 11, 20), breadth[0][1], breadth[0][2])
        signals = compute_entry_signals(amounts, breadth)
        assert signals["signal_data_missing"] is True

    def test_null_breadth_counts_missing(self) -> None:
        amounts, breadth = self._windows("2026-09-28")
        breadth = [(breadth[0][0], None, breadth[0][2]), breadth[1]]
        signals = compute_entry_signals(amounts, breadth)
        assert signals["signal_data_missing"] is True


def _fake_regime() -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        id=1,
        phase="declining",
        phase_label="下行段",
        started_at=date(2026, 9, 22),
        transfer_conditions={"index_close_vs_ma20": "below"},
    )


class TestRunDailyRegimeCheckClamp:
    async def _run(self, *, llm_stance: str, entry_allowed: bool) -> dict:
        session = AsyncMock()
        signals = {
            "inputs": {"ratio5_today": 0.9, "ratio5_prev": 0.947, "up_today": 1766,
                       "down_today": 3641, "up_prev": 561},
            "vol_shrink_consecutive": entry_allowed,
            "breadth_repair_unflipped": entry_allowed,
            "flip_confirmed": False,
            "entry_allowed": entry_allowed,
            "signal_data_missing": False,
        }
        insert_result = AsyncMock(return_value=1)
        llm_result = RegimeCheckResult(stance=llm_stance, rationale="广度修复，地量")
        with (
            patch(
                "app.services.trading.market_regime.current_regime",
                new=AsyncMock(return_value=_fake_regime()),
            ),
            patch(
                "app.services.trading.market_regime._collect_facts",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "app.services.trading.market_regime._entry_signals",
                new=AsyncMock(return_value=signals),
            ),
            patch(
                "app.agent.runtime.structured.run_structured",
                new=AsyncMock(return_value=llm_result),
            ),
            patch(
                "app.services.trading.market_regime.record_snapshot", new=AsyncMock()
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                new=insert_result,
            ),
        ):
            await run_daily_regime_check(session, trade_date=date(2026, 11, 26))
        return insert_result.call_args.kwargs["structured"]

    async def test_suggest_entry_clamped_to_warn_when_gate_closed(self) -> None:
        structured = await self._run(llm_stance="suggest_entry", entry_allowed=False)
        assert structured["stance"] == "warn"
        assert structured["rationale"].endswith("机械信号门未达（suggest_entry→warn）")
        assert structured["signals"]["entry_allowed"] is False

    async def test_suggest_entry_kept_when_gate_open(self) -> None:
        structured = await self._run(llm_stance="suggest_entry", entry_allowed=True)
        assert structured["stance"] == "suggest_entry"
        assert "机械信号门" not in structured["rationale"]
        assert structured["signals"]["entry_allowed"] is True

    async def test_other_stances_untouched(self) -> None:
        structured = await self._run(llm_stance="maintain", entry_allowed=False)
        assert structured["stance"] == "maintain"
