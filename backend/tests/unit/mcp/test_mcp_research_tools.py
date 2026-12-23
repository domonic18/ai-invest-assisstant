"""MCP 研报只读工具测试（#224）：scope 门禁 / 时间窗解析 / 绝不触发 LLM 生成 / 服务层复用。"""

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.server.auth.provider import AccessToken
from mcp.server.fastmcp.exceptions import ToolError

from app.api.v1.mcp import tools as mcp_tools

pytestmark = pytest.mark.unit

RESEARCH_SERVICE = "app.services.reports.research_service.ResearchService"
SUMMARIZE_REPORTS = "app.services.reports.research_aggregate.summarize_reports"
TODAY_CN = "app.services.reports.research_aggregate.today_cn"

_CACHED_SUMMARY = (
    "**投资评级**：买入　**目标价**：18.00元\n\n"
    "### 核心逻辑\n品牌护城河深\n\n"
    "### 盈利预测\nEPS 68 元\n\n"
    "### 风险提示\n消费复苏不及预期"
)


def _token(scopes: list[str], user_id: int = 7) -> AccessToken:
    return AccessToken(
        token="inv_test",
        client_id=f"user:{user_id}",
        scopes=scopes,
        claims={"user_id": user_id},
    )


def _auth(scopes: list[str]):
    return patch.object(mcp_tools, "get_access_token", return_value=_token(scopes))


def _session_ctx() -> MagicMock:
    session = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _run(coro):
    import asyncio

    return asyncio.run(coro)


def _row(**overrides) -> SimpleNamespace:
    base = dict(
        id=11,
        doc_type="research",
        stock_code="600519",
        title="贵州茅台：龙头稳健",
        summary=_CACHED_SUMMARY,
        source_url="https://pdf.dfcfw.com/pdf/H3_11.pdf",
        publish_date=datetime(2026, 12, 20, tzinfo=timezone.utc),
        industry_tags=["白酒"],
        extra={
            "stock_name": "贵州茅台",
            "broker": "中信证券",
            "author": "张三",
            "rating": "买入",
            "rating_change": 1,
            "aim_price_low": 1700.0,
            "aim_price_high": 1800.0,
            "eps_forecast": {"this_year": 68.0, "next_year": 75.0},
            "pe_forecast": {"this_year": 25.0, "next_year": 22.0},
            "pages": 24,
            "info_code": "AP2026121",
            "file_path": "research/600519/11.pdf",
        },
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.parametrize(
    "call",
    [
        lambda: mcp_tools.search_research_reports(),
        lambda: mcp_tools.get_research_report(1),
        lambda: mcp_tools.summarize_research_reports(stock_code="600519"),
    ],
)
def test_research_tools_require_reports_read_scope(call):
    with _auth(["market:read"]):
        with pytest.raises(ToolError, match="reports:read"):
            _run(call())


def test_search_rejects_bad_window_and_offset():
    with _auth(["reports:read"]):
        assert "start_date" in _run(mcp_tools.search_research_reports(start_date="x"))["error"]
        assert "同时提供" in _run(mcp_tools.search_research_reports(start_date="2026-12-01"))["error"]
        assert "days" in _run(mcp_tools.search_research_reports(days=400))["error"]
        assert "days" in _run(mcp_tools.search_research_reports(days=0))["error"]
        assert "不能晚于" in _run(
            mcp_tools.search_research_reports(
                start_date="2026-12-10", end_date="2026-12-01"
            )
        )["error"]
        assert "offset" in _run(mcp_tools.search_research_reports(offset=-1))["error"]


def test_search_clamps_limit_and_resolves_days_window():
    service_cls = MagicMock()
    service_cls.return_value.list_reports = AsyncMock(return_value=([], 0))
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls), patch(
        TODAY_CN, return_value=date(2026, 12, 23)
    ):
        _run(mcp_tools.search_research_reports(limit=99, days=10, rating=" 买入 "))

    kwargs = service_cls.return_value.list_reports.await_args.kwargs
    assert kwargs["page_size"] == 50
    assert kwargs["offset"] == 0
    assert kwargs["rating"] == "买入"
    assert kwargs["start_date"] == date(2026, 12, 13)
    assert kwargs["end_date"] == date(2026, 12, 23)
    assert kwargs["stock_code"] is None


def test_search_prefers_explicit_range_over_days():
    service_cls = MagicMock()
    service_cls.return_value.list_reports = AsyncMock(return_value=([], 0))
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        _run(
            mcp_tools.search_research_reports(
                stock_code=" 600519 ",
                query=" 龙头 ",
                broker="中信证券",
                industry="白酒",
                start_date="2026-12-01",
                end_date="2026-12-10",
                days=5,
                limit=5,
                offset=5,
            )
        )

    kwargs = service_cls.return_value.list_reports.await_args.kwargs
    assert kwargs["start_date"] == date(2026, 12, 1)
    assert kwargs["end_date"] == date(2026, 12, 10)
    assert kwargs["stock_code"] == "600519"
    assert kwargs["q"] == "龙头"
    assert kwargs["broker"] == "中信证券"
    assert kwargs["industry"] == "白酒"
    assert kwargs["page_size"] == 5
    assert kwargs["offset"] == 5


def test_search_serializes_rows_from_extra():
    service_cls = MagicMock()
    service_cls.return_value.list_reports = AsyncMock(return_value=([_row()], 1))
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.search_research_reports())

    assert result["total"] == 1
    assert result["returned"] == 1
    item = result["items"][0]
    assert item["id"] == 11
    assert item["stock_name"] == "贵州茅台"
    assert item["broker"] == "中信证券"
    assert item["rating"] == "买入"
    assert item["rating_change"] == 1
    assert item["publish_date"] == "2026-12-20"
    assert item["industry"] == "白酒"
    assert item["target_price"] == {"low": 1700.0, "high": 1800.0}
    assert item["eps_forecast"] == {"this_year": 68.0, "next_year": 75.0}
    assert item["pages"] == 24
    assert item["has_summary"] is True
    assert item["has_pdf"] is True
    assert item["source_url"].endswith("H3_11.pdf")
    assert "note" not in result


def test_search_serializes_sparse_row():
    sparse = _row(summary=None, industry_tags=None, publish_date=None, extra={"broker": "X"})
    service_cls = MagicMock()
    service_cls.return_value.list_reports = AsyncMock(return_value=([sparse], 1))
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.search_research_reports())

    item = result["items"][0]
    assert item["publish_date"] is None
    assert item["industry"] is None
    assert item["target_price"] is None
    assert item["has_summary"] is False
    assert item["has_pdf"] is False
    assert item["rating"] is None


def test_search_empty_returns_note():
    service_cls = MagicMock()
    service_cls.return_value.list_reports = AsyncMock(return_value=([], 0))
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.search_research_reports())

    assert result["total"] == 0
    assert result["items"] == []
    assert "note" in result


def _get_service(report, *, summary: str | None):
    service_cls = MagicMock()
    service = service_cls.return_value
    service.get_report = AsyncMock(return_value=report)
    service.get_cached_summary = AsyncMock(
        return_value={
            "summary_status": "ready" if summary else "not_ready",
            "summary": summary,
        }
    )
    service.get_pdf_url = AsyncMock(return_value="https://minio/signed")
    service.get_full_text = AsyncMock(
        return_value={"status": "ok", "chars": 3, "total_chars": 3, "content": "abc"}
    )
    service.summarize_report = AsyncMock()
    return service_cls, service


def test_get_report_missing_or_non_research():
    service_cls, _ = _get_service(None, summary=None)
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        assert "不存在" in _run(mcp_tools.get_research_report(99))["error"]

    service_cls, service = _get_service(_row(doc_type="news"), summary=None)
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        assert "不存在" in _run(mcp_tools.get_research_report(11))["error"]
    service.get_cached_summary.assert_not_awaited()


def test_get_report_returns_cached_summary_without_generating():
    service_cls, service = _get_service(_row(), summary=_CACHED_SUMMARY)
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.get_research_report(11))

    assert result["summary_status"] == "ready"
    assert result["summary"] == _CACHED_SUMMARY
    assert result["summary_fields"] == {"rating": "买入", "target_price": "18.00元"}
    assert result["pdf_url"] == "https://minio/signed"
    assert result["section"] is None
    assert result["full_text"] is None
    assert result["broker"] == "中信证券"
    service.get_pdf_url.assert_awaited_once_with(11)
    service.summarize_report.assert_not_awaited()
    service.get_full_text.assert_not_awaited()


def test_get_report_not_ready_never_generates():
    service_cls, service = _get_service(_row(summary=None), summary=None)
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.get_research_report(11))

    assert result["summary_status"] == "not_ready"
    assert result["summary"] is None
    assert result["summary_fields"] == {"rating": None, "target_price": None}
    assert result["has_summary"] is False
    service.summarize_report.assert_not_awaited()


def test_get_report_rejects_invalid_section():
    service_cls, service = _get_service(_row(), summary=_CACHED_SUMMARY)
    with _auth(["reports:read"]):
        result = _run(mcp_tools.get_research_report(11, section="thesis"))
    assert "section" in result["error"]
    service.get_report.assert_not_awaited()


def test_get_report_slices_requested_section():
    service_cls, service = _get_service(_row(), summary=_CACHED_SUMMARY)
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.get_research_report(11, section="risk_warning"))

    assert result["section"] == "risk_warning"
    assert result["summary"] == "消费复苏不及预期"
    assert result["summary_fields"]["rating"] == "买入"
    service.get_full_text.assert_not_awaited()


def test_get_report_full_text_clamps_max_chars():
    service_cls, service = _get_service(_row(), summary=_CACHED_SUMMARY)
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.get_research_report(11, section="full_text", max_chars=100))

    assert service.get_full_text.await_args.kwargs["max_chars"] == 500
    assert result["section"] == "full_text"
    assert result["full_text"] == {"status": "ok", "chars": 3, "total_chars": 3, "content": "abc"}
    assert result["summary"] == _CACHED_SUMMARY


def test_get_report_pdf_failure_degrades_to_none():
    service_cls, service = _get_service(_row(), summary=_CACHED_SUMMARY)
    service.get_pdf_url = AsyncMock(side_effect=RuntimeError("minio down"))
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(RESEARCH_SERVICE, service_cls):
        result = _run(mcp_tools.get_research_report(11))

    assert result["pdf_url"] is None
    assert result["summary_status"] == "ready"


def test_summarize_requires_stock_or_industry():
    with _auth(["reports:read"]):
        assert "至少" in _run(mcp_tools.summarize_research_reports())["error"]
        assert "至少" in _run(mcp_tools.summarize_research_reports(industry="  "))["error"]
        assert "days" in _run(mcp_tools.summarize_research_reports(stock_code="1", days=999))["error"]


def test_summarize_delegates_to_aggregate_with_window():
    aggregate = AsyncMock(return_value={"report_count": 3})
    with _auth(["reports:read"]), patch.object(
        mcp_tools, "AsyncSessionLocal", return_value=_session_ctx()
    ), patch(SUMMARIZE_REPORTS, aggregate), patch(
        TODAY_CN, return_value=date(2026, 12, 23)
    ):
        result = _run(
            mcp_tools.summarize_research_reports(
                stock_code=" 600519 ", broker=" 中信证券 ", days=30
            )
        )

    assert result == {"report_count": 3}
    kwargs = aggregate.await_args.kwargs
    assert kwargs["stock_code"] == "600519"
    assert kwargs["industry"] is None
    assert kwargs["broker"] == "中信证券"
    assert kwargs["start_date"] == date(2026, 11, 23)
    assert kwargs["end_date"] == date(2026, 12, 23)
    assert kwargs["days"] == 30
