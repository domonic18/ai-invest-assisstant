"""K 线家族 spider 契约测试（transform/validate/store 与数据口径守卫）。"""


import contextlib
import datetime
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from collector.spiders.eastmoney_a50_kline import EastmoneyA50KlineCollector
from collector.spiders.sina_a50_kline import SinaA50KlineCollector
from collector.spiders.sina_etf_kline import SinaEtfKlineCollector
from collector.spiders.sina_index_kline import SinaIndexKlineCollector
from collector.spiders.sina_kline import SinaKlineCollector, _fetch_watchlist_codes


@pytest.mark.unit
class TestSinaKlineCollector:
    @pytest.mark.asyncio
    async def test_transform_and_validate(self) -> None:
        collector = SinaKlineCollector({"source": "sina", "data_type": "quote_kline_stock_daily"})
        raw = {
            "stock_code": "000001",
            "trade_date": "2024-01-02",
            "open": 10.5,
            "high": 11.0,
            "low": 10.2,
            "close": 10.8,
            "volume": 100000,
            "amount": 1080000.0,
            "amplitude": None,
            "change_pct": None,
            "turnover_rate": 0.52,
        }
        item = await collector.transform(raw)
        assert item["close"] == 10.8
        assert item["volume"] == 100000
        assert await collector.validate(item) is True

    @pytest.mark.asyncio
    async def test_collect_normalizes_turnover_ratio_to_percent(self) -> None:
        collector = SinaKlineCollector(
            {"source": "sina", "data_type": "quote_kline_stock_daily"}
        )
        mock_df = pd.DataFrame(
            [
                {
                    "date": "2026-09-14",
                    "open": 10.5,
                    "high": 11.0,
                    "low": 10.2,
                    "close": 10.8,
                    "volume": 27233830,
                    "amount": 2.9e8,
                    "turnover": 0.147,
                },
                {"date": "2026-09-15", "close": 11.0, "turnover": None},
            ]
        )
        with patch("akshare.stock_zh_a_daily", return_value=mock_df):
            raw = await collector.collect(symbols=["000037"])

        assert raw[0]["turnover_rate"] == 14.7
        assert raw[1]["turnover_rate"] is None
        assert collector.update_columns is not None
        assert "turnover_rate" in collector.update_columns

    @pytest.mark.asyncio
    async def test_to_sina_symbol_routes_bj_codes(self) -> None:
        """北交所代码走 bj 前缀（新浪接口支持 bj920xxx），不再误挂 sz。"""
        assert SinaKlineCollector._to_sina_symbol("600519") == "sh600519"
        assert SinaKlineCollector._to_sina_symbol("000037") == "sz000037"
        assert SinaKlineCollector._to_sina_symbol("300142") == "sz300142"
        assert SinaKlineCollector._to_sina_symbol("920207") == "bj920207"
        assert SinaKlineCollector._to_sina_symbol("830799") == "bj830799"

    @pytest.mark.asyncio
    async def test_is_a_share_rejects_hk_codes(self) -> None:
        """港股 5 位码不是 A 股（自选股可含港股，采集前须过滤）。"""
        assert SinaKlineCollector._is_a_share("000037") is True
        assert SinaKlineCollector._is_a_share("sh600519") is True
        assert SinaKlineCollector._is_a_share("920207") is True
        assert SinaKlineCollector._is_a_share("00700") is False
        assert SinaKlineCollector._is_a_share("09988") is False

    @pytest.mark.asyncio
    async def test_collect_skips_non_a_share_symbols(self) -> None:
        """含港股的自选股清单不再让整轮采集崩掉：跳过港股、仅采 A 股。"""
        collector = SinaKlineCollector(
            {"source": "sina", "data_type": "quote_kline_stock_daily"}
        )
        mock_df = pd.DataFrame(
            [
                {
                    "date": "2026-10-23",
                    "open": 10.5,
                    "high": 11.0,
                    "low": 10.2,
                    "close": 10.8,
                    "volume": 27233830,
                }
            ]
        )
        with patch("akshare.stock_zh_a_daily", return_value=mock_df) as mock_fetch:
            raw = await collector.collect(symbols=["00700", "09988", "000037"])

        mock_fetch.assert_called_once_with(symbol="sz000037")
        assert [item["stock_code"] for item in raw] == ["000037"]

    @pytest.mark.asyncio
    async def test_collect_isolates_single_symbol_failure(self) -> None:
        """单票源端异常（退市/解码错）只跳过该票，不废整批采集。"""
        collector = SinaKlineCollector(
            {"source": "sina", "data_type": "quote_kline_stock_daily"}
        )
        mock_df = pd.DataFrame(
            [
                {
                    "date": "2026-10-23",
                    "open": 10.5,
                    "high": 11.0,
                    "low": 10.2,
                    "close": 10.8,
                    "volume": 27233830,
                }
            ]
        )

        def fake_fetch(symbol: str) -> pd.DataFrame:
            if symbol == "sz000037":
                raise ValueError("No value to decode")
            return mock_df

        with patch("akshare.stock_zh_a_daily", side_effect=fake_fetch):
            raw = await collector.collect(symbols=["000037", "600519"])

        assert [item["stock_code"] for item in raw] == ["600519"]

    @pytest.mark.asyncio
    async def test_minute_period_update_columns_exclude_daily_only_fields(self) -> None:
        collector = SinaKlineCollector(
            {"source": "sina", "data_type": "quote_kline_stock_minute", "period": "minute"}
        )
        assert collector.update_columns == ["open", "high", "low", "close", "volume", "amount"]
        assert collector.table == "quote_kline_stock_minute"

    @pytest.mark.asyncio
    async def test_fetch_watchlist_codes_dedup_sorted(self) -> None:
        result = MagicMock(all=MagicMock(return_value=[("000001",), ("600519",)]))
        session = AsyncMock()
        session.execute = AsyncMock(return_value=result)

        @contextlib.asynccontextmanager
        async def _cm():
            yield session

        def _fake_session_maker(*_args: object, **_kwargs: object):
            return lambda: _cm()

        with patch(
            "collector.spiders.sina_kline.async_sessionmaker", _fake_session_maker
        ):
            codes = await _fetch_watchlist_codes()

        assert codes == ["000001", "600519"]

    @pytest.mark.asyncio
    async def test_collect_defaults_to_kline_universe(self) -> None:
        """缺省采集集 = 日 K 采集宇宙（自选 ∪ Agent 生效标的），非仅自选股。"""
        collector = SinaKlineCollector(
            {"source": "sina", "data_type": "quote_kline_stock_daily"}
        )
        mock_df = pd.DataFrame(
            [
                {
                    "date": "2026-10-23",
                    "open": 10.5,
                    "high": 11.0,
                    "low": 10.2,
                    "close": 10.8,
                    "volume": 27233830,
                }
            ]
        )
        with (
            patch(
                "collector.spiders.sina_kline.fetch_kline_universe_codes",
                AsyncMock(return_value=["002837"]),
            ) as universe_mock,
            patch("akshare.stock_zh_a_daily", return_value=mock_df) as mock_fetch,
        ):
            raw = await collector.collect()

        universe_mock.assert_awaited_once()
        mock_fetch.assert_called_once_with(symbol="sz002837")
        assert [item["stock_code"] for item in raw] == ["002837"]


@pytest.mark.unit
class TestSinaIndexKlineCollector:
    @pytest.mark.asyncio
    async def test_collect_defaults_to_index_codes(self) -> None:
        from app.core.constants import INDEX_KLINE_CODES

        collector = SinaIndexKlineCollector(
            {"source": "sina", "data_type": "index_kline"}
        )
        mock_df = pd.DataFrame(
            [
                {
                    "date": "2024-01-02",
                    "open": 2900.0,
                    "high": 2950.0,
                    "low": 2890.0,
                    "close": 2940.0,
                    "volume": 300000000,
                }
            ]
        )
        with (
            patch(
                "akshare.stock_zh_index_daily", return_value=mock_df
            ) as mock_fetch,
            patch(
                "collector.spiders.sina_index_kline.fetch_tracked_extra_codes",
                AsyncMock(return_value=[]),
            ),
        ):
            raw = await collector.collect()

        assert mock_fetch.call_count == len(INDEX_KLINE_CODES)
        assert {item["stock_code"] for item in raw} == set(INDEX_KLINE_CODES)
        item = await collector.transform(raw[0])
        assert item["close"] == 2940.0
        assert item["amount"] is None
        assert item["turnover_rate"] is None
        assert await collector.validate(item) is True

    @pytest.mark.asyncio
    async def test_collect_empty_returns_empty(self) -> None:
        collector = SinaIndexKlineCollector(
            {"source": "sina", "data_type": "index_kline"}
        )
        with patch("akshare.stock_zh_index_daily", return_value=pd.DataFrame()):
            assert await collector.collect(symbols=["sh000001"]) == []


@pytest.mark.unit
class TestSinaEtfKlineCollector:
    @pytest.mark.asyncio
    async def test_collect_maps_etf_daily_rows(self) -> None:
        collector = SinaEtfKlineCollector({"source": "sina", "data_type": "etf-kline"})
        mock_df = pd.DataFrame(
            [
                {
                    "date": "2026-07-20",
                    "open": 4.63,
                    "high": 4.685,
                    "low": 4.577,
                    "close": 4.65,
                    "volume": 4010453802,
                    "amount": 18562451759.0,
                }
            ]
        )
        with (
            patch(
                "akshare.fund_etf_hist_sina", return_value=mock_df
            ) as mock_fetch,
            patch(
                "collector.spiders.sina_etf_kline.fetch_tracked_extra_codes",
                AsyncMock(return_value=[]),
            ),
        ):
            raw = await collector.collect()

        mock_fetch.assert_called_once_with(symbol="sh510300")
        assert raw[0]["stock_code"] == "sh510300"
        assert raw[0]["trade_date"] == "2026-07-20"
        item = await collector.transform(raw[0])
        assert item["close"] == 4.65
        assert item["amount"] == 18562451759.0
        assert await collector.validate(item) is True

    @pytest.mark.asyncio
    async def test_collect_empty_returns_empty(self) -> None:
        collector = SinaEtfKlineCollector({"source": "sina", "data_type": "etf-kline"})
        with (
            patch("akshare.fund_etf_hist_sina", return_value=pd.DataFrame()),
            patch(
                "collector.spiders.sina_etf_kline.fetch_tracked_extra_codes",
                AsyncMock(return_value=[]),
            ),
        ):
            assert await collector.collect() == []


@pytest.mark.unit
class TestEastmoneyA50KlineCollector:
    @pytest.mark.asyncio
    async def test_collect_parses_kline_csv(self) -> None:
        collector = EastmoneyA50KlineCollector(
            {"source": "eastmoney", "data_type": "a50-kline"}
        )
        response = MagicMock()
        response.json.return_value = {
            "data": {
                "klines": [
                    "2026-07-20,14827.0,14846.0,14860.0,14795.0,43201",
                    "bad,row",
                ]
            }
        }
        with patch(
            "collector.spiders.eastmoney_a50_kline.eastmoney_get",
            return_value=response,
        ):
            raw = await collector.collect()

        assert len(raw) == 1
        assert raw[0] == {
            "stock_code": "CN00Y",
            "trade_date": datetime.date(2026, 7, 20),
            "open": "14827.0",
            "close": "14846.0",
            "high": "14860.0",
            "low": "14795.0",
            "volume": "43201",
            "amount": None,
        }
        item = await collector.transform(raw[0])
        assert item["close"] == 14846.0
        assert await collector.validate(item) is True

    @pytest.mark.asyncio
    async def test_collect_empty_data_returns_empty(self) -> None:
        collector = EastmoneyA50KlineCollector(
            {"source": "eastmoney", "data_type": "a50-kline"}
        )
        response = MagicMock()
        response.json.return_value = {"data": None}
        with patch(
            "collector.spiders.eastmoney_a50_kline.eastmoney_get",
            return_value=response,
        ):
            assert await collector.collect() == []


@pytest.mark.unit
class TestSinaA50KlineCollector:
    @staticmethod
    def _mock_httpx(payload: object) -> MagicMock:
        response = MagicMock()
        response.text = f"var _=({json.dumps(payload)});"
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(return_value=response)
        fake_httpx = MagicMock()
        fake_httpx.AsyncClient = MagicMock(return_value=client)
        return fake_httpx

    @pytest.mark.asyncio
    async def test_collect_parses_jsonp_daily_kline(self) -> None:
        collector = SinaA50KlineCollector(
            {"source": "sina", "data_type": "a50-kline"}
        )
        payload = {
            "data": [
                {
                    "date": "2026-07-20",
                    "open": "14827.0",
                    "close": "14846.0",
                    "high": "14860.0",
                    "low": "14795.0",
                    "volume": "43201",
                },
                {"date": "bad", "open": None},
            ]
        }
        with patch(
            "collector.spiders.sina_a50_kline.httpx", self._mock_httpx(payload)
        ):
            raw = await collector.collect()

        assert len(raw) == 1
        assert raw[0] == {
            "stock_code": "CN00Y",
            "trade_date": datetime.date(2026, 7, 20),
            "open": "14827.0",
            "close": "14846.0",
            "high": "14860.0",
            "low": "14795.0",
            "volume": "43201",
            "amount": None,
        }
        item = await collector.transform(raw[0])
        assert item["close"] == 14846.0
        assert await collector.validate(item) is True

    @pytest.mark.asyncio
    async def test_collect_accepts_plain_list_payload(self) -> None:
        collector = SinaA50KlineCollector(
            {"source": "sina", "data_type": "a50-kline"}
        )
        payload = [
            {"date": "2026-07-20", "close": "14846.0"},
        ]
        with patch(
            "collector.spiders.sina_a50_kline.httpx", self._mock_httpx(payload)
        ):
            raw = await collector.collect()

        assert len(raw) == 1
        assert raw[0]["stock_code"] == "CN00Y"
        assert raw[0]["amount"] is None

    @pytest.mark.asyncio
    async def test_collect_empty_returns_empty(self) -> None:
        collector = SinaA50KlineCollector(
            {"source": "sina", "data_type": "a50-kline"}
        )
        with patch("collector.spiders.sina_a50_kline.httpx", self._mock_httpx([])):
            assert await collector.collect() == []

    @pytest.mark.asyncio
    async def test_collect_non_jsonp_raises(self) -> None:
        collector = SinaA50KlineCollector(
            {"source": "sina", "data_type": "a50-kline"}
        )
        response = MagicMock()
        response.text = "<html>blocked</html>"
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        client.get = AsyncMock(return_value=response)
        fake_httpx = MagicMock()
        fake_httpx.AsyncClient = MagicMock(return_value=client)
        with patch("collector.spiders.sina_a50_kline.httpx", fake_httpx):
            with pytest.raises(ValueError, match="JSONP"):
                await collector.collect()
