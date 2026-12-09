"""tencent_index_spot 备用指数快照渠道单元测试。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from collector.spiders.tencent_index_spot import (
    TencentIndexSpotCollector,
    parse_tencent_quote_line,
)


def _full_quote_line(symbol: str = "sh000001") -> str:
    """构造完整报价行（38+ 字段，与 qt.gtimg.cn/q=sh000001 真实响应同构）。"""
    parts = ["1"] * 40
    parts[1] = "上证指数"
    parts[2] = "000001"
    parts[3] = "3635.07"      # 现价
    parts[4] = "3639.59"      # 昨收
    parts[5] = "3630.07"      # 今开
    parts[30] = "20261209155427"  # 时间
    parts[31] = "-4.52"       # 涨跌额
    parts[32] = "-0.12"       # 涨跌%
    parts[33] = "3644.24"     # 最高
    parts[34] = "3613.72"     # 最低
    parts[36] = "434697901"   # 成交量(手)
    parts[37] = "68591704"    # 成交额(万)
    return f'v_{symbol}="{"~".join(parts)}";'


@pytest.mark.unit
class TestTencentIndexSpotCollector:
    @staticmethod
    def _collector() -> TencentIndexSpotCollector:
        return TencentIndexSpotCollector(
            {"source": "tencent", "data_type": "index_spot"}
        )

    def test_full_line_parse(self) -> None:
        raw = parse_tencent_quote_line(_full_quote_line())
        assert raw is not None
        assert raw["name"] == "上证指数"
        assert raw["price"] == 3635.07
        assert raw["change"] == "-4.52"
        assert raw["change_pct"] == "-0.12"
        assert raw["quote_time"] is not None

    async def test_collect_matches_requested_symbols(self) -> None:
        collector = self._collector()
        resp = MagicMock()
        resp.text = _full_quote_line()
        with patch(
            "collector.spiders.tencent_index_spot.httpx.get", return_value=resp
        ) as mock_get:
            raw = await collector.collect(symbols=["sh000001"])
        assert "q=sh000001" in mock_get.call_args.args[0]
        assert len(raw) == 1
        assert raw[0]["code"] == "sh000001"

    async def test_transform_units_match_sina(self) -> None:
        collector = self._collector()
        raw = parse_tencent_quote_line(_full_quote_line())
        assert raw is not None
        raw["code"] = "sh000001"
        item = await collector.transform(raw)
        # 手 → 股 / 万 → 元（与新浪 akshare 口径一致）
        assert item["volume"] == 434697901 * 100
        assert item["amount"] == pytest.approx(68591704 * 10000)
        assert item["price"] == 3635.07
        assert item["quote_time"] == "2026-12-09 15:54:27"

    async def test_store_writes_single_redis_key(self) -> None:
        collector = self._collector()
        item = {
            "code": "sh000001",
            "name": "上证指数",
            "price": 3635.07,
            "change": -4.52,
            "change_pct": -0.12,
            "volume": 43469790100,
            "amount": 685917040000.0,
            "quote_time": "",
            "updated_at": "now",
        }
        redis = MagicMock()
        redis.setex = AsyncMock()
        redis.close = AsyncMock()
        with patch("redis.asyncio.from_url", return_value=redis):
            stored = await collector.store([item])
        assert stored == 1
        assert redis.setex.await_count == 1
        call = redis.setex.await_args
        assert call.args[0] == "market:index_spot"
        payload = json.loads(call.args[2])
        assert payload[0]["code"] == "sh000001"
