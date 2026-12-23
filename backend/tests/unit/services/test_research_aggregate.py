"""研报规则聚合测试（#224）：纯函数口径 + ``summarize_reports`` 装配。"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.reports import research_aggregate as agg
from app.services.reports.research_service import (
    ResearchReportSummaryResult,
    _render_summary_markdown,
)

pytestmark = pytest.mark.unit

_TZ = timezone.utc

_RENDERED = _render_summary_markdown(
    ResearchReportSummaryResult(
        rating="买入（维持）",
        target_price="15.2-16.8 元",
        core_logic="- 逻辑一\n- 逻辑二",
        earnings_forecast="- 2026 年 EPS 2.45 元",
        risk_warning="- 原材料价格波动",
    )
)


def _dt(month: int, day: int) -> datetime:
    return datetime(2026, month, day, tzinfo=_TZ)


def _report(
    report_id: int,
    broker: str | None,
    rating: str | None,
    publish_date: datetime | None,
    *,
    title: str = "",
    summary: str | None = None,
    **extra: object,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=report_id,
        title=title,
        summary=summary,
        extra={"broker": broker, "rating": rating, **extra},
        publish_date=publish_date,
    )


class TestResolveWindow:
    def test_explicit_pair_wins_over_days(self) -> None:
        start, end = date(2026, 12, 1), date(2026, 12, 10)
        assert agg.resolve_window(
            start_date=start, end_date=end, days=5, today=date(2026, 12, 23)
        ) == (start, end)

    def test_looks_back_days_from_today(self) -> None:
        assert agg.resolve_window(
            start_date=None, end_date=None, days=10, today=date(2026, 12, 23)
        ) == (date(2026, 12, 13), date(2026, 12, 23))

    def test_defaults_to_today_cn(self) -> None:
        with patch.object(agg, "today_cn", return_value=date(2026, 12, 23)):
            assert agg.resolve_window(start_date=None, end_date=None, days=90) == (
                date(2026, 9, 24),
                date(2026, 12, 23),
            )


class TestParseSummaryHeader:
    def test_round_trips_rendered_markdown(self) -> None:
        assert agg.parse_summary_header(_RENDERED) == {
            "rating": "买入（维持）",
            "target_price": "15.2-16.8 元",
        }

    def test_only_reads_first_line(self) -> None:
        assert agg.parse_summary_header("### 核心逻辑\n**投资评级**：买入") == {
            "rating": None,
            "target_price": None,
        }

    @pytest.mark.parametrize("summary", [None, "", "普通摘要"])
    def test_blank_or_headerless(self, summary: str | None) -> None:
        assert agg.parse_summary_header(summary) == {"rating": None, "target_price": None}

    def test_partial_header(self) -> None:
        assert agg.parse_summary_header("**目标价**：20 元") == {
            "rating": None,
            "target_price": "20 元",
        }


class TestSliceSummarySection:
    def test_slices_each_section(self) -> None:
        assert agg.slice_summary_section(_RENDERED, "core_logic") == "- 逻辑一\n- 逻辑二"
        assert agg.slice_summary_section(_RENDERED, "earnings_forecast") == "- 2026 年 EPS 2.45 元"
        assert agg.slice_summary_section(_RENDERED, "risk_warning") == "- 原材料价格波动"

    def test_missing_or_unknown_returns_none(self) -> None:
        md = _render_summary_markdown(
            ResearchReportSummaryResult(
                rating="", target_price="", core_logic="x", earnings_forecast="", risk_warning=""
            )
        )
        assert agg.slice_summary_section(md, "earnings_forecast") is None
        assert agg.slice_summary_section(md, "full_text") is None
        assert agg.slice_summary_section(None, "core_logic") is None
        assert agg.slice_summary_section("", "core_logic") is None

    def test_empty_body_returns_none(self) -> None:
        assert agg.slice_summary_section("### 核心逻辑\n\n### 盈利预测\nx", "core_logic") is None

    def test_last_section_runs_to_end(self) -> None:
        md = "### 风险提示\n- 风险一\n- 风险二"
        assert agg.slice_summary_section(md, "risk_warning") == "- 风险一\n- 风险二"


class TestRatingDistribution:
    def test_counts_and_buckets_unknown(self) -> None:
        dist = agg.rating_distribution(["买入", "增持", "买入", "推荐", None, " 中性 "])
        assert dist == {"买入": 2, "增持": 1, "中性": 1, "减持": 0, "卖出": 0, "其他": 1}

    def test_all_keys_present_when_empty(self) -> None:
        assert agg.rating_distribution([]) == {key: 0 for key in (*agg.RATING_ORDER, "其他")}


class TestConsensusRating:
    def test_mode(self) -> None:
        assert agg.consensus_rating({"买入": 1, "增持": 3, "其他": 2}) == "增持"

    def test_tie_prefers_earlier_in_order(self) -> None:
        assert agg.consensus_rating({"买入": 2, "增持": 2, "卖出": 2}) == "买入"
        assert agg.consensus_rating({"中性": 2, "其他": 2}) == "中性"

    def test_zero_returns_none(self) -> None:
        assert agg.consensus_rating(agg.rating_distribution([])) is None


class TestTargetPriceStats:
    def test_ignores_none(self) -> None:
        assert agg.target_price_stats([1.0, None, 3.0, 2.0]) == {
            "low": 1.0,
            "high": 3.0,
            "median": 2.0,
            "sample_count": 3,
        }

    def test_even_sample_median(self) -> None:
        assert agg.target_price_stats([1.0, 3.0])["median"] == 2.0

    def test_empty(self) -> None:
        assert agg.target_price_stats([None, None]) == {
            "low": None,
            "high": None,
            "median": None,
            "sample_count": 0,
        }


class TestEarningsConsensus:
    def test_per_year_stats_ignore_none_and_junk(self) -> None:
        rows: list[dict[str, object] | None] = [
            {"this_year": 1.0, "next_year": 2.0},
            {"this_year": 3.0, "next_year": None},
            None,
            "junk",
            {"this_year": 2.0, "next_year": 4.0},
        ]
        result = agg.earnings_consensus(rows)
        assert result["this_year"] == {"mean": 2.0, "min": 1.0, "max": 3.0, "sample_count": 3}
        assert result["next_year"] == {"mean": 3.0, "min": 2.0, "max": 4.0, "sample_count": 2}

    def test_empty(self) -> None:
        empty = {"mean": None, "min": None, "max": None, "sample_count": 0}
        assert agg.earnings_consensus([]) == {"this_year": empty, "next_year": empty}


class TestRatingChanges:
    def test_directions_and_skips(self) -> None:
        a1 = _report(1, "A", "增持", _dt(1, 1))
        a2 = _report(2, "A", "买入", datetime(2026, 1, 5))  # naive 时间按 UTC 归一
        a3 = _report(3, "A", "买入", _dt(1, 10))  # 同评级 → 不产记录
        b1 = _report(4, "B", "买入", _dt(1, 2))
        b2 = _report(5, "B", "中性", _dt(1, 6))
        c1 = _report(6, "C", "推荐", _dt(1, 3))
        c2 = _report(7, "C", "买入", _dt(1, 7))
        d1 = _report(8, "D", "买入", _dt(1, 4))  # 单篇 → 无相邻对
        e1 = _report(9, "E", None, _dt(1, 1))
        e2 = _report(10, "E", "买入", _dt(1, 8))
        n1 = _report(11, None, "买入", _dt(1, 1))
        n2 = _report(12, "  ", "卖出", _dt(1, 2))

        changes = agg.rating_changes(
            [a3, c2, b1, a1, e2, n1, b2, d1, a2, c1, e1, n2]
        )

        assert [(item["broker"], item["change"]) for item in changes] == [
            ("C", "unknown"),
            ("B", "down"),
            ("A", "up"),
        ]
        assert changes[-1] == {
            "broker": "A",
            "previous": {"report_id": 1, "publish_date": "2026-01-01", "rating": "增持"},
            "current": {"report_id": 2, "publish_date": "2026-01-05", "rating": "买入"},
            "change": "up",
        }

    def test_unsorted_input_and_missing_publish_date(self) -> None:
        late = _report(1, "A", "买入", _dt(2, 1))
        early = _report(2, "A", "减持", None)
        changes = agg.rating_changes([late, early])
        # publish_date 缺失视为最早 → 由 early(减持) 升到 late(买入)
        assert changes[0]["change"] == "up"
        assert changes[0]["previous"]["publish_date"] is None

    def test_caps_output(self) -> None:
        reports = [
            _report(i, "A", "买入" if i % 2 else "减持", _dt(1, 1) + timedelta(days=i))
            for i in range(41)
        ]
        assert len(agg.rating_changes(reports)) == 20


class TestKeywordThemes:
    def test_counts_per_report_and_omits_zero(self) -> None:
        r1 = _report(1, "A", "买入", _dt(1, 1), title="订单放量，订单再放量", summary="龙头降本")
        r2 = _report(2, "B", "买入", _dt(1, 2), title="价格下滑")
        themes = agg.keyword_themes([r1, r2])
        assert themes["bearish"] == ["下滑（1篇）"]
        # 同篇多次出现只计 1 篇；计数相同时按词表顺序
        assert themes["bullish"] == ["放量（1篇）", "订单（1篇）", "龙头（1篇）", "降本（1篇）"]

    def test_top_n_truncates(self) -> None:
        report = _report(1, "A", "买入", _dt(1, 1), title="超预期高增长回暖突破放量")
        assert agg.keyword_themes([report], top_n=3)["bullish"] == [
            "超预期（1篇）",
            "高增长（1篇）",
            "回暖（1篇）",
        ]

    def test_no_matches(self) -> None:
        report = _report(1, "A", "买入", _dt(1, 1), title="普通标题")
        assert agg.keyword_themes([report]) == {"bullish": [], "bearish": []}


class TestTargetPriceHelper:
    def test_midpoint_and_single_side(self) -> None:
        assert agg._target_price({"aim_price_low": 10, "aim_price_high": 20}) == 15.0
        assert agg._target_price({"aim_price_low": 10}) == 10.0
        assert agg._target_price({"aim_price_high": 20}) == 20.0

    def test_rejects_non_numeric(self) -> None:
        assert agg._target_price({"aim_price_low": "10", "aim_price_high": True}) is None
        assert agg._target_price({}) is None


class TestSummarizeReports:
    async def test_wires_repository_and_assembles_payload(self) -> None:
        rows = [
            _report(
                1,
                "中信",
                "买入",
                _dt(12, 20),
                title="龙头提价",
                summary="**投资评级**：买入　**目标价**：18.00元\n\n### 核心逻辑\n品牌护城河",
                aim_price_low=1700.0,
                aim_price_high=1800.0,
                eps_forecast={"this_year": 68.0, "next_year": 75.0},
                pe_forecast={"this_year": 25.0, "next_year": None},
            ),
            _report(
                2,
                "中金",
                "增持",
                _dt(12, 18),
                aim_price_low=None,
                aim_price_high=1750.0,
                eps_forecast={"this_year": 70.0, "next_year": None},
                pe_forecast=None,
            ),
            _report(
                3,
                "中信",
                "买入",
                _dt(12, 15),
                aim_price_low=1600.0,
                aim_price_high=1760.0,
                eps_forecast=None,
                pe_forecast=None,
            ),
        ]
        repo_cls = MagicMock()
        repo_cls.return_value.list_paginated = AsyncMock(return_value=(rows, 300))
        session = AsyncMock()
        with patch.object(agg, "NewsDocumentRepository", repo_cls), patch.object(
            agg, "today_cn", return_value=date(2026, 12, 23)
        ):
            result = await agg.summarize_reports(session, stock_code="600519", days=30)

        repo_cls.assert_called_once_with(session)
        kwargs = repo_cls.return_value.list_paginated.await_args.kwargs
        assert kwargs["doc_type"] == "research"
        assert kwargs["stock_code"] == "600519"
        assert kwargs["industry"] is None
        assert kwargs["broker"] is None
        assert kwargs["start_date"] == date(2026, 11, 23)
        assert kwargs["end_date"] == date(2026, 12, 23)
        assert kwargs["offset"] == 0
        assert kwargs["limit"] == 300

        assert result["stock_code"] == "600519"
        assert result["industry"] is None
        assert result["broker"] is None
        assert result["window"] == {
            "start_date": "2026-11-23",
            "end_date": "2026-12-23",
            "days": 31,
        }
        assert result["report_count"] == 3
        assert result["broker_count"] == 2
        assert result["truncated"] is True
        assert result["rating_distribution"]["买入"] == 2
        assert result["consensus_rating"] == "买入"
        assert result["target_price"] == {
            "low": 1680.0,
            "high": 1750.0,
            "median": 1750.0,
            "sample_count": 3,
        }
        assert result["earnings_consensus"]["eps"]["this_year"] == {
            "mean": 69.0,
            "min": 68.0,
            "max": 70.0,
            "sample_count": 2,
        }
        assert result["earnings_consensus"]["eps"]["next_year"]["sample_count"] == 1
        assert result["earnings_consensus"]["pe"]["this_year"]["sample_count"] == 1
        assert result["earnings_consensus"]["pe"]["next_year"]["sample_count"] == 0
        assert result["rating_changes"] == []
        assert result["keyword_themes"] == {
            "bullish": ["提价（1篇）", "龙头（1篇）"],
            "bearish": [],
        }
        assert result["recent_reports"] == [
            {"id": 1, "broker": "中信", "rating": "买入", "publish_date": "2026-12-20", "has_summary": True},
            {"id": 2, "broker": "中金", "rating": "增持", "publish_date": "2026-12-18", "has_summary": False},
            {"id": 3, "broker": "中信", "rating": "买入", "publish_date": "2026-12-15", "has_summary": False},
        ]
        assert result["note"] is None

    async def test_explicit_range_passthrough_and_empty_window(self) -> None:
        repo_cls = MagicMock()
        repo_cls.return_value.list_paginated = AsyncMock(return_value=([], 0))
        with patch.object(agg, "NewsDocumentRepository", repo_cls):
            result = await agg.summarize_reports(
                AsyncMock(),
                industry="白酒",
                broker="中信证券",
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 10),
                days=5,
            )

        kwargs = repo_cls.return_value.list_paginated.await_args.kwargs
        assert kwargs["stock_code"] is None
        assert kwargs["industry"] == "白酒"
        assert kwargs["broker"] == "中信证券"
        assert kwargs["start_date"] == date(2026, 12, 1)
        assert kwargs["end_date"] == date(2026, 12, 10)

        assert result["window"]["days"] == 10
        assert result["report_count"] == 0
        assert result["truncated"] is False
        assert result["broker_count"] == 0
        assert result["consensus_rating"] is None
        assert result["target_price"]["sample_count"] == 0
        assert result["rating_changes"] == []
        assert result["recent_reports"] == []
        assert "放宽 days" in result["note"]
