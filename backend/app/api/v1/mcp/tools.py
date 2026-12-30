"""MCP 工具集（docs/requirement/10 §5）。

工具层只做三件事：Scope 校验、参数解析、复用服务层取数后裁剪输出。
开放范围：9 个只读工具（P0）+ 6 个自选股工具（P1，读写 scope 分离）
+ 1 个运营健康快照（health:read，ops PAT 专用）+ 3 个研报只读工具（#224，reports:read）
+ 2 个自选股备注/标签工具（#225，watchlist:write）；
交易写操作（下单/计划）与 LLM 生成入口不在此开放。业务失败返回
``{"error": ...}``，鉴权/越权以 ``ToolError`` 返回（客户端可区分协议错误与业务空态）。
"""

from datetime import date
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from app.core.config import get_settings
from app.core.constants import (
    API_KEY_SCOPE_HEALTH_READ,
    API_KEY_SCOPE_KB_READ,
    API_KEY_SCOPE_MARKET_READ,
    API_KEY_SCOPE_REPORTS_READ,
    API_KEY_SCOPE_TRADING_READ,
    API_KEY_SCOPE_WATCHLIST_READ,
    API_KEY_SCOPE_WATCHLIST_WRITE,
)
from app.core.database import AsyncSessionLocal

_MAX_ANOMALY_LIMIT = 50
_MAX_WATCHLIST_BATCH = 50
_MIN_RESEARCH_DAYS = 1
_MAX_RESEARCH_DAYS = 365
_DEFAULT_RESEARCH_DAYS = 90
_MIN_FULL_TEXT_CHARS = 500
_MAX_FULL_TEXT_CHARS = 20000


def _require_scope(scope: str) -> int:
    """取当前请求的用户身份并校验 Scope，返回 user_id。"""
    token = get_access_token()
    claims = token.claims if token is not None else None
    user_id = (claims or {}).get("user_id")
    if token is None or user_id is None:
        raise ToolError("MCP 调用缺少有效身份，请检查 Authorization: Bearer <API Key>")
    if scope not in (token.scopes or []):
        raise ToolError(f"当前 API Key 缺少权限范围 {scope}")
    return int(user_id)


def _parse_date(value: str | None, name: str = "trade_date") -> tuple[date | None, str | None]:
    if not value:
        return None, None
    try:
        return date.fromisoformat(value), None
    except ValueError:
        return None, f"无效的 {name}：{value}（应为 YYYY-MM-DD）"


def _agent_key(value: str | None) -> str:
    return value or get_settings().mcp_default_agent_key


def _clamp_limit(limit: int) -> int:
    return max(1, min(limit, _MAX_ANOMALY_LIMIT))


async def get_market_daily_review(
    trade_date: str | None = None,
) -> dict[str, Any]:
    """读取 AI 大盘每日复盘（只读，不触发生成）。

    Args:
        trade_date: 交易日 YYYY-MM-DD，缺省取最新交易日。
    """
    user_id = _require_scope(API_KEY_SCOPE_MARKET_READ)
    day, error = _parse_date(trade_date)
    if error:
        return {"error": error}

    from app.core.exceptions import AppError
    from app.services.review import market_review_service

    try:
        async with AsyncSessionLocal() as session:
            review = await market_review_service.get_market_review(session, user_id, day)
    except AppError as exc:
        return {"error": str(exc)}
    if review is None:
        return {
            "trade_date": day.isoformat() if day else None,
            "not_ready": True,
            "note": "该交易日大盘复盘尚未生成（盘后定时任务生成，或等待数据就绪）。",
        }
    return review.model_dump(mode="json")


async def get_sector_anomaly(
    trade_date: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """获取板块异动榜（行业+概念，按异动强度降序）。

    Args:
        trade_date: 交易日 YYYY-MM-DD，缺省取最新检测日。
        limit: 返回条数上限（1-50，默认 20）。
    """
    _require_scope(API_KEY_SCOPE_MARKET_READ)
    day, error = _parse_date(trade_date)
    if error:
        return {"error": error}

    from app.services.market import sector_anomaly_service

    async with AsyncSessionLocal() as session:
        response = await sector_anomaly_service.get_sector_anomaly_board(session, day)
    if response is None or not response.items:
        return {
            "trade_date": day.isoformat() if day else None,
            "items": [],
            "note": "当日无板块异动检测数据。",
        }
    payload = response.model_dump(mode="json")
    payload["items"] = payload["items"][:_clamp_limit(limit)]
    payload["returned"] = len(payload["items"])
    return payload


async def get_stock_anomaly(
    trade_date: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """获取个股异动榜（按异动强度降序，命中当前用户自选股的条目标注 is_watchlist）。

    Args:
        trade_date: 交易日 YYYY-MM-DD，缺省取最新检测日。
        limit: 返回条数上限（1-50，默认 20）。
    """
    user_id = _require_scope(API_KEY_SCOPE_MARKET_READ)
    day, error = _parse_date(trade_date)
    if error:
        return {"error": error}

    from app.services.market import stock_anomaly_service

    async with AsyncSessionLocal() as session:
        response = await stock_anomaly_service.get_stock_anomaly_board(
            session, day, user_id
        )
    if response is None or not response.items:
        return {
            "trade_date": day.isoformat() if day else None,
            "items": [],
            "note": "当日无个股异动检测数据。",
        }
    payload = response.model_dump(mode="json")
    payload["items"] = payload["items"][:_clamp_limit(limit)]
    payload["returned"] = len(payload["items"])
    return payload


async def get_social_sentiment(
    trade_date: str | None = None,
) -> dict[str, Any]:
    """获取抖音大V散户情绪聚合（多空中性分布、近 7 日净多空、代表观点）。

    散户情绪是反向指标：显著净看多且升温=情绪亢奋；净看空/冰点=情绪低位。
    ``sample_insufficient`` 为真时结论不足为凭。

    Args:
        trade_date: 交易日 YYYY-MM-DD，缺省取最新交易日。
    """
    _require_scope(API_KEY_SCOPE_MARKET_READ)
    day, error = _parse_date(trade_date)
    if error:
        return {"error": error}

    from app.services.market import trade_calendar_service
    from app.services.social import feed_service

    async with AsyncSessionLocal() as session:
        resolved = day or await trade_calendar_service.resolve_latest_trade_date(session)
        return await feed_service.get_review_sentiment(session, resolved)


async def get_trading_account(
    agent_key: str | None = None,
) -> dict[str, Any]:
    """查询交易 Agent 专属模拟盘账户：资金概况、当前持仓、未结委托。

    Args:
        agent_key: 交易 Agent key，缺省取平台默认 Agent（short-line）。
    """
    _require_scope(API_KEY_SCOPE_TRADING_READ)

    from app.core.exceptions import AppError
    from app.services.trading.account_service import resolve_agent_account
    from app.services.trading.paper_trade_service import get_overview

    async with AsyncSessionLocal() as session:
        try:
            account = await resolve_agent_account(session, _agent_key(agent_key))
            return await get_overview(session, account)
        except AppError as exc:
            return {"error": str(exc)}


async def list_trading_plans(
    agent_key: str | None = None,
) -> dict[str, Any]:
    """查询交易 Agent 当日（最近计划日）全部交易计划及状态。

    Args:
        agent_key: 交易 Agent key，缺省取平台默认 Agent（short-line）。
    """
    _require_scope(API_KEY_SCOPE_TRADING_READ)

    from app.core.exceptions import AppError
    from app.services.trading import agent_plan_ops, agent_registry

    key = _agent_key(agent_key)
    async with AsyncSessionLocal() as session:
        try:
            await agent_registry.get_agent(session, key)
            plan_date = await agent_plan_ops.resolve_default_plan_date(session, key)
            rows = await agent_plan_ops.list_plans(session, key, plan_date=plan_date)
        except AppError as exc:
            return {"error": str(exc)}

    return {
        "agent_key": key,
        "trade_date": plan_date.isoformat(),
        "items": [
            {
                "id": row.id,
                "stock_code": row.stock_code,
                "plan_type": row.plan_type,
                "strategy": row.strategy,
                "buy_zone_low": float(row.buy_zone_low)
                if row.buy_zone_low is not None
                else None,
                "buy_zone_high": float(row.buy_zone_high)
                if row.buy_zone_high is not None
                else None,
                "target_price": float(row.target_price)
                if row.target_price is not None
                else None,
                "stop_loss": float(row.stop_loss),
                "position_pct": float(row.position_pct),
                "status": row.status,
                "triggered_cl_ord_id": row.triggered_cl_ord_id,
            }
            for row in rows
        ],
    }


async def get_trading_review(
    agent_key: str | None = None,
    period: str | None = None,
    trade_date: str | None = None,
    scope: str = "current",
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """读取交易 Agent 已生成的分层复盘（只读，不触发生成）。

    Args:
        agent_key: 交易 Agent key，缺省取平台默认 Agent（short-line）。
        period: day / week / month / quarter / half_year / year；仅给区间时可省略。
        trade_date: 基准交易日 YYYY-MM-DD，缺省取最新交易日。
        scope: current 本期 / previous 上一完整周期。
        start_date/end_date: 自定义区间 YYYY-MM-DD（须成对）。
    """
    _require_scope(API_KEY_SCOPE_TRADING_READ)

    from app.services.trading.agent_review_periods import (
        DEFAULT_REVIEW_PERIOD,
        REVIEW_PERIODS,
    )
    from app.services.trading.agent_review_window import REVIEW_WINDOW_SCOPES

    if scope not in REVIEW_WINDOW_SCOPES:
        return {
            "error": f"无效的 scope：{scope}"
            f"（应为 {' 或 '.join(REVIEW_WINDOW_SCOPES)}）"
        }
    if period is not None and period not in REVIEW_PERIODS:
        return {"error": f"无效的 period：{period}"}

    parsed_date, date_error = _parse_date(trade_date)
    if date_error:
        return {"error": date_error}
    parsed_start, start_error = _parse_date(start_date, "start_date")
    if start_error:
        return {"error": start_error}
    parsed_end, end_error = _parse_date(end_date, "end_date")
    if end_error:
        return {"error": end_error}
    if (parsed_start is None) != (parsed_end is None):
        return {"error": "自定义区间须同时提供 start_date 与 end_date"}

    from app.core.exceptions import AppError
    from app.services.trading import agent_review_service

    key = _agent_key(agent_key)
    resolved_period = period or (
        None if parsed_start is not None else DEFAULT_REVIEW_PERIOD
    )
    try:
        request = agent_review_service.ReviewWindowRequest.from_values(
            period=resolved_period,
            trade_date=parsed_date,
            scope=scope,
            start_date=parsed_start,
            end_date=parsed_end,
        )
        async with AsyncSessionLocal() as session:
            content = await agent_review_service.get_review(session, key, request)
    except AppError as exc:
        return {"error": str(exc)}
    if content is None:
        return {
            "agent_key": key,
            "not_ready": True,
            "note": "该窗口复盘尚未生成（日/周/月有盘后定时生成，其余需站内按需生成）。",
        }
    return content.model_dump(mode="json")


async def get_trading_selections(
    agent_key: str | None = None,
) -> dict[str, Any]:
    """查询交易 Agent 当前选股清单（含选入依据与置信度）。

    Args:
        agent_key: 交易 Agent key，缺省取平台默认 Agent（short-line）。
    """
    _require_scope(API_KEY_SCOPE_TRADING_READ)

    from app.core.exceptions import AppError
    from app.services.trading import agent_plan_ops, agent_registry

    key = _agent_key(agent_key)
    async with AsyncSessionLocal() as session:
        try:
            await agent_registry.get_agent(session, key)
            rows = await agent_plan_ops.list_active_selections(session, key)
        except AppError as exc:
            return {"error": str(exc)}

    return {
        "agent_key": key,
        "items": [
            {
                "id": row.id,
                "stock_code": row.stock_code,
                "reason": row.reason,
                "confidence": float(row.confidence)
                if row.confidence is not None
                else None,
                "trade_date": row.trade_date.isoformat(),
            }
            for row in rows
        ],
    }


async def search_knowledge_base(
    query: str,
    source: str | None = None,
    chapter: str | None = None,
    point_type: str | None = None,
    include_media: bool = False,
) -> dict[str, Any]:
    """检索投资课程知识库（形态/量价/趋势纪律等方法论卡片与原文片段）。

    Args:
        query: 检索语句，如 "均线金叉的买入纪律"。
        source: 知识库名称过滤；不传搜全部。
        chapter: 章节路径过滤，层级用 / 连接，如 "第二讲/均线系统"。
        point_type: concept / theorem / method / discipline / case。
        include_media: 是否附带视频起播点/书籍页码定位。
    """
    _require_scope(API_KEY_SCOPE_KB_READ)

    from app.agent.tools.kb_tools import search_knowledge_base_data

    return await search_knowledge_base_data(
        query, source, chapter, point_type, include_media
    )


def _research_window(
    start_date: str | None, end_date: str | None, days: int | None, default_days: int
) -> tuple[date | None, date | None, str | None]:
    """解析研报时间窗：start/end 成对优先，否则以今天为终点回看 days（1-365）。

    返回 ``(window_start, window_end, error)``。
    """
    from app.services.reports.research_aggregate import resolve_window

    parsed_start, error = _parse_date(start_date, "start_date")
    if error:
        return None, None, error
    parsed_end, error = _parse_date(end_date, "end_date")
    if error:
        return None, None, error
    if (parsed_start is None) != (parsed_end is None):
        return None, None, "自定义区间须同时提供 start_date 与 end_date"
    lookback = default_days if days is None else days
    if not _MIN_RESEARCH_DAYS <= lookback <= _MAX_RESEARCH_DAYS:
        return None, None, (
            f"days 须在 {_MIN_RESEARCH_DAYS}-{_MAX_RESEARCH_DAYS}，当前 {lookback}"
        )
    if parsed_start is not None and parsed_end is not None and parsed_start > parsed_end:
        return None, None, "start_date 不能晚于 end_date"
    window_start, window_end = resolve_window(
        start_date=parsed_start, end_date=parsed_end, days=lookback
    )
    return window_start, window_end, None


def _research_item(row: Any) -> dict[str, Any]:
    extra = row.extra or {}
    tags = row.industry_tags or []
    low = extra.get("aim_price_low")
    high = extra.get("aim_price_high")
    return {
        "id": row.id,
        "stock_code": row.stock_code,
        "stock_name": extra.get("stock_name"),
        "title": row.title,
        "broker": extra.get("broker"),
        "author": extra.get("author"),
        "rating": extra.get("rating"),
        "rating_change": extra.get("rating_change"),
        "publish_date": row.publish_date.date().isoformat() if row.publish_date else None,
        "industry": tags[0] if tags else None,
        "target_price": (
            {"low": low, "high": high} if low is not None or high is not None else None
        ),
        "eps_forecast": extra.get("eps_forecast"),
        "pages": extra.get("pages"),
        "has_summary": bool(row.summary),
        "has_pdf": bool(extra.get("file_path")),
        "source_url": row.source_url,
    }


async def search_research_reports(
    query: str | None = None,
    stock_code: str | None = None,
    industry: str | None = None,
    broker: str | None = None,
    rating: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    days: int | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """检索券商研报元数据（只读，不触发 LLM）。

    query 只匹配标题；start_date/end_date 成对给出时优先，否则按 days 以今天为
    终点回看。rating_change 为来源方原始编码，不解释升降。

    Args:
        query: 标题关键词。
        stock_code: 股票代码，如 "600519"。
        industry: 行业标签（精确匹配）。
        broker: 券商简称（精确匹配）。
        rating: 评级（精确匹配，如 "买入" / "增持"）。
        start_date: 发布日期区间起点 YYYY-MM-DD（须与 end_date 成对）。
        end_date: 发布日期区间终点 YYYY-MM-DD（须与 start_date 成对）。
        days: 回看天数（1-365，默认 90），与区间二选一。
        limit: 返回条数上限（1-50，默认 20）。
        offset: 分页偏移量。
    """
    _require_scope(API_KEY_SCOPE_REPORTS_READ)
    window_start, window_end, error = _research_window(
        start_date, end_date, days, _DEFAULT_RESEARCH_DAYS
    )
    if error:
        return {"error": error}
    if offset < 0:
        return {"error": "offset 不能为负"}

    from app.services.reports.research_service import ResearchService

    async with AsyncSessionLocal() as session:
        rows, total = await ResearchService(session).list_reports(
            stock_code=(stock_code or "").strip() or None,
            q=(query or "").strip() or None,
            broker=(broker or "").strip() or None,
            industry=(industry or "").strip() or None,
            rating=(rating or "").strip() or None,
            start_date=window_start,
            end_date=window_end,
            page_size=_clamp_limit(limit),
            offset=offset,
        )

    items = [_research_item(row) for row in rows]
    payload: dict[str, Any] = {
        "total": total,
        "returned": len(items),
        "offset": offset,
        "items": items,
    }
    if not items:
        payload["note"] = "窗口内无匹配研报；可放宽 days、去掉 rating/broker 或改用 query。"
    return payload


async def get_research_report(
    report_id: int,
    section: str | None = None,
    max_chars: int = 6000,
) -> dict[str, Any]:
    """读取单篇研报：元数据 + 已缓存 AI 摘要（只读，绝不触发 LLM 生成）。

    摘要未生成时返回 summary_status="not_ready"（站内打开研报详情会触发生成）。

    Args:
        report_id: 研报 id（search_research_reports 返回的 items[].id）。
        section: core_logic / earnings_forecast / risk_warning 只取该小节；
            full_text 取 PDF 抽取全文的开头片段；缺省返回整段缓存摘要。
        max_chars: full_text 片段字符上限（500-20000，默认 6000）。
    """
    from app.services.reports.research_aggregate import (
        SUMMARY_SECTIONS,
        parse_summary_header,
        slice_summary_section,
    )

    _require_scope(API_KEY_SCOPE_REPORTS_READ)
    allowed_sections = (*SUMMARY_SECTIONS, "full_text")
    if section is not None and section not in allowed_sections:
        return {
            "error": f"无效的 section：{section}（应为 {' / '.join(allowed_sections)} 或不传）"
        }
    chars = max(_MIN_FULL_TEXT_CHARS, min(max_chars, _MAX_FULL_TEXT_CHARS))

    from app.services.reports.research_service import ResearchService

    async with AsyncSessionLocal() as session:
        service = ResearchService(session)
        report = await service.get_report(report_id)
        if report is None or report.doc_type != "research":
            return {"error": f"研报 {report_id} 不存在"}
        cached = await service.get_cached_summary(report)
        try:
            pdf_url = await service.get_pdf_url(report_id)
        except Exception:  # noqa: BLE001 -- MinIO 不可用不应拖垮只读接口
            pdf_url = None
        full_text = (
            await service.get_full_text(report, max_chars=chars)
            if section == "full_text"
            else None
        )

    summary = cached["summary"]
    if section in SUMMARY_SECTIONS:
        summary = slice_summary_section(summary, section) if summary else None
    payload = _research_item(report)
    payload.update(
        {
            "pdf_url": pdf_url,
            "summary_status": cached["summary_status"],
            "summary": summary,
            "summary_fields": parse_summary_header(cached["summary"]),
            "section": section,
            "full_text": full_text,
        }
    )
    return payload


async def summarize_research_reports(
    stock_code: str | None = None,
    industry: str | None = None,
    broker: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 90,
) -> dict[str, Any]:
    """跨研报规则聚合（只读、不调 LLM）。

    输出评级分布 / 共识评级 / 目标价区间 / 盈利预测区间 / 评级变化 / 关键词主题。
    共识是计数与区间而非语义判断；rating_change 为来源方原始编码，不解释升降。
    最多聚合 300 篇，超出按最新截断并标 truncated=true。

    Args:
        stock_code: 股票代码（与 industry 至少给一个）。
        industry: 行业标签（与 stock_code 至少给一个）。
        broker: 券商简称过滤。
        start_date: 发布日期区间起点 YYYY-MM-DD（须与 end_date 成对）。
        end_date: 发布日期区间终点 YYYY-MM-DD（须与 start_date 成对）。
        days: 回看天数（1-365，默认 90），与区间二选一。
    """
    _require_scope(API_KEY_SCOPE_REPORTS_READ)
    code = (stock_code or "").strip()
    tag = (industry or "").strip()
    if not code and not tag:
        return {"error": "stock_code 与 industry 至少提供一个"}
    window_start, window_end, error = _research_window(start_date, end_date, days, days)
    if error:
        return {"error": error}

    from app.services.reports.research_aggregate import summarize_reports

    async with AsyncSessionLocal() as session:
        return await summarize_reports(
            session,
            stock_code=code or None,
            industry=tag or None,
            broker=(broker or "").strip() or None,
            start_date=window_start,
            end_date=window_end,
            days=days,
        )


def _group_payload(group: Any) -> dict[str, Any]:
    return {
        "id": group.id,
        "name": group.name,
        "is_default": group.is_default,
        "ai_review_enabled": group.ai_review_enabled,
        "stock_count": len(group.items),
    }


async def list_watchlist_groups() -> dict[str, Any]:
    """列出自选股分组（名称、是否默认、AI 复盘开关、股票数量）。"""
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_READ)

    from app.services.user.watchlist_service import WatchlistService

    async with AsyncSessionLocal() as session:
        groups = await WatchlistService(session).list_groups_with_items(user_id)
    return {"groups": [_group_payload(group) for group in groups]}


async def get_watchlist(group_name: str | None = None) -> dict[str, Any]:
    """读取当前用户自选股（名称+代码+市场+加入日期+标签+备注），可按分组名精确过滤。

    Args:
        group_name: 分组名，如「日周60」；缺省返回全部分组。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_READ)

    from app.repositories.market.stock_repository import StockRepository
    from app.services.user.watchlist_service import WatchlistService

    async with AsyncSessionLocal() as session:
        groups = await WatchlistService(session).list_groups_with_items(user_id)
        names = await StockRepository(session).get_names_by_codes(
            [item.stock_code for group in groups for item in group.items]
        )
    payload = [
        {
            **_group_payload(group),
            "stocks": [
                {
                    "stock_code": item.stock_code,
                    "stock_name": names.get(item.stock_code),
                    "market": item.market,
                    "group_id": item.group_id,
                    "added_at": item.created_at.date().isoformat(),
                    "tags": list(item.tags or []),
                    "note": item.note,
                    "note_updated_at": (
                        item.note_updated_at.isoformat() if item.note_updated_at else None
                    ),
                }
                for item in group.items
            ],
        }
        for group in groups
    ]

    if group_name is not None:
        matched = [group for group in payload if group["name"] == group_name]
        if not matched:
            return {
                "groups": [],
                "hint": (
                    f"未找到分组「{group_name}」，可用分组："
                    f"{[group['name'] for group in payload]}"
                ),
            }
        return {"groups": matched}
    return {"groups": payload}


async def add_watchlist_stocks(
    stock_codes: list[str],
    group_name: str | None = None,
    new_group_name: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """向自选股添加股票（写操作）。

    可指定已有分组（group_name）、新建分组（new_group_name）或落默认分组（都不传），
    两个分组参数互斥。重复股票不重复添加（归入 duplicated），代码不在主数据的
    归入 invalid。单次最多 50 只。

    Args:
        stock_codes: 股票代码列表，如 ["000001", "600519", "00700"]（港股 5 位）。
        group_name: 目标已有分组名。
        new_group_name: 新建分组名。
        tags: 附加标签列表。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_WRITE)

    codes = list(
        dict.fromkeys(code.strip() for code in stock_codes if code and code.strip())
    )
    if not codes:
        return {"error": "stock_codes 不能为空"}
    if len(codes) > _MAX_WATCHLIST_BATCH:
        return {"error": f"单次最多添加 {_MAX_WATCHLIST_BATCH} 只股票"}
    if group_name and new_group_name:
        return {"error": "group_name 与 new_group_name 只能二选一"}

    from app.core.exceptions import AppError
    from app.models.user import User
    from app.schemas.user import WatchlistBatchCreate, WatchlistBatchItemCreate
    from app.services.user.watchlist_service import WatchlistService

    async with AsyncSessionLocal() as session:
        service = WatchlistService(session)
        group_id: int | None = None
        if group_name:
            group = await service.get_group_by_name(user_id, group_name)
            if group is None:
                groups = await service.list_groups_with_items(user_id)
                return {
                    "error": f"未找到分组「{group_name}」",
                    "available_groups": [item.name for item in groups],
                }
            group_id = group.id
        user = await session.get(User, user_id)
        if user is None:
            return {"error": "账号不存在或已删除"}
        try:
            result = await service.batch_add_items(
                user,
                WatchlistBatchCreate(
                    items=[
                        WatchlistBatchItemCreate(stock_code=code, tags=tags)
                        for code in codes
                    ],
                    group_id=group_id,
                    new_group_name=new_group_name,
                ),
            )
        except AppError as exc:
            return {"error": str(exc)}
    return result.model_dump(mode="json")


async def remove_watchlist_stocks(
    stock_codes: list[str],
    group_name: str | None = None,
) -> dict[str, Any]:
    """从自选股删除股票（写操作，不可恢复）。

    返回 removed / not_found / mismatch 三类结果；给定 group_name 时不属于
    该分组的代码不会删除，而列入 mismatch 并附实际所在分组。

    Args:
        stock_codes: 股票代码列表。
        group_name: 可选分组名校验。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_WRITE)

    codes = list(
        dict.fromkeys(code.strip() for code in stock_codes if code and code.strip())
    )
    if not codes:
        return {"error": "stock_codes 不能为空"}

    from app.core.exceptions import AppError
    from app.services.user.watchlist_service import WatchlistService

    async with AsyncSessionLocal() as session:
        try:
            return await WatchlistService(session).remove_watchlist_stocks(
                user_id, codes, group_name
            )
        except AppError as exc:
            return {"error": str(exc)}


async def move_watchlist_stock(
    stock_code: str,
    target_group_name: str,
) -> dict[str, Any]:
    """把一只自选股移动到目标分组（写操作）。

    Args:
        stock_code: 股票代码（须已在自选股中）。
        target_group_name: 目标分组名。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_WRITE)
    code = stock_code.strip()
    if not code:
        return {"error": "stock_code 不能为空"}

    from app.core.exceptions import AppError
    from app.services.user.watchlist_service import WatchlistService

    async with AsyncSessionLocal() as session:
        service = WatchlistService(session)
        target = await service.get_group_by_name(user_id, target_group_name)
        if target is None:
            groups = await service.list_groups_with_items(user_id)
            return {
                "error": f"未找到分组「{target_group_name}」",
                "available_groups": [item.name for item in groups],
            }
        item = await service.get_item_by_stock_code(user_id, code)
        if item is None:
            return {"error": f"自选股中不存在 {code}，请先用 add_watchlist_stocks 添加"}
        previous_group_id = item.group_id
        try:
            moved = await service.move_watchlist_item(user_id, item.id, target.id)
        except AppError as exc:
            return {"error": str(exc)}
    return {
        "stock_code": moved.stock_code,
        "group_id": moved.group_id,
        "group_name": target.name,
        "previous_group_id": previous_group_id,
    }


async def _resolve_watchlist_item(
    service: Any, user_id: int, stock_code: str, group_name: str | None
) -> tuple[Any, dict[str, Any] | None]:
    """按代码取自选项；给了 group_name 时校验归属（不匹配不修改）。返回 ``(item, error)``。"""
    item = await service.get_item_by_stock_code(user_id, stock_code)
    if item is None:
        return None, {"error": f"自选股中不存在 {stock_code}，请先用 add_watchlist_stocks 添加"}
    if group_name is None:
        return item, None
    group = await service.get_group_by_name(user_id, group_name)
    if group is None:
        groups = await service.list_groups_with_items(user_id)
        return None, {
            "error": f"未找到分组「{group_name}」",
            "available_groups": [item.name for item in groups],
        }
    if item.group_id != group.id:
        return None, {
            "error": f"{stock_code} 不在分组「{group_name}」中，未做修改",
            "actual_group_id": item.group_id,
        }
    return item, None


def _watchlist_item_payload(item: Any, group_name: str | None) -> dict[str, Any]:
    return {
        "stock_code": item.stock_code,
        "group_id": item.group_id,
        "group_name": group_name,
        "note": item.note,
        "note_updated_at": item.note_updated_at.isoformat() if item.note_updated_at else None,
        "tags": list(item.tags or []),
    }


async def update_watchlist_note(
    stock_code: str,
    note: str | None,
    group_name: str | None = None,
) -> dict[str, Any]:
    """写入或清空自选股备注（写操作，覆盖式）。

    note 传 null 或空白 = 清空；最长 2000 字符。group_name 可选校验：该股票不在
    此分组时不修改并返回 error。

    Args:
        stock_code: 股票代码（须已在自选股中）。
        note: 备注全文；null / 空白 = 清空。
        group_name: 可选分组名校验。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_WRITE)
    code = stock_code.strip()
    if not code:
        return {"error": "stock_code 不能为空"}

    from app.core.exceptions import AppError
    from app.schemas.user import MAX_WATCHLIST_NOTE_LENGTH
    from app.services.user.watchlist_service import WatchlistService

    cleaned = (note or "").strip() or None
    if cleaned and len(cleaned) > MAX_WATCHLIST_NOTE_LENGTH:
        return {"error": f"note 最长 {MAX_WATCHLIST_NOTE_LENGTH} 字符，当前 {len(cleaned)}"}

    async with AsyncSessionLocal() as session:
        service = WatchlistService(session)
        item, error = await _resolve_watchlist_item(service, user_id, code, group_name)
        if error:
            return error
        try:
            updated = await service.update_item_note(user_id, item.id, cleaned)
        except AppError as exc:
            return {"error": str(exc)}
        name = await service.get_group_name(user_id, updated.group_id)
    return {
        **_watchlist_item_payload(updated, name),
        "cleared": cleaned is None,
    }


async def update_watchlist_tags(
    stock_code: str,
    tags: list[str] | None,
    group_name: str | None = None,
) -> dict[str, Any]:
    """覆盖式更新自选股标签（写操作）。

    自动 trim / 去重；最多 10 个、单个最长 50 字符。tags 传 [] 或 null = 清空。
    group_name 可选校验：该股票不在此分组时不修改并返回 error。

    Args:
        stock_code: 股票代码（须已在自选股中）。
        tags: 标签全文列表；[] / null = 清空。
        group_name: 可选分组名校验。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_WRITE)
    code = stock_code.strip()
    if not code:
        return {"error": "stock_code 不能为空"}

    from app.core.exceptions import AppError
    from app.schemas.user import normalize_watchlist_tags
    from app.services.user.watchlist_service import WatchlistService

    try:
        normalized = normalize_watchlist_tags(tags)
    except ValueError as exc:
        return {"error": str(exc)}

    async with AsyncSessionLocal() as session:
        service = WatchlistService(session)
        item, error = await _resolve_watchlist_item(service, user_id, code, group_name)
        if error:
            return error
        try:
            updated = await service.update_item_tags(user_id, item.id, normalized)
        except AppError as exc:
            return {"error": str(exc)}
        name = await service.get_group_name(user_id, updated.group_id)
    return _watchlist_item_payload(updated, name)


async def manage_watchlist_group(
    action: str,
    name: str,
    new_name: str | None = None,
    delete_items: bool = False,
) -> dict[str, Any]:
    """管理自选股分组（写操作）：create 新建 / rename 改名 / delete 删除。

    默认分组不可改名或删除；删除非空分组时 delete_items=False 会把组内
    股票移入默认分组，True 则连同股票一起删除。

    Args:
        action: create / rename / delete。
        name: 目标分组名（rename/delete 为现有名称）。
        new_name: rename 时的新名称。
        delete_items: delete 时是否连同组内股票一起删除。
    """
    user_id = _require_scope(API_KEY_SCOPE_WATCHLIST_WRITE)
    if action not in ("create", "rename", "delete"):
        return {"error": f"无效的 action：{action}（应为 create / rename / delete）"}
    if action == "rename" and not new_name:
        return {"error": "rename 需要提供 new_name"}
    if not name.strip():
        return {"error": "name 不能为空"}

    from app.core.exceptions import AppError
    from app.schemas.user import WatchlistGroupCreate, WatchlistGroupUpdate
    from app.services.user.watchlist_service import WatchlistService

    async with AsyncSessionLocal() as session:
        service = WatchlistService(session)
        try:
            if action == "create":
                group = await service.create_group(
                    user_id, WatchlistGroupCreate(name=name.strip())
                )
                return {"action": action, "group": _group_payload(group)}
            existing = await service.get_group_by_name(user_id, name.strip())
            if existing is None:
                groups = await service.list_groups_with_items(user_id)
                return {
                    "error": f"未找到分组「{name}」",
                    "available_groups": [item.name for item in groups],
                }
            if action == "rename":
                updated = await service.update_group(
                    user_id,
                    existing.id,
                    WatchlistGroupUpdate(name=new_name),
                )
                return {"action": action, "group": _group_payload(updated)}
            await service.delete_group(
                user_id, existing.id, delete_items=delete_items
            )
        except AppError as exc:
            return {"error": str(exc)}
    return {
        "action": action,
        "deleted": True,
        "group_name": name.strip(),
        "delete_items": delete_items,
    }


async def get_health_snapshot() -> dict[str, Any]:
    """获取系统运营健康快照（只读）。

    返回 freshness / db / queue 三域事实与 ``problems[]`` 问题清单
    （severity: critical/warning；problems 为空表示当前无超阈项）。
    ``market_session`` 为 A 股时段（closed 时段盘中新鲜度阈值自动豁免）；
    采集源连败 ≥2 warning / ≥3 critical。连败计数含自动重试：一轮调度失败
    会记 3~4 次（heavy 队列 3，其余 4），所以一轮失败即 critical；对应的
    调度次数约为其 1/3~1/4，每次 +3~4 只代表新增一轮失败，不代表恶化加速。
    最近一次调度为 skipped 的连败任务一律 warning
    （kind=source_skipped_after_failures），evidence 带跳过原因：
    非交易日/无待处理数据等良性跳过无需处置，模型未配置等配置类跳过需处理。
    供巡检与按需排障使用。
    """
    _require_scope(API_KEY_SCOPE_HEALTH_READ)

    from app.services.admin.ops_health_service import OpsHealthSnapshotService

    async with AsyncSessionLocal() as session:
        return await OpsHealthSnapshotService(session).get_snapshot()


def register_tools(mcp: FastMCP) -> None:
    """把工具注册到 FastMCP 实例（工具描述取函数 docstring）。"""
    for fn in (
        get_market_daily_review,
        get_sector_anomaly,
        get_stock_anomaly,
        get_social_sentiment,
        get_trading_account,
        list_trading_plans,
        get_trading_review,
        get_trading_selections,
        search_knowledge_base,
        search_research_reports,
        get_research_report,
        summarize_research_reports,
        list_watchlist_groups,
        get_watchlist,
        add_watchlist_stocks,
        remove_watchlist_stocks,
        move_watchlist_stock,
        update_watchlist_note,
        update_watchlist_tags,
        manage_watchlist_group,
        get_health_snapshot,
    ):
        mcp.add_tool(fn)
