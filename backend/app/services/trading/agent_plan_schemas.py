"""每日计划 LLM 契约类型（结构化输出 schema + 生成结果）。

独立成模块以便 ``agent_plan_service``（编排）/ ``agent_plan_input``（输入
组装）/ ``agent_plan_persist``（落库）三方共享，避免相互依赖。结构化输出
字段全 required（禁默认值铁律：带默认值不进 JSON Schema required，LLM 会
静默省略）。
"""

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class PlanSelectionItem(BaseModel):
    """选股条目（字段禁默认值——LLM 必须对每项显式表态）。"""

    stock_code: str
    reason: str
    confidence: float | None


class PlanTradePlanItem(BaseModel):
    """交易计划条目（buy 必填买点区间；sell 必填止盈；两类均必填止损）。

    跨日存续（方案 #11 §6.2）：thesis_ref 挂战略意图（引用既有 thesis_id 的
    字符串形式或 theses[].ref）；max_wait_days 声明最长等待交易日数——两者
    显式输出 null 即日内计划（与历史行为完全一致，兼容红线）。
    """

    stock_code: str
    plan_type: Literal["buy", "sell"]
    strategy: str
    buy_zone_low: float | None
    buy_zone_high: float | None
    target_price: float | None
    stop_loss: float
    position_pct: float
    basis: str
    thesis_ref: str | None
    max_wait_days: int | None

    @field_validator("plan_type", mode="before")
    @classmethod
    def _normalize_plan_type(cls, value: Any) -> Any:
        """边界归一：中文计划类型（买入/卖出）映射回白名单字面量。"""
        if isinstance(value, str):
            mapping = {"买入": "buy", "开仓": "buy", "卖出": "sell", "清仓": "sell"}
            return mapping.get(value.strip(), value)
        return value


class RegimeCheckReview(BaseModel):
    """第一步 regime 复核结论（与 18:35 日度核对互证，不直接改 regime 状态）。"""

    stance: Literal["maintain", "warn", "suggest_transfer", "suggest_entry"]
    rationale: str


class ThesisReviewItem(BaseModel):
    """第二步：对一条挂起 thesis 的生命周期表态（延续 / 作废，作废理由必填）。"""

    thesis_id: int
    action: Literal["maintain", "invalidate"]
    reason: str


class ThesisDraftItem(BaseModel):
    """新建 thesis 草稿（第三步战术计划的前置意图，ref 供 plans.thesis_ref 引用）。"""

    ref: str = Field(description="草稿引用键（如 new-1），供 plans[].thesis_ref 引用")
    direction: Literal["long", "short", "neutral"]
    scope: Literal["market", "sector", "stock"]
    target: str | None = Field(description="板块名或个股代码；scope=market 时为 null")
    thesis: str = Field(description="主张陈述：为什么、预期路径")
    rationale: str = Field(description="依据：regime + 资金/建制证据（引用输入数据）")
    invalidation_conditions: list[str] = Field(description="失效条件清单（逐条可核对）")
    valid_until: str | None = Field(description="有效期截止日 ISO 日期；无则 null")
    max_wait_days: int | None = Field(description="最长等待交易日数；无则 null")


class AgentDailyPlanContent(BaseModel):
    """每日计划结构化输出契约（ai_analysis_result.structured_output 形状）。

    三步流程（方案 #11 §6.3）：regime 复核 → thesis 生命周期 → 战术计划，
    同一次结构化输出内完成；计划延续性纪律「默认继承，作废必须显式理由」。
    新增字段全 required（禁默认值铁律）；契约上线前的旧缓存快照由
    ``agent_plan_service._load_cached`` 补键兼容。
    """

    trade_date: str
    regime_check: RegimeCheckReview
    thesis_reviews: list[ThesisReviewItem]
    theses: list[ThesisDraftItem]
    selections: list[PlanSelectionItem]
    plans: list[PlanTradePlanItem]
    stand_aside_reason: str | None = Field(
        description="空仓观望原因：selections 与 plans 均为空时必填（如大盘系统性风险、"
        "无符合纪律的标的）；任一非空时必须为 null"
    )

    @model_validator(mode="after")
    def _require_stand_aside_when_empty(self) -> "AgentDailyPlanContent":
        """空仓必答约束：双空且原因空白即违约（ValidationError 触发结构化
        输出换法重试）；有任一选股/计划时原因应为 null，不强校验（宽容
        LLM 冗余输出）。新增字段前的旧缓存快照由加载点补键兼容。"""
        if (
            not self.selections
            and not self.plans
            and not (self.stand_aside_reason or "").strip()
        ):
            raise ValueError(
                "selections 与 plans 均为空时必须给出 stand_aside_reason"
                "（空仓观望原因），不许只交空数组"
            )
        return self

    @model_validator(mode="after")
    def _theses_refs_unique(self) -> "AgentDailyPlanContent":
        """新建 thesis 的 ref 不得重复（plans.thesis_ref 引用的唯一性前提）。"""
        refs = [t.ref for t in self.theses]
        if len(refs) != len(set(refs)):
            raise ValueError("theses[].ref 存在重复引用键")
        return self


@dataclass(slots=True)
class PlanGenerateResult:
    """生成结果：内容 + 是否缓存命中 + 剔除明细（任务 metadata 用）。"""

    content: AgentDailyPlanContent
    cached: bool
    dropped_codes: list[str]


class PlanCalibrationItem(BaseModel):
    """计划修正单条目（§11.5；字段禁默认值——逐计划显式表态，含 maintain）。

    ``action='add'`` 时 ``plan_type``/``new_stop_loss``/``new_position_pct``
    必填、buy 另需买点区间；其余动作新值字段显式输出 null。"""
    # 展示层映射唯一真相源见前端 calibrationMeta；此处白名单即 schema 契约
    action: Literal["maintain", "adjust", "cancel", "add"]
    stock_code: str
    reason: str
    plan_type: Literal["buy", "sell"] | None
    new_buy_zone_low: float | None
    new_buy_zone_high: float | None
    new_target_price: float | None
    new_stop_loss: float | None
    new_position_pct: float | None
    strategy: str | None


class PlanCalibrationContent(BaseModel):
    """盘中校准结构化输出契约（agent_trade_plan_amendment.raw 形状）。"""

    trade_date: str
    amendments: list[PlanCalibrationItem]
