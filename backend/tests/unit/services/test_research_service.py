"""研报服务契约测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import NotFoundError
from app.services.reports import research_service
from app.services.reports.research_service import (
    ResearchReportSummaryResult,
    _derived_fields,
    _render_summary_markdown,
)


def _result_mock(items=None, scalar=None):
    result = MagicMock()
    result.scalars.return_value.all.return_value = items or []
    result.scalar_one_or_none.return_value = scalar
    return result


_FILE_PATH_EXTRA = {"file_path": "research/600519/11.pdf"}


def _full_text_session(row):
    """``execute`` 返回同步 ``Result``：``first()`` 不是协程，需显式用 MagicMock。"""
    session = AsyncMock()
    session.execute.return_value = MagicMock(first=MagicMock(return_value=row))
    return session


@pytest.mark.unit
class TestResearchService:
    @pytest.mark.asyncio
    async def test_list_reports_returns_items_and_total(self) -> None:
        session = AsyncMock()
        mock_report = MagicMock()
        session.execute.return_value = _result_mock([mock_report])
        session.scalar.return_value = 5

        items, total = await research_service.list_reports(session)

        assert items == [mock_report]
        assert total == 5
        session.execute.assert_called()

    @pytest.mark.asyncio
    async def test_get_report_found(self) -> None:
        session = AsyncMock()
        mock_report = MagicMock()
        session.get.return_value = mock_report

        result = await research_service.get_report(session, 1)

        assert result == mock_report
        session.get.assert_awaited_once_with(research_service.NewsDocument, 1)

    @pytest.mark.asyncio
    async def test_summarize_report_returns_cached_summary(self) -> None:
        session = AsyncMock()
        report = MagicMock()
        report.summary = "existing summary"
        session.get.return_value = report

        with patch(
            "app.services.reports.research_service.redis_lock"
        ) as mock_lock:
            result = await research_service.summarize_report(session, 1)

        assert result == {"summary": "existing summary", "cached": True}
        mock_lock.assert_not_called()

    @pytest.mark.asyncio
    async def test_summarize_report_not_found(self) -> None:
        session = AsyncMock()
        session.get.return_value = None

        with pytest.raises(NotFoundError):
            await research_service.summarize_report(session, 1)

    @pytest.mark.asyncio
    async def test_get_pdf_url_returns_none_without_file_path(self) -> None:
        session = AsyncMock()
        report = MagicMock()
        report.extra = {}
        session.get.return_value = report

        result = await research_service.get_pdf_url(session, 1)

        assert result is None

    @pytest.mark.asyncio
    async def test_list_reports_offset_overrides_page(self) -> None:
        repo_cls = MagicMock()
        repo_cls.return_value.list_paginated = AsyncMock(return_value=([], 0))
        with patch.object(research_service, "NewsDocumentRepository", repo_cls):
            service = research_service.ResearchService(AsyncMock())
            await service.list_reports(page=3, page_size=20, rating="买入", offset=7)
            await service.list_reports(page=3, page_size=20)

        first, second = (
            call.kwargs for call in repo_cls.return_value.list_paginated.await_args_list
        )
        assert first["offset"] == 7
        assert first["rating"] == "买入"
        assert first["doc_type"] == "research"
        assert second["offset"] == 40
        assert second["rating"] is None


@pytest.mark.unit
class TestResearchServiceReadOnly:
    @pytest.mark.asyncio
    async def test_get_cached_summary_ready_strips_whitespace(self) -> None:
        report = MagicMock()
        report.summary = "  **投资评级**：买入  "

        result = await research_service.ResearchService(AsyncMock()).get_cached_summary(report)

        assert result == {"summary_status": "ready", "summary": "**投资评级**：买入"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("summary", [None, "", "   "])
    async def test_get_cached_summary_not_ready(self, summary) -> None:
        report = MagicMock()
        report.summary = summary

        result = await research_service.ResearchService(AsyncMock()).get_cached_summary(report)

        assert result == {"summary_status": "not_ready", "summary": None}

    @pytest.mark.asyncio
    async def test_get_full_text_unavailable_without_file_path(self) -> None:
        session = AsyncMock()
        report = MagicMock()
        report.extra = {}

        result = await research_service.ResearchService(session).get_full_text(
            report, max_chars=500
        )

        assert result == {"status": "unavailable", "chars": 0, "total_chars": 0, "content": None}
        session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_full_text_truncates(self) -> None:
        session = _full_text_session((12000, "x" * 501))
        report = MagicMock()
        report.extra = _FILE_PATH_EXTRA

        result = await research_service.ResearchService(session).get_full_text(
            report, max_chars=500
        )

        assert result == {
            "status": "truncated",
            "chars": 500,
            "total_chars": 12000,
            "content": "x" * 500,
        }
        stmt = session.execute.await_args.args[0]
        compiled = stmt.compile()
        # SQL 层截断：substr 上界为 max_chars + 1，避免全文进进程
        assert "substr" in str(compiled)
        assert "file_path" in str(compiled)
        assert 501 in compiled.params.values()
        assert "research/600519/11.pdf" in compiled.params.values()

    @pytest.mark.asyncio
    async def test_get_full_text_ok_when_short(self) -> None:
        session = _full_text_session((3, "abc"))
        report = MagicMock()
        report.extra = _FILE_PATH_EXTRA

        result = await research_service.ResearchService(session).get_full_text(
            report, max_chars=500
        )

        assert result == {"status": "ok", "chars": 3, "total_chars": 3, "content": "abc"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("row", [None, (0, None)])
    async def test_get_full_text_unavailable_when_missing_or_empty(self, row) -> None:
        session = _full_text_session(row)
        report = MagicMock()
        report.extra = _FILE_PATH_EXTRA

        result = await research_service.ResearchService(session).get_full_text(
            report, max_chars=500
        )

        assert result == {"status": "unavailable", "chars": 0, "total_chars": 0, "content": None}


@pytest.mark.unit
class TestRenderSummaryMarkdown:
    def test_renders_all_sections(self) -> None:
        output = ResearchReportSummaryResult(
            rating="买入（维持）",
            target_price="15.2-16.8 元",
            core_logic="- 逻辑一\n- 逻辑二",
            earnings_forecast="- 2026 年 EPS 2.45 元",
            risk_warning="- 原材料价格波动",
        )
        markdown = _render_summary_markdown(output)
        assert "**投资评级**：买入（维持）" in markdown
        assert "**目标价**：15.2-16.8 元" in markdown
        assert "### 核心逻辑" in markdown
        assert "### 盈利预测" in markdown
        assert "### 风险提示" in markdown

    def test_omits_empty_fields(self) -> None:
        # 字段必填：正文缺失时由 LLM 显式输出空字符串
        output = ResearchReportSummaryResult(
            rating="",
            target_price="",
            core_logic="- 逻辑一",
            earnings_forecast="",
            risk_warning="",
        )
        markdown = _render_summary_markdown(output)
        assert "投资评级" not in markdown
        assert "目标价" not in markdown
        assert "### 核心逻辑" in markdown
        assert "风险提示" not in markdown


@pytest.mark.unit
class TestDerivedFields:
    def test_derives_from_extra_and_tags(self) -> None:
        report = MagicMock()
        report.extra = {"broker": "开源证券", "rating": "增持", "pages": 29}
        report.industry_tags = ["自动化设备"]
        report.summary = "摘要"

        fields = _derived_fields(report)

        assert fields == {
            "broker": "开源证券",
            "rating": "增持",
            "pages": 29,
            "industry": "自动化设备",
            "has_summary": True,
        }
