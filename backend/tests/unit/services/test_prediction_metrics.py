"""预测指标解析与结算规则测试（进化内环规则引擎，方案 #11 §7.1）。

结算为纯规则：DSL 非法 / 指标不支持 / 数据缺失一律落 unverifiable，
宁可不可验证、不虚报命中。
"""

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app.services.trading import prediction_metrics

_ON_DATE = date(2026, 12, 1)


@pytest.mark.unit
class TestEvaluateCriteria:
    @pytest.mark.asyncio
    async def test_unsupported_metric_returns_none(self) -> None:
        session = AsyncMock()
        result = await prediction_metrics.evaluate_criteria(
            session,
            {"metric": "moon_phase", "params": {}, "op": "gte", "value": 1},
            _ON_DATE,
        )
        assert result is None
        session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_invalid_op_returns_none(self) -> None:
        session = AsyncMock()
        result = await prediction_metrics.evaluate_criteria(
            session,
            {"metric": "limit_up_count", "params": {}, "op": "between", "value": 80},
            _ON_DATE,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_non_numeric_value_returns_none(self) -> None:
        session = AsyncMock()
        result = await prediction_metrics.evaluate_criteria(
            session,
            {"metric": "limit_up_count", "params": {}, "op": "gte", "value": "很多"},
            _ON_DATE,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_position_metric_hit_and_miss(self) -> None:
        criteria = {
            "metric": "index_close_vs_ma",
            "params": {"index": "sh000001", "ma": 30},
            "op": "above",
        }
        with (
            patch.object(
                prediction_metrics, "_index_close", AsyncMock(return_value=3500.0)
            ),
            patch.object(
                prediction_metrics, "resolve_metric", AsyncMock(return_value=3450.0)
            ),
        ):
            session = AsyncMock()
            verdict, outcome = await prediction_metrics.evaluate_criteria(
                session, criteria, _ON_DATE
            )
        assert verdict == "hit"
        assert "收盘" in outcome and "MA30" in outcome

        with (
            patch.object(
                prediction_metrics, "_index_close", AsyncMock(return_value=3400.0)
            ),
            patch.object(
                prediction_metrics, "resolve_metric", AsyncMock(return_value=3450.0)
            ),
        ):
            verdict, _ = await prediction_metrics.evaluate_criteria(
                AsyncMock(), criteria, _ON_DATE
            )
        assert verdict == "miss"

    @pytest.mark.asyncio
    async def test_position_metric_below_op(self) -> None:
        criteria = {
            "metric": "index_close_vs_ma",
            "params": {"ma": 10},
            "op": "below",
        }
        with (
            patch.object(
                prediction_metrics, "_index_close", AsyncMock(return_value=3400.0)
            ),
            patch.object(
                prediction_metrics, "resolve_metric", AsyncMock(return_value=3450.0)
            ),
        ):
            verdict, outcome = await prediction_metrics.evaluate_criteria(
                AsyncMock(), criteria, _ON_DATE
            )
        assert verdict == "hit"
        assert "下方" in outcome

    @pytest.mark.asyncio
    async def test_market_amount_abs_hit(self) -> None:
        criteria = {
            "metric": "market_amount_abs",
            "params": {},
            "op": "gte",
            "value": 15000,
        }
        with patch.object(
            prediction_metrics, "resolve_metric", AsyncMock(return_value=16234.5)
        ):
            verdict, outcome = await prediction_metrics.evaluate_criteria(
                AsyncMock(), criteria, _ON_DATE
            )
        assert verdict == "hit"
        assert "亿" in outcome

    @pytest.mark.asyncio
    async def test_unresolvable_metric_returns_none(self) -> None:
        criteria = {"metric": "limit_up_count", "params": {}, "op": "gte", "value": 80}
        with patch.object(
            prediction_metrics, "resolve_metric", AsyncMock(return_value=None)
        ):
            result = await prediction_metrics.evaluate_criteria(
                AsyncMock(), criteria, _ON_DATE
            )
        assert result is None

    @pytest.mark.asyncio
    async def test_bad_index_falls_back_to_default(self) -> None:
        criteria = {
            "metric": "index_close_vs_ma",
            "params": {"index": "no_such_index", "ma": 30},
            "op": "above",
        }
        with (
            patch.object(
                prediction_metrics, "_index_close", AsyncMock(return_value=3500.0)
            ) as mock_close,
            patch.object(
                prediction_metrics, "resolve_metric", AsyncMock(return_value=3450.0)
            ),
        ):
            verdict, _ = await prediction_metrics.evaluate_criteria(
                AsyncMock(), criteria, _ON_DATE
            )
        assert verdict == "hit"
        assert mock_close.await_args.args[2] == "sh000001"


@pytest.mark.unit
class TestResolveMetric:
    @pytest.mark.asyncio
    async def test_unknown_metric_returns_none(self) -> None:
        assert await prediction_metrics.resolve_metric(AsyncMock(), "nope", {}, _ON_DATE) is None

    @pytest.mark.asyncio
    async def test_ma_out_of_range_returns_none(self) -> None:
        session = AsyncMock()
        assert (
            await prediction_metrics.resolve_metric(
                session, "index_close_vs_ma", {"ma": 1}, _ON_DATE
            )
            is None
        )
        assert (
            await prediction_metrics.resolve_metric(
                session, "index_close_vs_ma", {"ma": 999}, _ON_DATE
            )
            is None
        )
        session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_registry_doc_lists_supported_metrics(self) -> None:
        doc = prediction_metrics.registry_doc()
        for metric in prediction_metrics.METRIC_SPECS:
            assert metric in doc
