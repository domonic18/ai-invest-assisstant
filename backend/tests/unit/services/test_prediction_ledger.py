"""预测台账登记 / 结算 / 每日闭环测试（进化内环，方案 #11 §7.1）。"""

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.trading import prediction_ledger
from app.services.trading.prediction_ledger import (
    MarketInsightItem,
    PredictionCriteria,
    PredictionItem,
    ReviewEvolutionExtraction,
    _prediction_hash,
)

_ON_DATE = date(2026, 12, 1)


def _item(**overrides) -> PredictionItem:
    base = dict(
        category="volume",
        prediction="明日两市成交额超 1.5 万亿",
        verify_window_days=1,
        criteria=PredictionCriteria(
            metric="market_amount_abs", params={}, op="gte", value=15000
        ),
    )
    base.update(overrides)
    return PredictionItem(**base)


def _extraction(**overrides) -> ReviewEvolutionExtraction:
    base = dict(predictions=[_item()], insights=[], no_prediction_reason=None)
    base.update(overrides)
    return ReviewEvolutionExtraction(**base)


def _register_mocks(extraction: ReviewEvolutionExtraction) -> dict:
    """登记链路外部依赖替身：LLM / 日历 / 快照。"""
    return {
        "llm": AsyncMock(return_value=extraction),
        "calendar": AsyncMock(return_value=_ON_DATE + timedelta(days=1)),
        "snapshot": AsyncMock(),
    }


def _register_patches(mocks: dict):
    return (
        patch(
            "app.agent.runtime.structured.run_structured",
            mocks["llm"],
        ),
        patch.object(prediction_ledger, "next_trading_day", mocks["calendar"]),
        patch.object(prediction_ledger, "record_snapshot", mocks["snapshot"]),
    )


class _SpyInsert:
    """捕获待插入行，便于断言 status / criteria 降级逻辑。"""

    def __init__(self, table) -> None:
        self._stmt = prediction_ledger.pg_insert(table)

    def values(self, rows):
        self.rows = rows
        return self._stmt.values(rows)

    def on_conflict_do_nothing(self, **kwargs):
        return self._stmt.on_conflict_do_nothing(**kwargs)


@pytest.mark.unit
class TestPredictionHash:
    def test_stable_for_identical_item(self) -> None:
        assert _prediction_hash(_item()) == _prediction_hash(_item())

    def test_distinct_for_different_prediction(self) -> None:
        assert _prediction_hash(_item()) != _prediction_hash(_item(prediction="明日缩量"))

    def test_criteria_none_differs_from_set(self) -> None:
        assert _prediction_hash(_item(criteria=None)) != _prediction_hash(_item())


@pytest.mark.unit
class TestRegisterPredictions:
    @pytest.mark.asyncio
    async def test_hallucinated_metric_downgrades_to_unverifiable(self) -> None:
        extraction = _extraction(
            predictions=[
                _item(),
                _item(
                    prediction="月亮相位反转",
                    criteria=PredictionCriteria(
                        metric="moon_phase", params={}, op="gte", value=1
                    ),
                ),
            ]
        )
        mocks = _register_mocks(extraction)
        llm_p, cal_p, snap_p = _register_patches(mocks)
        session = AsyncMock()
        session.execute.return_value.rowcount = 2
        spy = _SpyInsert(prediction_ledger.AgentPredictionLedger)
        with (
            llm_p,
            cal_p,
            snap_p,
            patch.object(prediction_ledger, "pg_insert", lambda table: spy),
        ):
            result = await prediction_ledger.register_predictions(
                session, trade_date=_ON_DATE, contents={"market": "复盘文本"}
            )

        statuses = {row["prediction"]: row["status"] for row in spy.rows}
        assert statuses["明日两市成交额超 1.5 万亿"] == "open"
        assert statuses["月亮相位反转"] == "unverifiable"
        assert spy.rows[0]["criteria"]["metric"] == "market_amount_abs"
        assert spy.rows[1]["criteria"] is None
        assert spy.rows[0]["verify_date"] == date(2026, 12, 2)
        assert result == {"predictions": 2, "inserted": 2, "insights": 0}
        mocks["snapshot"].assert_awaited_once()
        assert mocks["snapshot"].await_args.kwargs["scene"] == "prediction-extract"
        session.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_insights_sedimented(self) -> None:
        extraction = _extraction(
            predictions=[],
            insights=[
                {
                    "title": "政策驱动放量反弹次日分化",
                    "body": "放量反弹次日大概率分化，缩量则延续",
                }
            ],
        )
        mocks = _register_mocks(extraction)
        llm_p, cal_p, snap_p = _register_patches(mocks)
        session = AsyncMock()
        with (
            llm_p,
            cal_p,
            snap_p,
            patch(
                "app.services.trading.agent_memory_service.sediment_market_insights",
                AsyncMock(return_value=1),
            ) as sediment,
        ):
            result = await prediction_ledger.register_predictions(
                session, trade_date=_ON_DATE, contents={"market": "复盘文本"}
            )
        sediment.assert_awaited_once()
        assert result["insights"] == 1
        assert result["predictions"] == 0

    @pytest.mark.asyncio
    async def test_unknown_window_coerced_to_one(self) -> None:
        extraction = _extraction(predictions=[_item(verify_window_days=7)])
        mocks = _register_mocks(extraction)
        llm_p, cal_p, snap_p = _register_patches(mocks)
        session = AsyncMock()
        session.execute.return_value.rowcount = 1
        spy = _SpyInsert(prediction_ledger.AgentPredictionLedger)
        with (
            llm_p,
            cal_p,
            snap_p,
            patch.object(prediction_ledger, "pg_insert", lambda table: spy),
        ):
            await prediction_ledger.register_predictions(
                session, trade_date=_ON_DATE, contents={"market": "复盘文本"}
            )
        assert spy.rows[0]["verify_window_days"] == 1
        assert mocks["calendar"].await_count == 1


@pytest.mark.unit
class TestSettleDuePredictions:
    @staticmethod
    def _session_with_rows(rows) -> AsyncMock:
        session = AsyncMock()
        executed = MagicMock()
        executed.scalars.return_value.all.return_value = rows
        session.execute = AsyncMock(return_value=executed)
        return session

    @pytest.mark.asyncio
    async def test_hit_settles_row(self) -> None:
        row = SimpleNamespace(
            criteria={"metric": "market_amount_abs", "params": {}, "op": "gte", "value": 15000},
            verify_date=_ON_DATE,
            status="open",
            verdict=None,
            actual_outcome=None,
            settled_at=None,
        )
        session = self._session_with_rows([row])
        with patch.object(
            prediction_ledger.prediction_metrics,
            "evaluate_criteria",
            AsyncMock(return_value=("hit", "实际 1.62 万亿，达标")),
        ):
            stats = await prediction_ledger.settle_due_predictions(
                session, settle_date=_ON_DATE
            )
        assert stats == {"due": 1, "hit": 1, "miss": 0, "unverifiable": 0}
        assert row.status == "settled"
        assert row.verdict == "hit"
        assert isinstance(row.settled_at, datetime)
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unresolvable_criteria_lands_unverifiable(self) -> None:
        row = SimpleNamespace(
            criteria=None,
            verify_date=_ON_DATE,
            status="open",
            verdict=None,
            actual_outcome=None,
            settled_at=None,
        )
        session = self._session_with_rows([row])
        with patch.object(
            prediction_ledger.prediction_metrics,
            "evaluate_criteria",
            AsyncMock(),
        ) as evaluate:
            stats = await prediction_ledger.settle_due_predictions(
                session, settle_date=_ON_DATE
            )
        evaluate.assert_not_awaited()
        assert stats["unverifiable"] == 1
        assert row.status == "unverifiable"
        assert row.verdict is None
        assert "不计入命中率" in row.actual_outcome

    @pytest.mark.asyncio
    async def test_no_due_rows_skips_commit(self) -> None:
        session = self._session_with_rows([])
        stats = await prediction_ledger.settle_due_predictions(
            session, settle_date=_ON_DATE
        )
        assert stats["due"] == 0
        session.commit.assert_not_awaited()


@pytest.mark.unit
class TestRunDailyLoop:
    @pytest.mark.asyncio
    async def test_fail_soft_records_error_keys(self) -> None:
        with (
            patch.object(
                prediction_ledger,
                "settle_due_predictions",
                AsyncMock(side_effect=RuntimeError("结算库断连")),
            ),
            patch.object(
                prediction_ledger,
                "register_predictions",
                AsyncMock(side_effect=RuntimeError("LLM 超时")),
            ),
        ):
            result = await prediction_ledger.run_daily_loop(
                AsyncMock(), trade_date=_ON_DATE, contents={"market": "文本"}
            )
        assert result["settle"] is None
        assert "RuntimeError: 结算库断连" in result["settle_error"]
        assert result["register"] is None
        assert "RuntimeError: LLM 超时" in result["register_error"]

    @pytest.mark.asyncio
    async def test_happy_path_returns_stats(self) -> None:
        with (
            patch.object(
                prediction_ledger,
                "settle_due_predictions",
                AsyncMock(return_value={"due": 1, "hit": 1, "miss": 0, "unverifiable": 0}),
            ),
            patch.object(
                prediction_ledger,
                "register_predictions",
                AsyncMock(return_value={"predictions": 2, "inserted": 2, "insights": 1}),
            ),
        ):
            result = await prediction_ledger.run_daily_loop(
                AsyncMock(), trade_date=_ON_DATE, contents={"market": "文本"}
            )
        assert result["settle"]["hit"] == 1
        assert result["register"]["inserted"] == 2
        assert "settle_error" not in result
        assert "register_error" not in result


@pytest.mark.unit
class TestHitRateByCategory:
    @pytest.mark.asyncio
    async def test_groups_by_category_and_verdict(self) -> None:
        session = AsyncMock()
        executed = MagicMock()
        executed.all.return_value = [
            ("volume", "hit"),
            ("volume", "miss"),
            ("volume", "hit"),
            ("breadth", "partial"),
        ]
        session.execute = AsyncMock(return_value=executed)
        summary = await prediction_ledger.hit_rate_by_category(session)
        assert summary == {
            "volume": {"hit": 2, "miss": 1, "partial": 0},
            "breadth": {"hit": 0, "miss": 0, "partial": 1},
        }


def _link_session(ledger_rows: list[tuple[int, str]]) -> AsyncMock:
    """登记链路会话替身：第 1 次 execute = 插入，第 2 次 = 按 hash 回查台账 id。"""
    session = AsyncMock()
    inserted = MagicMock()
    inserted.rowcount = len(ledger_rows)
    selected = MagicMock()
    selected.all.return_value = ledger_rows
    session.execute = AsyncMock(side_effect=[inserted, selected])
    return session


def _insight(**overrides) -> dict:
    base = {"title": "政策驱动放量反弹次日分化", "body": "放量反弹次日大概率分化"}
    base.update(overrides)
    return base


async def _register_with_insights(session, extraction, sediment) -> None:
    mocks = _register_mocks(extraction)
    llm_p, cal_p, snap_p = _register_patches(mocks)
    spy = _SpyInsert(prediction_ledger.AgentPredictionLedger)
    with (
        llm_p,
        cal_p,
        snap_p,
        patch.object(prediction_ledger, "pg_insert", lambda table: spy),
        patch(
            "app.services.trading.agent_memory_service.sediment_market_insights",
            sediment,
        ),
    ):
        await prediction_ledger.register_predictions(
            session, trade_date=_ON_DATE, contents={"market": "复盘文本"}
        )


@pytest.mark.unit
class TestInsightSupportingPredictions:
    def test_defaults_to_empty(self) -> None:
        assert MarketInsightItem(title="t", body="b").supporting_predictions == []

    def test_non_int_elements_dropped(self) -> None:
        item = MarketInsightItem(
            title="t", body="b", supporting_predictions=["0", 1.5, None, True, 2]
        )
        assert item.supporting_predictions == [2]

    def test_non_list_becomes_empty(self) -> None:
        item = MarketInsightItem(title="t", body="b", supporting_predictions="0")
        assert item.supporting_predictions == []

    @pytest.mark.asyncio
    async def test_indices_resolved_to_ledger_ids(self) -> None:
        first, second = _item(), _item(prediction="次日上涨家数超 3000")
        sediment = AsyncMock(return_value=1)
        await _register_with_insights(
            _link_session(
                [(101, _prediction_hash(first)), (102, _prediction_hash(second))]
            ),
            _extraction(
                predictions=[first, second],
                insights=[_insight(supporting_predictions=[0, 1])],
            ),
            sediment,
        )
        payload = sediment.await_args.kwargs["insights"][0]
        assert payload["prediction_ids"] == [101, 102]

    @pytest.mark.asyncio
    async def test_out_of_range_and_negative_dropped(self) -> None:
        first = _item()
        sediment = AsyncMock(return_value=1)
        await _register_with_insights(
            _link_session([(101, _prediction_hash(first))]),
            _extraction(
                predictions=[first],
                insights=[_insight(supporting_predictions=[0, 3, -1])],
            ),
            sediment,
        )
        assert sediment.await_args.kwargs["insights"][0]["prediction_ids"] == [101]

    @pytest.mark.asyncio
    async def test_unknown_hash_dropped(self) -> None:
        first, second = _item(), _item(prediction="次日上涨家数超 3000")
        sediment = AsyncMock(return_value=1)
        await _register_with_insights(
            _link_session([(101, _prediction_hash(first))]),
            _extraction(
                predictions=[first, second],
                insights=[_insight(supporting_predictions=[0, 1])],
            ),
            sediment,
        )
        assert sediment.await_args.kwargs["insights"][0]["prediction_ids"] == [101]

    @pytest.mark.asyncio
    async def test_duplicate_indices_deduped(self) -> None:
        first = _item()
        sediment = AsyncMock(return_value=1)
        await _register_with_insights(
            _link_session([(101, _prediction_hash(first))]),
            _extraction(
                predictions=[first], insights=[_insight(supporting_predictions=[0, 0])]
            ),
            sediment,
        )
        assert sediment.await_args.kwargs["insights"][0]["prediction_ids"] == [101]

    @pytest.mark.asyncio
    async def test_no_citation_skips_lookup(self) -> None:
        first = _item()
        session = _link_session([])
        sediment = AsyncMock(return_value=1)
        await _register_with_insights(
            session,
            _extraction(predictions=[first], insights=[_insight()]),
            sediment,
        )
        assert sediment.await_args.kwargs["insights"][0]["prediction_ids"] == []
        assert session.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_no_predictions_skips_lookup(self) -> None:
        session = AsyncMock()
        sediment = AsyncMock(return_value=1)
        await _register_with_insights(
            session,
            _extraction(
                predictions=[], insights=[_insight(supporting_predictions=[0])]
            ),
            sediment,
        )
        assert sediment.await_args.kwargs["insights"][0]["prediction_ids"] == []
        session.execute.assert_not_awaited()
