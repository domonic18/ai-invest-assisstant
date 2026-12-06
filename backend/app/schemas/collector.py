"""采集器管理 API 的 Pydantic schemas。"""

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from app.schemas.base import CamelModel


class CollectorTaskRunRequest(CamelModel):
    """触发采集器任务的可选运行参数。"""

    preferred_source: str | None = Field(None, max_length=50)
    symbols: list[str] | None = Field(None, max_length=100)
    period: str | None = Field(None, max_length=20)
    start_date: str | None = Field(None, max_length=20)
    end_date: str | None = Field(None, max_length=20)
    sector_type: str | None = Field(None, max_length=20)
    indicators: list[str] | None = Field(None, max_length=20)
    report_types: list[str] | None = Field(None, max_length=20)
    report_date: str | None = Field(None, max_length=20)
    trade_date: str | None = Field(None, max_length=20)
    force: bool | None = Field(
        None,
        description="手动强制通道（如 market-weekly-review 非周期末重判），仅声明的任务接受",
    )


class CollectorTaskChannelItem(CamelModel):
    """任务可用的单个渠道。"""

    source: str
    name: str
    is_enabled: bool


class CollectorTaskChannelsResponse(CamelModel):
    """采集器任务的可用渠道及解析出的默认渠道。"""

    task_name: str
    data_type: str
    channels: list[CollectorTaskChannelItem]
    resolved_source: str | None


class CollectorTaskCatalogItem(CamelModel):
    """任务目录项（由注册表 TASK_SPECS 派生）。"""

    name: str
    label: str
    description: str = ""
    data_type: str
    sources: list[str]
    config_params: list[str]
    run_params: list[str]
    defaults: dict[str, Any] = Field(default_factory=dict)


class CollectorTaskCatalogResponse(CamelModel):
    """任务目录：管理端 UI 触发列表的唯一数据源。"""

    items: list[CollectorTaskCatalogItem]


class CollectorChannelDebugRequest(CamelModel):
    """单渠道调试采集请求（只采集不落库）。"""

    data_type: str = Field(max_length=50)
    symbols: list[str] | None = Field(None, max_length=100)
    params: dict[str, Any] = Field(default_factory=dict)


class CollectorChannelDebugResponse(CamelModel):
    """单渠道调试采集结果：样例条数上限 3，绝不携带渠道凭据。"""

    ok: bool
    error_kind: Literal["no_collector", "disabled", "timeout", "error"] | None = None
    error: str | None = None
    duration_ms: int = 0
    collected: int = 0
    sample_valid: int | None = None
    sample_items: list[dict[str, Any]] = Field(default_factory=list)


class CollectorRunResponse(CamelModel):
    """接受采集触发请求后返回的响应。"""

    task_name: str
    status: str = "accepted"
    log_id: int | None = None
    celery_task_id: str | None = None


class CollectorLogResponse(CamelModel):
    """单条采集器执行日志。

    ORM 列名为 ``meta``，wire 输出 ``metadata``：validation_alias 只影响
    读取来源，序列化仍走 to_camel 的字段名。
    """

    id: int
    task_name: str
    source: str | None
    status: str
    celery_task_id: str | None = None
    started_at: datetime | None
    finished_at: datetime | None
    records_count: int
    error_msg: str | None
    message: str | None = None
    metadata: dict | None = Field(default=None, validation_alias="meta")


class CollectorLogSummaryResponse(CamelModel):
    """采集日志当日（Asia/Shanghai 日历日）按状态计数汇总。"""

    date: str
    success_count: int
    partial_count: int
    failed_count: int
    skipped_count: int
    running_count: int
    pending_count: int


class CollectorDeadLetterResponse(CamelModel):
    """单条采集器死信记录。"""

    id: int
    task_name: str
    source: str | None
    payload: dict
    celery_task_id: str | None
    collector_log_id: int | None
    error_msg: str | None
    retry_count: int
    created_at: datetime
