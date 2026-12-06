"""市场进化查询端点契约测试（/market/regime、/market/predictions：camelCase wire / 降级 / 分页校验）。"""

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

_ANCHOR = date(2026, 12, 4)

_REGIME_OVERVIEW = {
    "anchor_date": _ANCHOR,
    "current": {
        "id": 3,
        "phase": "range_bottom",
        "phase_label": "底部区间震荡",
        "started_at": date(2026, 11, 28),
        "status": "active",
        "confidence": 0.65,
        "evidence": {"items": ["放量突破"], "falsify_evidence": None},
        "transfer_conditions": {"conditions": ["跌破区间下沿"]},
        "duration_days": 6,
    },
    "history": [
        {
            "id": 2,
            "phase": "bull_trend",
            "phase_label": "趋势上行",
            "started_at": date(2026, 10, 12),
            "status": "superseded",
            "confidence": 0.7,
            "evidence": None,
            "transfer_conditions": None,
            "duration_days": 53,
        }
    ],
    "daily_check": {
        "trade_date": _ANCHOR,
        "stance": "maintain",
        "rationale": "量能维持，阶段仍成立",
        "triggered_condition": None,
    },
}

_LEDGER_ROW = type(
    "Row",
    (object,),
    {
        "id": 9,
        "trade_date": date(2026, 12, 3),
        "category": "volume",
        "prediction": "明日两市放量至 1.6 万亿以上",
        "verify_date": date(2026, 12, 4),
        "status": "settled",
        "verdict": "hit",
        "actual_outcome": "量能 1.68 万亿",
    },
)()


@pytest.mark.unit
class TestMarketRegimeEndpoint:
    def test_returns_overview_with_camel_wire(self, client) -> None:
        with (
            patch(
                "app.api.v1.market.trade_calendar_service.resolve_latest_trade_date",
                AsyncMock(return_value=_ANCHOR),
            ),
            patch(
                "app.api.v1.market.market_regime.regime_overview",
                AsyncMock(return_value=dict(_REGIME_OVERVIEW)),
            ),
        ):
            response = client.get("/api/v1/market/regime")

        assert response.status_code == 200
        body = response.json()
        assert body["anchorDate"] == _ANCHOR.isoformat()
        assert body["current"]["phaseLabel"] == "底部区间震荡"
        assert body["current"]["durationDays"] == 6
        assert body["current"]["transferConditions"] == {"conditions": ["跌破区间下沿"]}
        assert body["history"][0]["status"] == "superseded"
        assert body["dailyCheck"]["stance"] == "maintain"

    def test_degrades_when_no_regime(self, client) -> None:
        with (
            patch(
                "app.api.v1.market.trade_calendar_service.resolve_latest_trade_date",
                AsyncMock(return_value=_ANCHOR),
            ),
            patch(
                "app.api.v1.market.market_regime.regime_overview",
                AsyncMock(
                    return_value={
                        "anchor_date": _ANCHOR,
                        "current": None,
                        "history": [],
                        "daily_check": None,
                    }
                ),
            ),
        ):
            response = client.get("/api/v1/market/regime")

        assert response.status_code == 200
        body = response.json()
        assert body["current"] is None
        assert body["history"] == []
        assert body["dailyCheck"] is None


@pytest.mark.unit
class TestPredictionLedgerEndpoint:
    def test_returns_items_total_and_hit_summary(self, client) -> None:
        with (
            patch(
                "app.api.v1.market.prediction_ledger.list_ledger",
                AsyncMock(return_value=[_LEDGER_ROW]),
            ) as list_mock,
            patch(
                "app.api.v1.market.prediction_ledger.count_ledger",
                AsyncMock(return_value=1),
            ),
            patch(
                "app.api.v1.market.prediction_ledger.hit_rate_by_category",
                AsyncMock(return_value={"volume": {"hit": 3, "miss": 1, "partial": 0}}),
            ),
        ):
            response = client.get("/api/v1/market/predictions?limit=20&offset=0")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["hitRateSummary"]["volume"]["hit"] == 3
        item = body["items"][0]
        assert item["verifyDate"] == "2026-12-04"
        assert item["actualOutcome"] == "量能 1.68 万亿"
        assert list_mock.await_args.kwargs["limit"] == 20

    def test_empty_ledger_degrades(self, client) -> None:
        with (
            patch(
                "app.api.v1.market.prediction_ledger.list_ledger",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.api.v1.market.prediction_ledger.count_ledger",
                AsyncMock(return_value=0),
            ),
            patch(
                "app.api.v1.market.prediction_ledger.hit_rate_by_category",
                AsyncMock(return_value={}),
            ),
        ):
            response = client.get("/api/v1/market/predictions")

        assert response.status_code == 200
        assert response.json() == {"items": [], "total": 0, "hitRateSummary": {}}

    def test_rejects_out_of_range_limit(self, client) -> None:
        response = client.get("/api/v1/market/predictions?limit=500")
        assert response.status_code == 422
