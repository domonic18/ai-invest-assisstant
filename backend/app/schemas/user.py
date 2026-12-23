"""用户与自选股相关的 Pydantic schemas。"""

from datetime import datetime
from typing import Any

from pydantic import EmailStr, Field, field_validator

from app.schemas.base import CamelModel

#: 自选股标签上限：单个字符数对齐 ``ARRAY(String(50))``，个数上限为产品约定
MAX_WATCHLIST_TAGS = 10
MAX_WATCHLIST_TAG_LENGTH = 50
MAX_WATCHLIST_NOTE_LENGTH = 2000


def normalize_watchlist_tags(tags: list[str] | None) -> list[str] | None:
    """trim → 丢空串 → 去重保序；空集返回 None（落库 NULL）。

    单个超长或总数超限抛 ``ValueError``（API 层转 422，MCP 层转 ``{"error"}``）。
    """
    if tags is None:
        return None
    normalized: list[str] = []
    for raw in tags:
        tag = raw.strip()
        if not tag or tag in normalized:
            continue
        if len(tag) > MAX_WATCHLIST_TAG_LENGTH:
            raise ValueError(f"标签单个不超过 {MAX_WATCHLIST_TAG_LENGTH} 字符：{tag}")
        normalized.append(tag)
    if len(normalized) > MAX_WATCHLIST_TAGS:
        raise ValueError(f"标签最多 {MAX_WATCHLIST_TAGS} 个，当前 {len(normalized)}")
    return normalized or None


class MovingAverageConfig(CamelModel):
    """单条均线配置。"""

    period: int = Field(..., ge=1, le=500, description="均线周期（日）")
    color: str = Field(..., pattern=r"^#[0-9a-fA-F]{6}$", description="十六进制颜色")
    enabled: bool = Field(default=True, description="是否显示")


class UserSettings(CamelModel):
    """用户个人配置。"""

    # 服务层返回 UserSettings 实例，路由层需跨模型 model_validate
    ma_configs: list[MovingAverageConfig] = Field(
        default_factory=list,
        description="K 线均线配置列表",
    )
    # None = 未设置（显示全部启用中的全球指标）；[] = 全部不显示
    tracked_index_codes: list[str] | None = Field(
        default=None,
        description="工作台/宏观页展示的跟踪指数代码列表（全球指标），缺省显示全部",
    )


class UserSettingsResponse(UserSettings):
    """用户配置响应模型。"""

    pass


class UserSettingsUpdate(UserSettings):
    """更新用户配置请求。"""

    pass


class UserResponse(CamelModel):
    """用户响应模型。"""

    id: int
    username: str
    email: str
    role: str
    is_active: bool
    status: str = "approved"
    application_note: str | None = None
    reject_reason: str | None = None
    last_login_at: datetime | None = None
    created_at: datetime
    # 功能模块权限（admin 全量；普通用户取所属组，未分组为空集=受限）
    permissions: list[str] = []
    group_name: str | None = None


class UserUpdate(CamelModel):
    """更新当前用户信息请求。"""

    email: EmailStr = Field(..., max_length=100)


class PasswordChangeRequest(CamelModel):
    """修改密码请求。"""

    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class AdminUserCreate(CamelModel):
    """后台创建用户请求。"""

    username: str = Field(..., min_length=3, max_length=50)
    email: str = Field(..., max_length=100)
    password: str = Field(..., min_length=6, max_length=100)
    role: str = Field(default="user", pattern="^(user|admin|analyst)$")
    is_active: bool = True


class AdminUserUpdate(CamelModel):
    """后台更新用户请求。"""

    username: str | None = Field(None, min_length=3, max_length=50)
    email: str | None = Field(None, max_length=100)
    role: str | None = Field(None, pattern="^(user|admin|analyst)$")
    is_active: bool | None = None
    # 约定：缺省/None = 不改动；0 = 移出组（落库 NULL，即未分组受限）
    group_id: int | None = Field(None, ge=0, description="用户组 ID；0 表示移出组")


class AdminUserResetPassword(CamelModel):
    """后台重置密码请求。"""

    password: str = Field(..., min_length=6, max_length=100)


class WatchlistItemCreate(CamelModel):
    """自选股创建请求。"""

    stock_code: str = Field(..., min_length=5, max_length=10)
    tags: list[str] | None = None
    group_id: int | None = Field(None, description="目标分组，缺省挂默认分组")
    market: str | None = Field(
        None, pattern="^(sh|sz|bj|hk)$", description="市场，缺省按代码形态/主数据推导"
    )


class WatchlistScreenshotRecognitionItem(CamelModel):
    """截图识别结果单项（已与 stock_basic 交叉校验）。"""

    stock_code: str
    stock_name: str | None = Field(None, description="识别名称；命中库内时为标准简称")
    confidence: float | None = None
    valid: bool = Field(False, description="代码/名称命中 stock_basic")
    matched_name: str | None = Field(None, description="库内标准简称（valid 时返回）")


class WatchlistScreenshotRecognitionResponse(CamelModel):
    """截图识别响应。"""

    items: list[WatchlistScreenshotRecognitionItem]


class WatchlistBatchItemCreate(CamelModel):
    """自选股批量导入单项。"""

    stock_code: str = Field(..., min_length=5, max_length=10)
    tags: list[str] | None = None


class WatchlistBatchCreate(CamelModel):
    """自选股批量导入请求：二选一指定目标分组。"""

    items: list[WatchlistBatchItemCreate] = Field(..., min_length=1, max_length=50)
    group_id: int | None = None
    new_group_name: str | None = Field(None, min_length=1, max_length=50)


class WatchlistBatchDuplicatedItem(CamelModel):
    """批量导入时已存在的股票。"""

    stock_code: str
    group_id: int | None = None
    group_name: str | None = None


class WatchlistItemResponse(CamelModel):
    """自选股响应模型。"""

    id: int
    stock_code: str
    market: str | None = None
    tags: list[str] | None = None
    note: str | None = None
    note_updated_at: datetime | None = None
    group_id: int
    created_at: datetime


class WatchlistBatchResponse(CamelModel):
    """自选股批量导入响应。"""

    created: list[WatchlistItemResponse] = []
    duplicated: list[WatchlistBatchDuplicatedItem] = []
    invalid: list[str] = []


class WatchlistGroupCreate(CamelModel):
    """自选股分组创建请求。"""

    name: str = Field(..., min_length=1, max_length=50)
    ai_review_enabled: bool = False


class WatchlistGroupUpdate(CamelModel):
    """自选股分组更新请求。"""

    name: str | None = Field(None, min_length=1, max_length=50)
    ai_review_enabled: bool | None = None


class WatchlistGroupResponse(CamelModel):
    """自选股分组响应模型。"""

    id: int
    name: str
    sort_order: int
    is_default: bool
    ai_review_enabled: bool
    created_at: datetime


class WatchlistGroupWithItemsResponse(WatchlistGroupResponse):
    """带组内股票的分组响应模型。"""

    items: list[WatchlistItemResponse] = []


class WatchlistGroupReorderRequest(CamelModel):
    """分组整体排序请求（group_ids 顺序即新顺序）。"""

    group_ids: list[int] = Field(..., min_length=1)


class WatchlistItemUpdate(CamelModel):
    """自选股部分更新请求：groupId 移动 / note 备注 / tags 标签；未传字段不动。

    note 传 null 或空白 = 清空；tags 传 [] 或 null = 清空。
    """

    group_id: int | None = None
    note: str | None = Field(None, max_length=MAX_WATCHLIST_NOTE_LENGTH)
    tags: list[str] | None = None

    @field_validator("note", mode="before")
    @classmethod
    def _strip_note(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("tags", mode="before")
    @classmethod
    def _normalize_tags(cls, value: Any) -> Any:
        if value is None or not isinstance(value, list):
            return value
        return normalize_watchlist_tags(value)
