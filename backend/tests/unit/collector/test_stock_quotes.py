"""stock_quotes 行情源单元测试：腾讯解析 + 新浪兜底分发。"""

from unittest.mock import MagicMock, patch

import pytest

from collector.spiders import stock_quotes
from collector.spiders.stock_quotes import (
    fetch_realtime_quotes,
    fetch_tencent_quotes,
    to_market_symbol,
)


def _tencent_payload(*specs: tuple[str, str, str, str]) -> str:
    """构造腾讯批量响应行：code, name, price, prev_close。"""
    lines = []
    for code, name, price, prev_close in specs:
        symbol = to_market_symbol(code)
        lines.append(f'v_{symbol}="51~{name}~{code}~{price}~{prev_close}~10.10~1~1~1";')
    return "\n".join(lines) + "\n"


@pytest.mark.unit
class TestToMarketSymbol:
    def test_shanghai(self) -> None:
        assert to_market_symbol("600000") == "sh600000"

    def test_shenzhen(self) -> None:
        assert to_market_symbol("002338") == "sz002338"

    def test_chinext(self) -> None:
        assert to_market_symbol("300750") == "sz300750"


@pytest.mark.unit
class TestFetchTencentQuotes:
    def test_parses_single_quote(self) -> None:
        resp = MagicMock()
        resp.text = _tencent_payload(("002338", "新潮能源", "44.85", "40.77"))
        resp.encoding = None
        with patch.object(stock_quotes.httpx, "get", return_value=resp) as mock_get:
            quotes = fetch_tencent_quotes(["002338"])
        assert list(quotes) == ["002338"]
        assert quotes["002338"]["name"] == "新潮能源"
        assert quotes["002338"]["price"] == 44.85
        assert quotes["002338"]["prev_close"] == 40.77
        assert quotes["002338"]["change_pct"] == 10.01
        assert "qt.gtimg.cn/q=sz002338" in mock_get.call_args.args[0]

    def test_parses_multiple_codes(self) -> None:
        resp = MagicMock()
        resp.text = _tencent_payload(
            ("600000", "浦发银行", "10.00", "10.50"),
            ("002338", "新潮能源", "44.85", "40.77"),
        )
        resp.encoding = None
        with patch.object(stock_quotes.httpx, "get", return_value=resp):
            quotes = fetch_tencent_quotes(["600000", "002338"])
        assert set(quotes) == {"600000", "002338"}

    def test_skips_invalid_rows(self) -> None:
        resp = MagicMock()
        resp.text = (
            _tencent_payload(("600000", "浦发银行", "10.00", "10.50"))
            + 'v_sz999999="51~垃圾~999999~0.00~0.00~0~0~0~0";\n'
        )
        resp.encoding = None
        with patch.object(stock_quotes.httpx, "get", return_value=resp):
            quotes = fetch_tencent_quotes(["600000", "999999"])
        assert set(quotes) == {"600000"}

    def test_empty_codes_no_request(self) -> None:
        with patch.object(stock_quotes.httpx, "get") as mock_get:
            assert fetch_tencent_quotes([]) == {}
        mock_get.assert_not_called()


@pytest.mark.unit
class TestFetchRealtimeQuotes:
    def test_tencent_success_no_fallback(self) -> None:
        with (
            patch.object(
                stock_quotes,
                "fetch_tencent_quotes",
                return_value={"002338": {"price": 44.85}},
            ) as mock_tencent,
            patch.object(stock_quotes, "fetch_sina_quotes") as mock_sina,
        ):
            quotes = fetch_realtime_quotes(["002338"])
        assert quotes == {"002338": {"price": 44.85}}
        mock_tencent.assert_called_once_with(["002338"])
        mock_sina.assert_not_called()

    def test_tencent_exception_falls_back_to_sina(self) -> None:
        with (
            patch.object(
                stock_quotes, "fetch_tencent_quotes", side_effect=RuntimeError("boom")
            ),
            patch.object(
                stock_quotes,
                "fetch_sina_quotes",
                return_value={"002338": {"price": 44.80}},
            ) as mock_sina,
        ):
            quotes = fetch_realtime_quotes(["002338"])
        assert quotes == {"002338": {"price": 44.80}}
        mock_sina.assert_called_once_with(["002338"])

    def test_tencent_empty_result_falls_back_to_sina(self) -> None:
        with (
            patch.object(stock_quotes, "fetch_tencent_quotes", return_value={}),
            patch.object(
                stock_quotes,
                "fetch_sina_quotes",
                return_value={"600000": {"price": 10.0}},
            ) as mock_sina,
        ):
            quotes = fetch_realtime_quotes(["600000"])
        assert quotes == {"600000": {"price": 10.0}}
        mock_sina.assert_called_once_with(["600000"])
