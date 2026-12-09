"""tencent_quote 备用行情渠道单元测试。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from collector.spiders.tencent_quote import (
    TencentQuoteCollector,
    parse_tencent_quote_line,
)

# 真实响应形状（2026-12-09 sz002338 收盘后抓包，字段经 ~ 分隔）
_LINE = (
    'v_sz002338="51~奥普光电~002338~44.85~40.77~44.19~90043~14582~75461~'
    '44.85~14795~44.84~4067~44.83~46~44.82~5~44.81~2~0.00~0~0.00~0~0.00~0~'
    '0.00~0~0.00~0~~20261209155709~4.08~10.01~44.85~44.17~44.85/90043/402887278~'
    '90043~40289~3.75~79.71~4.66~72.58~0.00~0~40.16~44.20~6.88~--;";'
)


@pytest.mark.unit
class TestParseTencentQuoteLine:
    def test_parses_real_payload(self) -> None:
        raw = parse_tencent_quote_line(_LINE)
        assert raw is not None
        assert raw["name"] == "奥普光电"
        assert raw["price"] == 44.85
        assert raw["prev_close"] == 40.77
        assert raw["change_pct"] == "10.01"
        # 手 → 股 / 万 → 元
        assert raw["volume"] == pytest.approx(90043 * 100)
        assert raw["amount"] == pytest.approx(40289 * 10000)
        assert raw["quote_time"] is not None

    def test_bad_line_returns_none(self) -> None:
        assert parse_tencent_quote_line("") is None
        assert parse_tencent_quote_line("v_sz000001=\"1~太短\";") is None
        assert (
            parse_tencent_quote_line(
                'v_sz000001="51~垃圾~000001~0.00~0.00~"'
            )
            is None
        )

    def test_non_numeric_price_returns_none(self) -> None:
        line = 'v_sz000001="51~x~000001~abc~1.00' + "~0" * 33 + '";'
        assert parse_tencent_quote_line(line) is None


@pytest.mark.unit
class TestTencentQuoteCollector:
    @staticmethod
    def _collector() -> TencentQuoteCollector:
        return TencentQuoteCollector({"source": "tencent", "data_type": "quote"})

    async def test_collect_filters_symbols(self) -> None:
        collector = self._collector()
        resp = MagicMock()
        resp.text = _LINE
        with (
            patch("collector.spiders.tencent_quote.httpx.get", return_value=resp),
            patch(
                "collector.spiders.tencent_quote.clean_stock_code",
                side_effect=lambda v: v,
            ),
        ):
            raw = await collector.collect(symbols=["002338"])
        assert len(raw) == 1
        assert raw[0]["stock_code"] == "002338"
        assert raw[0]["name"] == "奥普光电"

    async def test_transform_and_store_redis_keys(self) -> None:
        collector = self._collector()
        raw = {
            "stock_code": "002338",
            "name": "奥普光电",
            "price": 44.85,
            "prev_close": 40.77,
            "open": "44.19",
            "high": "44.85",
            "low": "44.17",
            "bid": "44.85",
            "ask": "0.00",
            "change": "4.08",
            "change_pct": "10.01",
            "volume": 9004300.0,
            "amount": 402890000.0,
            "quote_time": None,
        }
        item = await collector.transform(raw)
        assert item["price"] == 44.85
        assert item["volume"] == 9004300.0
        assert item["amount"] == 402890000.0
        assert item["timestamp"] == ""
        assert item["updated_at"]

        redis = MagicMock()
        redis.setex = AsyncMock()
        redis.close = AsyncMock()
        with patch("redis.asyncio.from_url", return_value=redis) as mock_from_url:
            stored = await collector.store([item])
        assert stored == 1
        mock_from_url.assert_called_once()
        assert redis.setex.await_count == 2
        keys = [call.args[0] for call in redis.setex.await_args_list]
        assert keys == ["quote:002338", "quote:eod:002338"]
        payload = json.loads(redis.setex.await_args_list[0].args[2])
        assert payload["price"] == 44.85

    async def test_validate_rejects_bad_price(self) -> None:
        collector = self._collector()
        assert await collector.validate({"stock_code": "002338", "price": 44.85})
        assert not await collector.validate({"stock_code": "002338", "price": 0})
        assert not await collector.validate({"stock_code": None, "price": 10})
