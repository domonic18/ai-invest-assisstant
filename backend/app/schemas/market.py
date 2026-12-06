"""市场总览（每日复盘）API 的 Pydantic schemas。"""

from datetime import date, datetime

from pydantic import Field

from app.schemas.base import CamelModel


class IndexQuoteResponse(CamelModel):
    """大盘指数行情。

    ``change``/``change_pct`` 可空：快照缺失由日 K 合成的标的（如富时A50）
    数据停更时窗口内仅一根 bar，无法推算涨跌；不可空会让单只标的
    校验失败拖垮整个指数列表（工作台 A 股指数全空事故）。
    """

    code: str
    name: str
    price: float
    change: float | None = None
    change_pct: float | None = None
    amount: float | None = None
    trend: list[float] = []


class IndexIntradayPoint(CamelModel):
    """指数分时数据点（1 分钟）。"""

    time: str
    price: float
    volume: float
    amount: float


class IndexIntradayResponse(CamelModel):
    """指数分时图（最近一个交易日的分钟级行情与量能）。"""

    code: str
    name: str
    trade_date: date
    prev_close: float
    points: list[IndexIntradayPoint]


class TurnoverComparePoint(CamelModel):
    """两市量能对比单分钟点（累计成交额，亿元）。"""

    time: str
    today: float
    prev: float
    diff: float


class TurnoverCompareResponse(CamelModel):
    """两市量能对比：当日 vs 昨日同期累计成交额曲线 + 全天预测（诊大盘口径）。

    ``forecast_amount`` 为盘中预测全天成交额（昨日全天 × 当日/昨日同期累计比），
    收盘后与当日实际总额自然重合；昨日同期基线缺失时为 None。
    """

    trade_date: date
    prev_trade_date: date | None = None
    today_amount: float | None = None
    prev_amount: float | None = None
    forecast_amount: float | None = None
    points: list[TurnoverComparePoint] = []


class IndexKlineBar(CamelModel):
    """指数 K 线单根 bar（日线或聚合周期）。"""

    date: date
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: int | None = None
    amount: float | None = None


class IndexKlineResponse(CamelModel):
    """指数多周期 K 线（日/周/月/季/年，由本地 quote_kline_stock_daily 聚合）。"""

    code: str
    name: str
    period: str
    bars: list[IndexKlineBar]


class GlobalIndexQuoteResponse(CamelModel):
    """全球指标最新快照（黄金/美元指数/美债收益率等）。"""

    index_code: str
    index_name: str
    close: float | None = None
    change_pct: float | None = None
    trade_date: date | None = None
    trend: list[float] = []


class HkGainerItem(CamelModel):
    """港股涨幅榜条目（流动性门槛过滤后，按涨跌幅降序；金额为港元）。"""

    stock_code: str
    stock_name: str
    close: float | None = None
    change_pct: float | None = None
    amount: float | None = None
    trade_date: date | None = None


class FedWatchMeeting(CamelModel):
    """单场 FOMC 会议的加息/维持/降息概率与最可能落位区间。"""

    meeting_date: date
    prob_hike: float
    prob_hold: float
    prob_cut: float
    likely_range_low: int
    likely_range_high: int


class FedWatchResponse(CamelModel):
    """CME FedWatch 官方概率快照（派生 hike/hold/cut 为纯求和口径）。"""

    as_of: date
    data_as_at: datetime
    current_range_low: int
    current_range_high: int
    meetings: list[FedWatchMeeting]


class GlobalIndexHistoryPoint(CamelModel):
    """全球指标历史走势单点（US2Y10S 为 10Y-2Y 利差衍生）。"""

    trade_date: date
    close: float


class SectorQuoteItem(CamelModel):
    """板块行情条目（行业/概念收盘快照）。"""

    sector_type: str
    sector_code: str
    sector_name: str
    close: float | None = None
    change_pct: float | None = None
    amount: float | None = None
    turnover_rate: float | None = None
    up_count: int | None = None
    down_count: int | None = None
    leader_stock_name: str | None = None


class SectorQuoteResponse(CamelModel):
    """单日板块行情快照（items 按涨跌幅降序）。"""

    trade_date: date
    items: list[SectorQuoteItem]


class MarketStatsResponse(CamelModel):
    """市场涨跌与成交统计，含情绪温度。"""

    trade_date: date
    amount: float | None = None
    prev_amount: float | None = None
    amount_change: float | None = None
    amount_change_pct: float | None = None
    up_count: int | None = None
    down_count: int | None = None
    flat_count: int | None = None
    limit_up_count: int = 0
    limit_down_count: int = 0
    broken_limit_count: int | None = None
    emotion_score: float | None = None
    emotion_label: str | None = None
    limit_up_ratio: float | None = None
    continuous_rate: float | None = None
    broken_rate: float | None = None


class LimitUpItem(CamelModel):
    """涨停股池条目。"""

    stock_code: str
    stock_name: str | None = None
    change_pct: float | None = None
    latest_price: float | None = None
    sealed_amount: float | None = None
    first_seal_time: str | None = None
    last_seal_time: str | None = None
    broken_limit_count: int | None = None
    limit_status: str | None = None
    consecutive_boards: int | None = None
    industry: str | None = None
    seal_type: str | None = None  # 一字板 / T字板 / None（开盘涨停推导）
    themes: list[str] = []  # AI 归因的题材标签（1-3 个短词）


class LimitUpGroup(CamelModel):
    """涨停复盘分组（行业分组或 AI 题材分组）。"""

    name: str  # 行业名或 AI 题材名
    count: int
    change_pct: float | None = None
    main_net_inflow: float | None = None
    reason: str | None = None  # AI 归因的涨停原因描述
    items: list[LimitUpItem] = []


class LimitUpResponse(CamelModel):
    """涨停板与连板天梯。"""

    trade_date: date
    total: int = 0
    first_board: int = 0
    continuous: int = 0
    max_boards: int | None = None
    ladder: list[LimitUpItem] = []
    items: list[LimitUpItem] = []
    groups: list[LimitUpGroup] = []
    ai_generated: bool = False  # groups 是否为 AI 题材归因分组


class LimitUpIntradayResponse(CamelModel):
    """涨停个股全天分时缩略图数据（每股 ≤60 个收盘价等距采样点）。"""

    trade_date: date
    series: dict[str, list[float]] = {}


class SectorHeatItem(CamelModel):
    """板块热力图单元。"""

    sector_name: str
    change_pct: float | None = None


class SectorFlowItem(CamelModel):
    """板块资金净流入/流出条目。"""

    sector_name: str
    main_net_inflow: float | None = None
    top_stock_name: str | None = None


class LeadingSectorItem(CamelModel):
    """领涨板块条目。"""

    sector_name: str
    change_pct: float | None = None
    limit_up_count: int = 0
    main_net_inflow: float | None = None
    top_stock_names: list[str] = []


class SectorOverviewResponse(CamelModel):
    """板块热力图 + 资金 TOP5 + 领涨板块。"""

    trade_date: date
    heatmap: list[SectorHeatItem] = []
    top_inflow: list[SectorFlowItem] = []
    top_outflow: list[SectorFlowItem] = []
    leading: list[LeadingSectorItem] = []


class WatchlistQuoteItem(CamelModel):
    """自选股实时行情。"""

    code: str
    name: str | None = None
    price: float | None = None
    change_pct: float | None = None
    amount: float | None = None
    tags: list[str] = []
    updated_at: str | None = None
    trend: list[float] = []


class MarketReviewSection(CamelModel):
    """AI 复盘的一个内容分区（key 与标题由 prompt YAML 的 sections 声明驱动）。"""

    key: str
    title: str
    content: str


class MarketReviewResponse(CamelModel):
    """AI 大盘综述（LLM 结构化输出，按分区组织）。"""

    trade_date: date
    sections: list[MarketReviewSection]
    model: str | None = None
    generated_at: datetime
    cached: bool = False
    edited: bool = False


class MarketReviewUpdateRequest(CamelModel):
    """按分区保存人工编辑后的复盘内容。"""

    trade_date: date
    section_key: str = Field(min_length=1)
    content: str = Field(min_length=1)


class MarketReviewDatesResponse(CamelModel):
    """已成功生成大盘复盘的交易日列表（升序），日历打点用。"""

    trade_dates: list[date] = []


class MarketCollectRequest(CamelModel):
    """补采指定交易日行情数据请求。"""

    trade_date: date


class CollectTaskResult(CamelModel):
    """单个采集任务的补采结果。"""

    task: str
    status: str
    items_collected: int
    errors: list[str] = []
    message: str | None = None


class RegimeDailyCheck(CamelModel):
    """日度增量核对结论（18:35 复盘进化内环第三步，只预警不转移）。"""

    trade_date: date | None = None
    stance: str | None = None
    rationale: str | None = None
    triggered_condition: str | None = None


class RegimeItem(CamelModel):
    """市场阶段行（当前/演化链通用，duration_days 锚定查询基准日）。"""

    id: int
    phase: str
    phase_label: str
    started_at: date
    status: str
    confidence: float | None = None
    evidence: dict[str, object] | None = None
    transfer_conditions: dict[str, object] | None = None
    duration_days: int = 0


class MarketRegimeResponse(CamelModel):
    """市场阶段评估（复盘页「市场阶段评估」板块数据源）。"""

    anchor_date: date | None = None
    current: RegimeItem | None = None
    history: list[RegimeItem] = []
    daily_check: RegimeDailyCheck | None = None


class PredictionLedgerItem(CamelModel):
    """预测台账行（T 日登记 → verify_date 规则结算）。"""

    id: int
    trade_date: date
    category: str
    prediction: str
    verify_date: date
    status: str
    verdict: str | None = None
    actual_outcome: str | None = None


class PredictionLedgerResponse(CamelModel):
    """预测台账分页 + 分类型滚动命中率摘要。"""

    items: list[PredictionLedgerItem] = []
    total: int = 0
    hit_rate_summary: dict[str, dict[str, int]] = {}
