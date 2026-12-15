"""P4 锚点数据真实性单测：ifzq qfq 解析、双源兜底、评分补数（新鲜度判定见
test_agent_plan_service.TestPriceAnchors）。"""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.services.backtest.scoring import _score_plans
from app.services.trading.anchor_qfq_fetcher import (
    AnchorQfqUnavailableError,
    fetch_qfq_daily,
    parse_ifzq_bars,
)


def _ifzq_payload(bars: list[list], symbol: str = "sh600000") -> dict:
    return {"code": 0, "data": {symbol: {"qfqday": bars}}}


@pytest.mark.unit
class TestParseIfzqQfq:
    def test_field_order_open_close_high_low(self) -> None:
        """字段序陷阱：bar[1..4] = open, close, high, low（open 后是 close）。"""
        bars = [["2026-12-11", "7.10", "7.25", "7.30", "7.05", "123400", {}]]
        rows = parse_ifzq_bars(_ifzq_payload(bars), "600000")
        assert len(rows) == 1
        row = rows[0]
        assert row["trade_date"] == date(2026, 12, 11)
        assert row["open"] == 7.10
        assert row["close"] == 7.25
        assert row["high"] == 7.30
        assert row["low"] == 7.05
        assert row["volume"] == 123400
        assert row["amount"] is None
        assert row["stock_code"] == "600000"

    def test_day_key_fallback_when_no_qfqday(self) -> None:
        payload = {
            "code": 0,
            "data": {"sh600000": {"day": [["2026-12-11", "7.1", "7.2", "7.3", "7.0", "100"]]}},
        }
        rows = parse_ifzq_bars(payload, "600000")
        assert rows[0]["close"] == 7.2

    def test_sz_symbol_lookup(self) -> None:
        bars = [["2026-12-11", "10.0", "10.1", "10.2", "9.9", "200"]]
        rows = parse_ifzq_bars({"code": 0, "data": {"sz000037": {"qfqday": bars}}}, "000037")
        assert rows[0]["stock_code"] == "000037"

    def test_skips_malformed_bars(self) -> None:
        bars = [
            ["bad-date", "1", "2", "3", "4", "5"],
            ["2026-12-11", "7.1", "7.2", "7.3", "7.0", "100"],
            ["2026-12-12", "7.1", "7.2"],  # 不足 6 字段
        ]
        rows = parse_ifzq_bars(_ifzq_payload(bars), "600000")
        assert [r["trade_date"] for r in rows] == [date(2026, 12, 11)]


@pytest.mark.unit
class TestFetchQfqDaily:
    @staticmethod
    def _mk_response(payload: dict) -> MagicMock:
        response = MagicMock()
        response.json.return_value = payload
        return response

    @pytest.mark.asyncio
    async def test_truncates_to_end_date_and_takes_tail(self) -> None:
        bars = [
            [f"2026-12-{d:02d}", "10.0", "10.2", "10.5", "9.9", "100"]
            for d in range(1, 11)
        ]
        payload = _ifzq_payload(bars)
        with patch(
            "app.services.trading.anchor_qfq_fetcher.requests",
        ) as requests_mock:
            requests_mock.get.return_value = self._mk_response(payload)
            rows = await fetch_qfq_daily(
                "600000", end_date=date(2026, 12, 8), limit=5
            )
        assert [r["trade_date"] for r in rows] == [
            date(2026, 12, 4),
            date(2026, 12, 5),
            date(2026, 12, 6),
            date(2026, 12, 7),
            date(2026, 12, 8),
        ]

    @pytest.mark.asyncio
    async def test_all_rows_in_future_returns_empty_without_raise(self) -> None:
        bars = [["2026-12-11", "10.0", "10.2", "10.5", "9.9", "100"]]
        with patch(
            "app.services.trading.anchor_qfq_fetcher.requests",
        ) as requests_mock:
            requests_mock.get.return_value = self._mk_response(_ifzq_payload(bars))
            rows = await fetch_qfq_daily("600000", end_date=date(2026, 12, 1))
        assert rows == []

    @pytest.mark.asyncio
    async def test_falls_back_to_sina_when_ifzq_fails(self) -> None:
        df = pd.DataFrame(
            [
                {"date": "2026-12-10", "open": 10.0, "high": 10.5, "low": 9.9,
                 "close": 10.2, "volume": 1000, "amount": 10200.0},
                {"date": "2026-12-11", "open": 10.2, "high": 10.6, "low": 10.1,
                 "close": 10.4, "volume": 1100, "amount": 11440.0},
            ]
        )
        with (
            patch(
                "app.services.trading.anchor_qfq_fetcher.requests",
            ) as requests_mock,
            patch("akshare.stock_zh_a_daily", return_value=df) as ak_mock,
        ):
            requests_mock.get.side_effect = RuntimeError("ifzq down")
            rows = await fetch_qfq_daily("600000", end_date=date(2026, 12, 11))
        ak_mock.assert_called_once_with(symbol="sh600000", adjust="qfq")
        assert [r["trade_date"] for r in rows] == [date(2026, 12, 10), date(2026, 12, 11)]
        assert rows[-1]["close"] == 10.4
        assert rows[-1]["amount"] == 11440.0

    @pytest.mark.asyncio
    async def test_raises_when_both_sources_empty(self) -> None:
        with (
            patch(
                "app.services.trading.anchor_qfq_fetcher.requests",
            ) as requests_mock,
            patch("akshare.stock_zh_a_daily", return_value=pd.DataFrame()),
        ):
            requests_mock.get.return_value = self._mk_response({"code": 0, "data": {}})
            with pytest.raises(AnchorQfqUnavailableError):
                await fetch_qfq_daily("600000", end_date=date(2026, 12, 11))


@pytest.mark.unit
class TestScoringQfqBackfill:
    """评分补数：public 缺柱 → 现拉 qfq 评分；停牌日保持 no_bar；cache 去重。"""

    def _plan_row(self, plan_date: str = "2026-10-12", **kw: object) -> dict:
        base = {
            "id": 1,
            "agent_key": "short-line",
            "plan_date": plan_date,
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

    @staticmethod
    def _mk_bt(rows: list[dict]) -> AsyncMock:
        bt = AsyncMock()
        result = MagicMock()
        result.mappings.return_value = rows
        bt.execute = AsyncMock(return_value=result)
        return bt

    @staticmethod
    def _mk_public_no_bar(exec_day: date, count: int = 1) -> AsyncMock:
        public = AsyncMock()
        effects = []
        for _ in range(count):
            day_result = MagicMock()
            day_result.scalar.return_value = exec_day
            bar_result = MagicMock()
            bar_result.first.return_value = None
            effects += [day_result, bar_result]
        public.execute = AsyncMock(side_effect=effects)
        return public

    @pytest.mark.asyncio
    async def test_no_bar_backfilled_from_qfq(self) -> None:
        bt = self._mk_bt([self._plan_row()])
        public = self._mk_public_no_bar(date(2026, 10, 13))
        qfq_rows = [
            {
                "stock_code": "300001",
                "trade_date": date(2026, 10, 13),
                "open": 10.4,
                "high": 10.8,
                "low": 10.2,
                "close": 10.5,
                "volume": 1000,
                "amount": None,
            }
        ]
        with patch(
            "app.services.backtest.scoring.fetch_qfq_daily",
            AsyncMock(return_value=qfq_rows),
        ) as fetch_mock:
            out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        fetch_mock.assert_awaited_once()
        item = out["items"][0]
        assert item["bar_source"] == "qfq_live"
        assert item["actual_ohlc"] == [10.4, 10.8, 10.2, 10.5]
        assert item["entry_touched"] is True
        assert item["approx_entry"] == 10.4  # 开盘在区内，entry=open
        assert "actual" not in item

    @pytest.mark.asyncio
    async def test_suspended_day_still_no_bar(self) -> None:
        """拉到序列但无执行日行（停牌）→ no_bar（停牌本就无法成交）。"""
        bt = self._mk_bt([self._plan_row()])
        public = self._mk_public_no_bar(date(2026, 10, 13))
        qfq_rows = [
            {
                "stock_code": "300001",
                "trade_date": date(2026, 10, 12),
                "open": 10.0,
                "high": 10.5,
                "low": 9.9,
                "close": 10.2,
                "volume": 1000,
                "amount": None,
            }
        ]
        with patch(
            "app.services.backtest.scoring.fetch_qfq_daily",
            AsyncMock(return_value=qfq_rows),
        ):
            out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        assert out["items"][0]["actual"] == "no_bar"
        assert out["no_bar"] == 1

    @pytest.mark.asyncio
    async def test_cache_single_fetch_for_same_code_and_day(self) -> None:
        bt = self._mk_bt([self._plan_row(id=1), self._plan_row(id=2)])
        public = self._mk_public_no_bar(date(2026, 10, 13), count=2)
        qfq_rows = [
            {
                "stock_code": "300001",
                "trade_date": date(2026, 10, 13),
                "open": 10.4,
                "high": 10.8,
                "low": 10.2,
                "close": 10.5,
                "volume": 1000,
                "amount": None,
            }
        ]
        with patch(
            "app.services.backtest.scoring.fetch_qfq_daily",
            AsyncMock(return_value=qfq_rows),
        ) as fetch_mock:
            out = await _score_plans(bt, public, (date(2026, 10, 12), date(2026, 10, 12)))
        fetch_mock.assert_awaited_once()
        assert out["no_bar"] == 0
        assert all(i["bar_source"] == "qfq_live" for i in out["items"])
