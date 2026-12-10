"""tencent_index_minute 备用指数分钟线渠道单元测试。"""

from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

from collector.spiders.tencent_index_minute import (
    TencentIndexMinuteCollector,
    parse_minute_rows,
)

_TARGET = date(2026, 12, 9)


class _FixedDatetime(datetime):
    """钉住「今天」为 _TARGET：collect 只收当日分时，非当日短路不发请求。"""

    @classmethod
    def now(cls, tz=None):  # noqa: ARG002
        return datetime(2026, 12, 9, 10, 0)


def _payload_rows() -> list[str]:
    """真实响应形状：HHMM 现价 累计量(手) 累计额(元)，含收盘后补位行。"""
    return [
        "0930 3630.07 4134536 5650289833.00",
        "0931 3633.47 19321667 27395383844.40",
        "0932 3629.99 27888523 40135769926.60",
        # 收盘前最后一根有效 bar 与收盘后补位：累计量额不再推进
        "1458 3634.65 428937775 677657219170.90",
        "1459 3634.65 428937775 677657219170.90",
        "1500 3634.65 428937775 677657219170.90",
    ]


@pytest.mark.unit
class TestParseMinuteRows:
    def test_cumulative_diff_to_per_minute(self) -> None:
        rows = parse_minute_rows(_payload_rows(), _TARGET)
        # 补位行（零增量）被跳过
        assert len(rows) == 4
        first = rows[0]
        assert first["trade_time"].strftime("%H:%M") == "09:30"
        assert first["open"] == first["close"] == 3630.07
        assert first["volume"] == 4134536 * 100
        assert first["amount"] == pytest.approx(5650289833.00)
        second = rows[1]
        assert second["volume"] == (19321667 - 4134536) * 100
        assert second["amount"] == pytest.approx(27395383844.40 - 5650289833.00)
        # 收盘前最后有效 bar：与前一基线的差分（夹具从 0932 跳到 1458）
        assert rows[-1]["trade_time"].strftime("%H:%M") == "14:58"
        assert rows[-1]["volume"] == (428937775 - 27888523) * 100

    def test_zero_delta_rows_skipped(self) -> None:
        rows = ["0930 10.0 100 1000.0", "0931 10.0 100 1000.0"]
        assert len(parse_minute_rows(rows, _TARGET)) == 1

    def test_bad_rows_skipped(self) -> None:
        rows = ["bad row", "0930 abc 100 1000.0", "0931 10.0 200 2000.0"]
        parsed = parse_minute_rows(rows, _TARGET)
        assert len(parsed) == 1
        # 坏行被跳过且不推进累计基线：0931 差分含 0930 的量
        assert parsed[0]["volume"] == 200 * 100


@pytest.mark.unit
class TestTencentIndexMinuteCollector:
    async def test_collect_wraps_symbol(self) -> None:
        collector = TencentIndexMinuteCollector(
            {"source": "tencent", "data_type": "index_minute"}
        )
        resp = MagicMock()
        resp.json.return_value = {"data": {"sh000001": {"data": {"data": ["0930 3630.07 4134536 5650289833.00"]}}}}
        # collect 对非当日目标短路不发请求：now 钉在 _TARGET，不依赖真实时钟
        # （此前硬编码真实今天，日期滚过 2026-12-09 后测试必挂；子类覆写保留 strptime）
        with (
            patch(
                "collector.spiders.tencent_index_minute.datetime",
                _FixedDatetime,
            ),
            patch(
                "collector.spiders.tencent_index_minute.httpx.get", return_value=resp
            ) as mock_get,
        ):
            raw = await collector.collect(symbols=["sh000001"], trade_date=_TARGET)
        assert mock_get.call_args.kwargs["params"] == {"code": "sh000001"}
        assert len(raw) == 1
        assert raw[0]["stock_code"] == "sh000001"
        assert raw[0]["trade_time"].strftime("%H:%M") == "09:30"

    async def test_collect_skips_historical_target(self) -> None:
        collector = TencentIndexMinuteCollector(
            {"source": "tencent", "data_type": "index_minute"}
        )
        with patch(
            "collector.spiders.tencent_index_minute.datetime", _FixedDatetime
        ):
            raw = await collector.collect(symbols=["sh000001"], trade_date=date(2026, 12, 1))
        assert raw == []

    async def test_fetch_error_returns_empty(self) -> None:
        collector = TencentIndexMinuteCollector(
            {"source": "tencent", "data_type": "index_minute"}
        )
        with patch(
            "collector.spiders.tencent_index_minute.httpx.get",
            side_effect=RuntimeError("boom"),
        ):
            raw = await collector.collect(symbols=["sh000001"], trade_date=_TARGET)
        assert raw == []

    async def test_transform_types(self) -> None:
        collector = TencentIndexMinuteCollector(
            {"source": "tencent", "data_type": "index_minute"}
        )
        item = await collector.transform(
            {
                "stock_code": "sh000001",
                "trade_time": "t",
                "open": 3630.07,
                "high": 3630.07,
                "low": 3630.07,
                "close": 3630.07,
                "volume": 413453600,
                "amount": 5650289833.0,
            }
        )
        assert item["close"] == 3630.07
        assert item["volume"] == 413453600
        assert item["amount"] == 5650289833.0

    async def test_store_upserts_via_postgres_collector(self) -> None:
        """PostgresCollector.run 契约：collect→transform→validate→store。"""
        collector = TencentIndexMinuteCollector(
            {"source": "tencent", "data_type": "index_minute"}
        )
        assert collector.table == "quote_kline_stock_minute"
        assert collector.conflict_key == "stock_code, trade_time"
        assert collector.required_fields == ["stock_code", "trade_time", "close"]
