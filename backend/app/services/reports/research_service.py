"""研报业务服务。"""

from datetime import date
from typing import Any

import structlog
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.core.prompt_renderer import PromptRenderer
from app.constants.summary import SUMMARY_TEXT_LIMIT
from app.core.exceptions import NotFoundError
from app.core.locking import DEFAULT_LOCK_TTL_SECONDS, redis_lock
from app.models.file_metadata import FileMetadata
from app.models.news_document import NewsDocument
from app.repositories.reports.news_document_repository import NewsDocumentRepository
from app.schemas.news_document import (
    ResearchReportDetailResponse,
    ResearchReportResponse,
)
from app.services.reports.exceptions import SummaryInProgressError, SummaryUnavailableError
from app.skills.prompt import load_skill_prompt

logger = structlog.get_logger(__name__)

_SUMMARY_SKILL_ID = "research-report-summary"


class ResearchReportSummaryResult(BaseModel):
    """LLM 结构化输出：单篇研报摘要字段（正文缺失时输出空字符串）。

    字段禁带默认值：默认值不进 required，LLM 会静默省略该字段（news-score 事故）。
    """

    rating: str
    target_price: str
    core_logic: str
    earnings_forecast: str
    risk_warning: str


class ResearchService:
    """研报业务服务。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = NewsDocumentRepository(session)

    async def list_reports(
        self,
        stock_code: str | None = None,
        q: str | None = None,
        broker: str | None = None,
        industry: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        page: int = 1,
        page_size: int = 20,
        rating: str | None = None,
        offset: int | None = None,
    ) -> tuple[list[NewsDocument], int]:
        """分页查询研报列表；``offset`` 显式给出时覆盖按 page 推算的偏移。"""
        resolved_offset = (page - 1) * page_size if offset is None else offset
        return await self.repo.list_paginated(
            doc_type="research",
            stock_code=stock_code,
            q=q,
            broker=broker,
            industry=industry,
            rating=rating,
            start_date=start_date,
            end_date=end_date,
            order_by=NewsDocument.publish_date.desc().nullslast(),
            offset=resolved_offset,
            limit=page_size,
        )

    async def get_report(self, report_id: int) -> NewsDocument | None:
        """按 ID 查询研报详情。"""
        return await self.repo.get(report_id)

    async def get_cached_summary(self, report: NewsDocument) -> dict[str, Any]:
        """只读取已缓存的 AI 摘要；未生成返回 not_ready，绝不触发 LLM 生成（MCP 口径）。"""
        summary = (report.summary or "").strip() or None
        return {"summary_status": "ready" if summary else "not_ready", "summary": summary}

    async def get_full_text(
        self, report: NewsDocument, *, max_chars: int
    ) -> dict[str, Any]:
        """按 ``extra.file_path`` 取 ``file_metadata.content`` 的截断片段。

        在 SQL 层 ``substr`` 截取，不把数万字的全文拉进进程；无文件或无全文
        返回 ``status="unavailable"``。
        """
        file_path = (report.extra or {}).get("file_path")
        if not file_path:
            return _full_text_payload("unavailable", 0, 0, None)
        stmt = select(
            func.coalesce(func.length(FileMetadata.content), 0),
            func.substr(FileMetadata.content, 1, max_chars + 1),
        ).where(FileMetadata.file_path == file_path)
        row = (await self.session.execute(stmt)).first()
        if row is None or not row[1]:
            return _full_text_payload("unavailable", 0, 0, None)
        total_chars, head = int(row[0]), str(row[1])
        content = head[:max_chars]
        status = "truncated" if total_chars > len(content) else "ok"
        return _full_text_payload(status, len(content), total_chars, content)

    async def list_filters(self) -> dict[str, list[str]]:
        """已采研报的券商/行业去重列表（快筛数据源）。"""
        brokers, industries = await self.repo.list_research_filters()
        return {"brokers": brokers, "industries": industries}

    async def get_pdf_url(self, report_id: int) -> str | None:
        """返回研报 PDF 的预签名下载地址；无已存文件时返回 None。"""
        report = await self.get_report(report_id)
        if report is None:
            raise NotFoundError(f"Research report {report_id} not found")
        file_path = (report.extra or {}).get("file_path")
        if not file_path:
            return None
        from app.services.common.minio_service import get_minio_service

        return await get_minio_service().get_presigned_url(file_path)

    async def summarize_report(self, report_id: int) -> dict[str, Any]:
        """获取研报 AI 摘要：已生成则直返缓存，否则抽 PDF 文本调 LLM 懒生成。

        摘要写回 ``news_document.summary`` 全局共享，所有租户复用同一份结果。
        """
        report = await self.get_report(report_id)
        if report is None:
            raise NotFoundError(f"Research report {report_id} not found")

        if report.summary:
            return {"summary": report.summary, "cached": True}

        async with redis_lock(
            f"research-summary:{report_id}", ttl=DEFAULT_LOCK_TTL_SECONDS, blocking=True, blocking_timeout=120
        ) as acquired:
            if not acquired:
                await self.session.refresh(report)
                if report.summary:
                    return {"summary": report.summary, "cached": True}
                raise SummaryInProgressError(f"研报 {report_id} 摘要正在生成中")

            await self.session.refresh(report)
            if report.summary:
                return {"summary": report.summary, "cached": True}

            file_bytes = await self._load_pdf_bytes(report)
            text = await self._extract_text(file_bytes)
            summary = await self._generate_summary(report, text)

            report.summary = summary
            await self.session.commit()
            logger.info("research_report_summary_generated", report_id=report_id)
            return {"summary": summary, "cached": False}

    async def _load_pdf_bytes(self, report: NewsDocument) -> bytes:
        """定位研报 PDF：优先 MinIO 已存文件，否则从来源 URL 下载并补存。"""
        from app.services.common.minio_service import get_minio_service

        minio = get_minio_service()
        file_path = (report.extra or {}).get("file_path")
        if file_path:
            return await minio.download_file(file_path)

        if not report.source_url:
            raise SummaryUnavailableError(f"研报 {report.id} 无可用 PDF 来源")

        from collector.spiders.eastmoney_research_report import (
            download_research_pdf,
        )

        try:
            file_bytes = await download_research_pdf(report.source_url)
        except Exception as exc:  # noqa: BLE001
            raise SummaryUnavailableError(
                f"研报 {report.id} PDF 下载失败: {exc}"
            ) from exc

        from collector.stores.research_report_store import ResearchReportStore

        item = {
            "stock_code": report.stock_code,
            "title": report.title,
            "publish_date": report.publish_date,
            "source_url": report.source_url,
            "industry_tags": report.industry_tags,
            "extra": dict(report.extra or {}),
            "file_bytes": file_bytes,
            "file_size": len(file_bytes),
        }
        _, errors = await ResearchReportStore(minio=minio).save_many([item])
        if errors:
            raise SummaryUnavailableError(f"研报 {report.id} PDF 补存失败: {errors[0]}")
        await self.session.refresh(report)
        return file_bytes

    async def _extract_text(self, file_bytes: bytes) -> str:
        from app.services.common.pdf_text import extract_pdf_text

        text = await extract_pdf_text(file_bytes)
        if not text:
            raise SummaryUnavailableError("PDF 文本抽取失败或内容为空")
        return text[:SUMMARY_TEXT_LIMIT]

    async def _generate_summary(self, report: NewsDocument, text: str) -> str:
        # 延迟导入：agent 运行时顶层依赖 services，避免 services 聚合时环导入
        from app.agent.runtime.structured import run_structured

        prompt_config = load_skill_prompt(_SUMMARY_SKILL_ID)
        extra = report.extra or {}
        user_prompt = PromptRenderer.render(
            prompt_config.user_prompt_template,
            title=report.title,
            stock_name=extra.get("stock_name") or report.stock_code or "未知",
            stock_code=report.stock_code or "未知",
            broker=extra.get("broker") or "未知",
            rating=extra.get("rating") or "未知",
            publish_date=(
                report.publish_date.date().isoformat() if report.publish_date else "未知"
            ),
            report_text=text,
        )

        output = await run_structured(
            self.session,
            result_type=ResearchReportSummaryResult,
            user_prompt=user_prompt,
        )
        return _render_summary_markdown(output)


def _full_text_payload(
    status: str, chars: int, total_chars: int, content: str | None
) -> dict[str, Any]:
    return {"status": status, "chars": chars, "total_chars": total_chars, "content": content}


def _render_summary_markdown(output: ResearchReportSummaryResult) -> str:
    """结构化摘要渲染为统一 Markdown（头部键值 + 小标题分区）。"""
    parts: list[str] = []
    header = []
    if output.rating:
        header.append(f"**投资评级**：{output.rating}")
    if output.target_price:
        header.append(f"**目标价**：{output.target_price}")
    if header:
        parts.append("　".join(header))
    if output.core_logic:
        parts.append(f"### 核心逻辑\n{output.core_logic}")
    if output.earnings_forecast:
        parts.append(f"### 盈利预测\n{output.earnings_forecast}")
    if output.risk_warning:
        parts.append(f"### 风险提示\n{output.risk_warning}")
    return "\n\n".join(parts)


def _derived_fields(report: NewsDocument) -> dict[str, Any]:
    """从 extra/summary 派生列表展示字段。"""
    extra = report.extra or {}
    tags = report.industry_tags or []
    return {
        "broker": extra.get("broker"),
        "rating": extra.get("rating"),
        "pages": extra.get("pages"),
        "industry": tags[0] if tags else None,
        "has_summary": bool(report.summary),
    }


def to_report_response(report: NewsDocument) -> ResearchReportResponse:
    return ResearchReportResponse.model_validate(report).model_copy(
        update=_derived_fields(report)
    )


def to_report_detail_response(report: NewsDocument) -> ResearchReportDetailResponse:
    return ResearchReportDetailResponse.model_validate(report).model_copy(
        update=_derived_fields(report)
    )


# 模块级兼容旧调用点的辅助函数。
async def list_reports(
    session: AsyncSession,
    stock_code: str | None = None,
    q: str | None = None,
    broker: str | None = None,
    industry: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    page: int = 1,
    page_size: int = 20,
    rating: str | None = None,
    offset: int | None = None,
) -> tuple[list[NewsDocument], int]:
    return await ResearchService(session).list_reports(
        stock_code=stock_code,
        q=q,
        broker=broker,
        industry=industry,
        start_date=start_date,
        end_date=end_date,
        page=page,
        page_size=page_size,
        rating=rating,
        offset=offset,
    )


async def get_report(session: AsyncSession, report_id: int) -> NewsDocument | None:
    return await ResearchService(session).get_report(report_id)


async def list_filters(session: AsyncSession) -> dict[str, list[str]]:
    return await ResearchService(session).list_filters()


async def get_pdf_url(session: AsyncSession, report_id: int) -> str | None:
    return await ResearchService(session).get_pdf_url(report_id)


async def summarize_report(session: AsyncSession, report_id: int) -> dict[str, Any]:
    return await ResearchService(session).summarize_report(report_id)
