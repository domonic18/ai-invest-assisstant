"""研报规则聚合（#224）：对 ``news_document`` 元数据与缓存摘要做纯统计，不调 LLM。

MCP 不开放 LLM 生成入口，这里的「共识 / 主题」都是可解释的计数与区间，
不是语义理解结果；输出形状参考 ``skills/research-report-summary``。
本模块只依赖 models / repositories，顶层不得导入 ``app.agent.*``。
"""

import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import today_cn
from app.models.news_document import NewsDocument
from app.repositories.reports.news_document_repository import NewsDocumentRepository

#: 东财 emRatingName 常见评级，索引越小越乐观；未列出的评级归「其他」
RATING_ORDER: tuple[str, ...] = ("买入", "增持", "中性", "减持", "卖出")
OTHER_RATING_KEY = "其他"

SUMMARY_SECTIONS: dict[str, str] = {
    "core_logic": "核心逻辑",
    "earnings_forecast": "盈利预测",
    "risk_warning": "风险提示",
}

_AGGREGATE_MAX_REPORTS = 300
_RECENT_REPORTS = 10
_RATING_CHANGES_CAP = 20
_MIN_DATETIME = datetime.min.replace(tzinfo=timezone.utc)

_HEADER_PATTERNS: dict[str, re.Pattern[str]] = {
    "rating": re.compile(r"\*\*投资评级\*\*[:：]\s*(?P<value>[^　\n]+)"),
    "target_price": re.compile(r"\*\*目标价\*\*[:：]\s*(?P<value>[^　\n]+)"),
}
_SECTION_HEADING_RE = re.compile(r"^### (.+?)\s*$", re.MULTILINE)

# 关键词频次词表：只做逐篇计数，刻意不含评级词与小节标题，避免与评级分布重复
_BULLISH_KEYWORDS: tuple[str, ...] = (
    "超预期",
    "高增长",
    "回暖",
    "突破",
    "放量",
    "拐点",
    "提价",
    "新高",
    "扩产",
    "订单",
    "龙头",
    "降本",
)
_BEARISH_KEYWORDS: tuple[str, ...] = (
    "低于预期",
    "下滑",
    "承压",
    "降价",
    "亏损",
    "放缓",
    "库存",
    "竞争加剧",
    "需求疲软",
)


def resolve_window(
    *,
    start_date: date | None,
    end_date: date | None,
    days: int,
    today: date | None = None,
) -> tuple[date, date]:
    """start/end 成对给出时直用；否则以 today（缺省北京日历日）为终点回看 days 天。"""
    if start_date is not None and end_date is not None:
        return start_date, end_date
    end = end_date or today or today_cn()
    return end - timedelta(days=days), end


def parse_summary_header(summary: str | None) -> dict[str, str | None]:
    """从缓存摘要首行抽 ``投资评级`` / ``目标价``（``_render_summary_markdown`` 头部格式）。"""
    result: dict[str, str | None] = {"rating": None, "target_price": None}
    if not summary:
        return result
    head = summary.split("\n", 1)[0]
    for key, pattern in _HEADER_PATTERNS.items():
        match = pattern.search(head)
        if match:
            result[key] = match.group("value").strip()
    return result


def slice_summary_section(summary: str | None, section: str) -> str | None:
    """按 ``### 标题`` 切出指定小节正文；摘要为空或无该小节返回 None。"""
    heading = SUMMARY_SECTIONS.get(section)
    if not summary or heading is None:
        return None
    headings = list(_SECTION_HEADING_RE.finditer(summary))
    for idx, match in enumerate(headings):
        if match.group(1) != heading:
            continue
        end = headings[idx + 1].start() if idx + 1 < len(headings) else len(summary)
        return summary[match.end() : end].strip() or None
    return None


def rating_distribution(ratings: list[str | None]) -> dict[str, int]:
    """评级计数：``RATING_ORDER`` 全键恒在，未列出的评级归「其他」，空值忽略。"""
    dist = {key: 0 for key in RATING_ORDER}
    dist[OTHER_RATING_KEY] = 0
    for rating in ratings:
        if not rating:
            continue
        key = rating.strip()
        if key not in dist:
            key = OTHER_RATING_KEY
        dist[key] += 1
    return dist


def consensus_rating(dist: dict[str, int]) -> str | None:
    """众数评级；并列时取 ``RATING_ORDER`` 中更靠前者，全零返回 None。"""
    best: str | None = None
    best_count = 0
    for key in (*RATING_ORDER, OTHER_RATING_KEY):
        count = dist.get(key, 0)
        if count > best_count:
            best, best_count = key, count
    return best


def target_price_stats(targets: list[float | None]) -> dict[str, Any]:
    """目标价区间：low / high / median / sample_count，忽略 None。"""
    values = [float(value) for value in targets if value is not None]
    if not values:
        return {"low": None, "high": None, "median": None, "sample_count": 0}
    return {
        "low": min(values),
        "high": max(values),
        "median": statistics.median(values),
        "sample_count": len(values),
    }


def earnings_consensus(
    rows: list[dict[str, Any] | None],
) -> dict[str, dict[str, Any]]:
    """盈利预测（eps / pe 通用）：按 this_year / next_year 给 mean / min / max / sample_count。"""
    result: dict[str, dict[str, Any]] = {}
    for field in ("this_year", "next_year"):
        values = [
            float(row[field])
            for row in rows
            if isinstance(row, dict) and row.get(field) is not None
        ]
        if values:
            result[field] = {
                "mean": statistics.fmean(values),
                "min": min(values),
                "max": max(values),
                "sample_count": len(values),
            }
        else:
            result[field] = {"mean": None, "min": None, "max": None, "sample_count": 0}
    return result


def rating_changes(reports: list[NewsDocument]) -> list[dict[str, Any]]:
    """按券商、发布日期升序比较相邻两篇的评级，仅评级变化时产记录。

    方向按 ``RATING_ORDER`` 索引判定（小 = 更乐观）；任一评级不在集合内为 unknown。
    """
    by_broker: dict[str, list[NewsDocument]] = defaultdict(list)
    for report in reports:
        broker = ((report.extra or {}).get("broker") or "").strip()
        if broker:
            by_broker[broker].append(report)

    changes: list[dict[str, Any]] = []
    for broker, items in by_broker.items():
        items.sort(key=_publish_key)
        for previous, current in zip(items, items[1:], strict=False):
            previous_rating = (previous.extra or {}).get("rating")
            current_rating = (current.extra or {}).get("rating")
            if not previous_rating or not current_rating:
                continue
            if previous_rating == current_rating:
                continue
            changes.append(
                {
                    "broker": broker,
                    "previous": _brief(previous, previous_rating),
                    "current": _brief(current, current_rating),
                    "change": _change_direction(previous_rating, current_rating),
                }
            )
    changes.sort(key=lambda item: item["current"]["publish_date"] or "", reverse=True)
    return changes[:_RATING_CHANGES_CAP]


def keyword_themes(
    reports: list[NewsDocument], top_n: int = 8
) -> dict[str, list[str]]:
    """固定多/空词表逐篇计数（关键词出现在标题或缓存摘要即计 1 篇），输出 ``关键词（N篇）``。

    这是关键词频次，不是语义主题；词表可按需调整。
    """
    return {
        "bullish": _count_keywords(reports, _BULLISH_KEYWORDS, top_n),
        "bearish": _count_keywords(reports, _BEARISH_KEYWORDS, top_n),
    }


async def summarize_reports(
    session: AsyncSession,
    *,
    stock_code: str | None = None,
    industry: str | None = None,
    broker: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    days: int = 90,
    max_reports: int = _AGGREGATE_MAX_REPORTS,
) -> dict[str, Any]:
    """跨研报规则聚合入口：取窗口内最近 ``max_reports`` 篇，输出分布 / 区间 / 变化 / 关键词。"""
    window_start, window_end = resolve_window(
        start_date=start_date, end_date=end_date, days=days
    )
    rows, total = await NewsDocumentRepository(session).list_paginated(
        doc_type="research",
        stock_code=stock_code,
        broker=broker,
        industry=industry,
        start_date=window_start,
        end_date=window_end,
        order_by=NewsDocument.publish_date.desc().nullslast(),
        offset=0,
        limit=max_reports,
    )

    extras = [report.extra or {} for report in rows]
    distribution = rating_distribution([extra.get("rating") for extra in extras])
    recent = sorted(rows, key=_publish_key, reverse=True)[:_RECENT_REPORTS]
    return {
        "stock_code": stock_code,
        "industry": industry,
        "broker": broker,
        "window": {
            "start_date": window_start.isoformat(),
            "end_date": window_end.isoformat(),
            "days": (window_end - window_start).days + 1,
        },
        "report_count": len(rows),
        "broker_count": len(
            {extra["broker"] for extra in extras if extra.get("broker")}
        ),
        "truncated": total > len(rows),
        "rating_distribution": distribution,
        "consensus_rating": consensus_rating(distribution),
        "target_price": target_price_stats([_target_price(extra) for extra in extras]),
        "earnings_consensus": {
            "eps": earnings_consensus([extra.get("eps_forecast") for extra in extras]),
            "pe": earnings_consensus([extra.get("pe_forecast") for extra in extras]),
        },
        "rating_changes": rating_changes(rows),
        "keyword_themes": keyword_themes(rows),
        "recent_reports": [
            {
                "id": report.id,
                "broker": (report.extra or {}).get("broker"),
                "rating": (report.extra or {}).get("rating"),
                "publish_date": _iso_date(report.publish_date),
                "has_summary": bool(report.summary),
            }
            for report in recent
        ],
        "note": (
            None
            if rows
            else "窗口内无研报；可放宽 days 或改用 industry 维度。"
        ),
    }


def _count_keywords(
    reports: list[NewsDocument], keywords: tuple[str, ...], top_n: int
) -> list[str]:
    order = {keyword: idx for idx, keyword in enumerate(keywords)}
    counts = {keyword: 0 for keyword in keywords}
    for report in reports:
        text = f"{report.title or ''}\n{report.summary or ''}"
        for keyword in keywords:
            if keyword in text:
                counts[keyword] += 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], order[item[0]]))
    return [f"{keyword}（{count}篇）" for keyword, count in ranked[:top_n] if count > 0]


def _target_price(extra: dict[str, Any]) -> float | None:
    low = _as_float(extra.get("aim_price_low"))
    high = _as_float(extra.get("aim_price_high"))
    if low is not None and high is not None:
        return (low + high) / 2
    return low if low is not None else high


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _change_direction(previous: str, current: str) -> str:
    if previous not in RATING_ORDER or current not in RATING_ORDER:
        return "unknown"
    previous_idx = RATING_ORDER.index(previous)
    current_idx = RATING_ORDER.index(current)
    if current_idx < previous_idx:
        return "up"
    return "down" if current_idx > previous_idx else "unknown"


def _brief(report: NewsDocument, rating: Any) -> dict[str, Any]:
    return {
        "report_id": report.id,
        "publish_date": _iso_date(report.publish_date),
        "rating": rating,
    }


def _publish_key(report: NewsDocument) -> datetime:
    published = report.publish_date
    if published is None:
        return _MIN_DATETIME
    if published.tzinfo is None:
        return published.replace(tzinfo=timezone.utc)
    return published


def _iso_date(value: datetime | None) -> str | None:
    return value.date().isoformat() if value else None
