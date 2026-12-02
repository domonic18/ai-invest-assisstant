/**
 * 交易 Agent wire 类型（与 backend/app/schemas/paper_trade.py 的
 * TradingAgentProfile / AgentOverview 系列 camelCase 对齐；docs/arch/10-simulated-trading.md）。
 */

/** 交易 Agent 注册行视图（身份/介绍/模型绑定/风控/总闸）。 */
export interface TradingAgentProfile {
  agentKey: string
  name: string
  tagline: string
  /** 绑定的 llm_config 条目 id；null = 跟随助手对话槽位。 */
  llmConfigId: number | null
  /** 绑定主条目的备用（主冷却/失效时切换）；null = 无备用。 */
  llmBackupConfigId: number | null
  /** 方法论知识源（kb_source.id）；null = 未启用方法论基座注入。 */
  methodologySourceId: number | null
  /** 单票市值 ≤ 总资产 %。 */
  riskMaxPositionPct: number
  /** 总持仓市值 ≤ 总资产 %。 */
  riskMaxTotalPct: number
  /** 单日委托笔数上限。 */
  riskMaxDailyOrders: number
  /** 盘中自主执行三态（D21，批次 8）：off 停用 / shadow 判断不下单 / active 真实执行。 */
  intradayExecMode: 'off' | 'shadow' | 'active'
  /** 盘中执行人工暂停：true 时 tick/尾盘强检完全短路（计划/复盘不受影响）。 */
  intradayPaused: boolean
  /** 盘中计划校准三态（§11.5）：off 不参与 / shadow 修正单仅留痕 / active 修正生效。 */
  calibrationMode: 'off' | 'shadow' | 'active'
  status: 'active' | 'planned' | 'disabled'
  /** 计划生成频率（daily 每交易日 / weekly 周期末 / monthly 月末，D28）。 */
  planCadence: 'daily' | 'weekly' | 'monthly'
  /** 复盘生成频率（同上）。 */
  reviewCadence: 'daily' | 'weekly' | 'monthly'
  sortOrder: number
  promptId: string
  accentColor: string
  updatedAt?: string | null
}

/** Agent 计划/复盘生成频率（D28：daily 每交易日 / weekly 周期末 / monthly 月末）。 */
export type AgentCadence = 'daily' | 'weekly' | 'monthly'

/** 交易 Agent 配置保存请求（未提供字段不变；任意状态可写，D28）。
 * status 仅接受 active/disabled——'planned' 为种子初始态，启用即置 active。 */
export interface TradingAgentProfileUpdateRequest {
  name?: string
  tagline?: string
  /** 会话人设模板换绑（D30 开放更新；须在模板清单内）。 */
  promptId?: string
  llmConfigId?: number | null
  llmBackupConfigId?: number | null
  methodologySourceId?: number | null
  riskMaxPositionPct?: number
  riskMaxTotalPct?: number
  riskMaxDailyOrders?: number
  /** 盘中自主执行三态（D21，批次 8）。 */
  intradayExecMode?: 'off' | 'shadow' | 'active'
  /** 盘中执行人工暂停开关（true = 冻结 tick/尾盘强检）。 */
  intradayPaused?: boolean
  /** 盘中计划校准三态（§11.5，影子期达标后切 active）。 */
  calibrationMode?: 'off' | 'shadow' | 'active'
  status?: 'active' | 'disabled'
  planCadence?: AgentCadence
  reviewCadence?: AgentCadence
}

/** 总览近期活动条目（计划生成/触发、复盘生成；D30 计划条目携带标的可跳转）。 */
export interface AgentActivityItem {
  kind: 'plan' | 'review'
  title: string
  detail?: string | null
  stockCode?: string | null
  stockName?: string | null
  occurredAt?: string | null
}

/** 总览「接下来」条目：后端按 cron + 交易日历算好的下次触发时刻（UTC）。 */
export interface AgentNextTask {
  task: string
  scheduledAt: string
}

/** 总览运行态（D32）：working=定时任务运行中且 cadence 今日命中；produced_today=当日已产出；idle=待命；paused=盘中执行人工冻结；off=未启用占位。 */
export type AgentRuntimeState = 'working' | 'produced_today' | 'idle' | 'paused' | 'off'

/** 总览页单 Agent 聚合：介绍卡 + 模型 + 运行态 + 当日计数 + 近期活动 + 下次任务。 */
export interface AgentOverviewItem {
  profile: TradingAgentProfile
  llmName: string | null
  runtimeState: AgentRuntimeState
  stateLabel: string | null
  accountName: string | null
  planCount: number
  selectionCount: number
  orderCount: number
  recentActivity: AgentActivityItem[]
  nextTasks: AgentNextTask[]
}

/** 总览页聚合载荷（GET /admin/trading-agent/agents）。 */
export interface AgentOverviewResponse {
  items: AgentOverviewItem[]
  generatedAt: string
}

/** 复盘周期（六档：日/周/月为定时生成；季/半年/年按需生成）。 */
export type TradingReviewPeriod = 'day' | 'week' | 'month' | 'quarter' | 'half_year' | 'year'

/** 快捷项作用域：current=本期（周期至今）/ previous=上一完整周期。 */
export type TradingReviewScope = 'current' | 'previous'

/** 周期专属板块（统一框架 + 各周期专属章节，B3）。 */
export interface ApiTradingAgentReviewSection {
  key: string
  title: string
  body: string
}

/** 系统确定性指标（LLM 只解读；null = 不可计算）。 */
export interface ApiTradingAgentReviewMetrics {
  period: TradingReviewPeriod
  startDate: string
  endDate: string
  tradingDays: number
  /** 净值数据实际覆盖区间（可能短于窗口）。 */
  coveredStart: string | null
  coveredEnd: string | null
  startValue: number | null
  endValue: number | null
  returnPct: number | null
  annualizedReturnPct: number | null
  maxDrawdownPct: number | null
  sellCount: number
  winRatePct: number | null
  profitLossRatio: number | null
  turnoverRatePct: number | null
  executionDeviationPct: number | null
  benchmarkReturnPct: number | null
  excessReturnPct: number | null
  notes: string[]
}

/** 复盘窗口入参（读取/生成/对比同口径；三形态：本期、上期、自定义区间）。 */
export interface TradingAgentReviewWindow {
  period?: TradingReviewPeriod | null
  tradeDate?: string
  scope?: TradingReviewScope
  startDate?: string
  endDate?: string
}

/** 单笔委托三层判定（selection=该不该做 / plan=计划 / execution=执行）。 */
export interface ApiTradingAgentTradeVerdict {
  clOrdId: string
  stockCode: string
  selectionVerdict: 'correct' | 'wrong' | 'neutral'
  planVerdict: 'correct' | 'wrong' | 'neutral'
  executionVerdict: 'correct' | 'wrong' | 'neutral'
  reason: string
}

/** 复盘提取的经验条目（批次 9 沉淀为 agent_memory 的直接来源）。 */
export interface ApiTradingAgentReviewExperience {
  title: string
  body: string
  memType: 'discipline' | 'method' | 'lesson'
}

/** 方法论纪律验证条目（D34：KB 纪律逐条 followed/violated/not_applicable）。 */
export interface ApiTradingAgentMethodologyCheck {
  title: string
  verdict: 'followed' | 'violated' | 'not_applicable'
  note: string
}

/** 模拟盘分层复盘（admin GET /trading-agent/review，只读缓存）。 */
export interface ApiTradingAgentReview {
  period: TradingReviewPeriod
  tradeDate: string
  overall: string
  trades: ApiTradingAgentTradeVerdict[]
  bias: string
  suggestion: string
  /** 周期专属板块（统一框架 + 各周期专属章节，B3）。 */
  sections: ApiTradingAgentReviewSection[]
  /** 盘面语境归纳（D34：基准日大盘/主线板块/情绪位置及对本周期操作的定性影响）。 */
  marketContext: string
  /** 方法论验证（D34：KB 纪律逐条结论；未绑定知识源为空数组）。 */
  methodologyCheck: ApiTradingAgentMethodologyCheck[]
  experiences: ApiTradingAgentReviewExperience[]
  /** 非空 = 已执行但空仓无复盘对象（窗口内无交易且无持仓）；null = 正常复盘。 */
  noTargetReason: string | null
  /** 系统确定性指标；B3 之前的缓存行为 null。 */
  metrics: ApiTradingAgentReviewMetrics | null
}

/** 按需生成复盘请求（三形态：period 本期 / +scope=previous 上期 / 显式区间）。 */
export interface TradingAgentReviewGenerateRequest {
  period?: TradingReviewPeriod | null
  tradeDate?: string
  scope?: TradingReviewScope
  startDate?: string
  endDate?: string
  /** true = 已有缓存也重新生成。 */
  regenerate?: boolean
}

/** 复盘生成任务派发回执（凭 logId 轮询采集日志状态）。 */
export interface TradingAgentReviewGenerateResponse {
  status: 'dispatched'
  logId: number
  celeryTaskId: string | null
}

/** 对比视图的单侧窗口（与读取/生成同口径）。 */
export interface TradingAgentReviewCompareWindow {
  period?: TradingReviewPeriod | null
  tradeDate?: string
  scope?: TradingReviewScope
  startDate?: string
  endDate?: string
}

/** 跨窗口指标对比请求（任意两个已生成窗口）。 */
export interface TradingAgentReviewCompareRequest {
  windowA: TradingAgentReviewCompareWindow
  windowB: TradingAgentReviewCompareWindow
}

/** 跨窗口等比指标对比（按等长交易日对齐，附可比性提示）。 */
export interface ApiTradingAgentReviewCompareResponse {
  windowA: ApiTradingAgentReviewMetrics
  windowB: ApiTradingAgentReviewMetrics
  alignedTradingDays: number
  note: string
}

/** 有记录日期清单（日历打点：计划日 + 各周期复盘基准日）。 */
export interface ApiTradingAgentDates {
  planDates: string[]
  reviewDates: Partial<Record<TradingReviewPeriod, string[]>>
}

/**
 * 计划状态机（active → triggered → executed / failed / expired / cancelled / invalid）。
 * pending：带 thesis_id 或 max_wait_days 的计划尾盘未触发转入跨日等待，可跨日至
 * valid_until（方案 #11 §6.2/§13），pending 仍可被盘中 tick 触发。
 */
export type TradingAgentPlanStatus =
  | 'active'
  | 'pending'
  | 'triggered'
  | 'executed'
  | 'failed'
  | 'expired'
  | 'cancelled'
  | 'invalid'

/** 交易计划条目（admin GET /trading-agent/plans 与「今日交易计划」区块）。 */
export interface ApiTradingAgentPlan {
  id: number
  planDate: string
  stockCode: string
  /** 股票名称（stock_basic 批量解析；主数据缺失为 null，前端回退代号）。 */
  stockName: string | null
  planType: 'buy' | 'sell'
  strategy: string
  buyZoneLow: number | null
  buyZoneHigh: number | null
  targetPrice: number | null
  stopLoss: number
  positionPct: number
  status: TradingAgentPlanStatus
  selectionId: number | null
  /** 截至计划日按成交聚合的持仓股数（未绑定账户/无成交为 null）。 */
  heldVolume: number | null
  basis: string
  /** 计划版本号：盘中校准 adjust 生效即自增（§11.5）。 */
  version: number
  triggeredClOrdId: string | null
  /**
   * status='invalid' 时的死单原因；pending 计划被收口为 expired 时为
   * 跨日超期/关联主张失效说明。
   */
  invalidReason: string | null
  /** 意图挂载：所属 thesis（跨日等待中的 pending 计划多有挂载）。 */
  thesisId: number | null
  /** 跨日等待截止日（pending 计划超此日未触发 → expired）。 */
  validUntil: string | null
}

/** 盘中校准修正单动作（§11.5）。 */
export type TradingAgentPlanAmendmentAction = 'maintain' | 'adjust' | 'cancel' | 'add'

/** 盘中校准修正单生效路径：applied 已生效 / shadow 影子留痕 / rejected 被硬校验拒绝。 */
export type TradingAgentPlanAmendmentStatus = 'applied' | 'shadow' | 'rejected'

/** 盘中计划校准修正单条目（计划卡校准历史展示）。 */
export interface ApiTradingAgentPlanAmendment {
  planDate: string
  /** 校准窗口：1020 早盘 / 1320 午盘。 */
  window: string
  stockCode: string
  planId: number | null
  action: TradingAgentPlanAmendmentAction
  reason: string
  newBuyZoneLow: number | null
  newBuyZoneHigh: number | null
  newTargetPrice: number | null
  newStopLoss: number | null
  newPositionPct: number | null
  status: TradingAgentPlanAmendmentStatus
  /** status='rejected' 时的拒绝原因（区间自洽/死单体检/仓位上限）。 */
  rejectReason: string | null
  /** action='add' 生效时新建计划的 id。 */
  newPlanId: number | null
  modelName: string | null
  createdAt: string
}

/** 指定日交易计划包装响应（D28：计划日 + 下一交易日执行语义 + 计划列表）。 */
export interface ApiTradingAgentPlansResponse {
  tradeDate: string
  /** tradeDate 的下一交易日（计划于此日盘中执行）；日历未覆盖为 null。 */
  nextTradeDate: string | null
  plans: ApiTradingAgentPlan[]
  /** 空仓观望原因：plans 空且非空 = 已生成但空仓观望；null = 该日未生成。 */
  standAsideReason: string | null
  /** 所选日盘中执行的计划集的制定日（空态引导跳转用）；无则 null。 */
  executingPlanDate: string | null
  /** 当日盘中校准修正单（按窗口/时间升序），计划卡校准历史展示。 */
  amendments: ApiTradingAgentPlanAmendment[]
}

/** agent 选股条目（模拟管理「Agent 自选」：AI 依据 + 置信度）。 */
export interface ApiAgentWatchlistSelectionItem {
  id: number
  stockCode: string
  reason: string
  confidence: number | null
  tradeDate: string
}

/** agent 自选分组（admin GET /trading-agent/selections；null = 尚未生成选股）。 */
export interface ApiAgentWatchlistGroupResponse {
  id: number
  name: string
  items: ApiAgentWatchlistSelectionItem[]
}

/** 单行观测的判断上下文（后端解析 JSONB 产物，键缺失为 null）。 */
export interface ApiTradingAgentObservationDecision {
  /** L1 served model 版本（判断主备切换时区分实际应答臂）。 */
  servedModel: string | null
  /** Choice 答案选中项（execute_now/wait_pullback/give_up）。 */
  choice: string | null
  confidence: number | null
  /** Noul 答案（分时形态/止损有效性，布尔）。 */
  noul: boolean | null
  /** Score 答案（盘面支持度 1-5）。 */
  score: number | null
  /** 观测窗口标记；'tail_check' = 尾盘强检行（planId 恒空）。 */
  window: string | null
}

/** 盘中执行观测条目（执行动态 Tab 行卡片，一次 tick 对一个标的的判定）。 */
export interface ApiTradingAgentObservationItem {
  id: number
  tickTime: string
  tradeDate: string
  agentKey: string
  planId: number | null
  stockCode: string
  stockName: string | null
  planType: 'buy' | 'sell' | null
  price: number | null
  changePct: number | null
  l0Verdict: 'no_action' | 'near_trigger' | 'triggered' | 'degraded' | string
  triggerReason: 'buy_zone' | 'target' | 'stop_loss' | null
  /** L0 比价细节文案（心跳/拒绝行的人话原因；触发行通常为 null）。 */
  l0Detail: string | null
  decision: ApiTradingAgentObservationDecision | null
  /** no_action 行无动作（null）；execute/wait/abandon/suppress。 */
  action: 'execute' | 'wait' | 'abandon' | 'suppress' | null
  suppressionReason: string | null
  isShadow: boolean
  clOrdId: string | null
  orderVolume: number | null
}

/** 全天口径计数（不受 significant 过滤影响，顶部统计条数据源）。 */
export interface ApiTradingAgentObservationSummary {
  totalTicks: number
  significantTicks: number
  l0VerdictCounts: Record<string, number>
  actionCounts: Record<string, number>
  suppressionCounts: Record<string, number>
}

/** 执行观测分页载荷（items 按 significant 过滤，summary 恒全天口径）。 */
export interface ApiTradingAgentObservationPage {
  tradeDate: string
  total: number
  page: number
  pageSize: number
  items: ApiTradingAgentObservationItem[]
  summary: ApiTradingAgentObservationSummary
}

/** agent 记忆类型（discipline 纪律 / method 方法 / lesson 教训）。 */
export type AgentMemoryType = 'discipline' | 'method' | 'lesson'

/** agent 记忆域（方案 #11 §4.2）：trading_discipline 交易纪律 / market_insight 市场洞察。 */
export type AgentMemoryDomain = 'trading_discipline' | 'market_insight'

/**
 * agent 记忆条目（admin GET /trading-agent/memories；active 条目注入每日计划 prompt）。
 * candidate：市场洞察候选（待转正，周度整理评估后转正或丢弃，不参与每日注入）。
 */
export interface ApiAgentMemory {
  id: number
  memType: AgentMemoryType
  title: string
  body: string
  source: 'auto' | 'manual'
  status: 'active' | 'archived' | 'candidate'
  domain: AgentMemoryDomain
  /** status='archived' 时的停用原因（周度整理自动判定或人工填写）。 */
  archivedReason: string | null
  sourceResultId: number | null
  createdAt: string
  updatedAt: string
}

/** agent 记忆编辑请求（未提供字段不变）。 */
export interface ApiAgentMemoryUpdateRequest {
  title?: string
  body?: string
  memType?: AgentMemoryType
}

/** 手动沉淀记忆请求（source='manual'，立即 active 注入次日计划）。 */
export interface ApiAgentMemoryCreateRequest {
  title: string
  body: string
  memType: AgentMemoryType
}

/** 新建交易 Agent 请求（D29 创建即 active；D34 精简：标语可不填）。 */
export interface TradingAgentCreateRequest {
  agentKey: string
  name: string
  tagline?: string | null
  promptId: string
  accentColor?: string | null
  planCadence?: AgentCadence | null
  reviewCadence?: AgentCadence | null
  llmConfigId?: number | null
  llmBackupConfigId?: number | null
  methodologySourceId?: number | null
}

/** 可用会话人设模板（prompts/agents/trading_agent_*.yaml 扫描）。 */
export interface ApiTradingAgentPromptTemplate {
  promptId: string
  label: string
}

/** Agent 自动化任务视图（cron + 状态 + 下次/最近执行）。 */
export interface ApiAgentAutomationTask {
  key: string
  label: string
  cron: string | null
  taskActive: boolean
  cadence: AgentCadence | null
  nextRunAt: string | null
  lastRunAt: string | null
  lastStatus: string | null
}

/** Agent 活跃记忆按类型计数。 */
export interface ApiAgentMemoryCounts {
  discipline: number
  method: number
  lesson: number
  activeTotal: number
}

/** Agent 能力/状态视图（工作台右栏，一屏回答「agent 靠什么工作」）。 */
export interface ApiAgentCapabilityResponse {
  profile: TradingAgentProfile
  llmName: string | null
  methodologySourceName: string | null
  skillId: string
  skillLabel: string
  skillIsSharedDefault: boolean
  memoryCounts: ApiAgentMemoryCounts
  automation: ApiAgentAutomationTask[]
  recentActivity: AgentActivityItem[]
}

/** 会话人设 YAML 原文（配置页只读浏览，D30）。 */
export interface ApiTradingAgentPromptContent {
  promptId: string
  label: string
  content: string
}

/** 方法论纪律条目（KB published 全量）。 */
export interface ApiAgentMethodologyDiscipline {
  title: string
  body: string
}

/** 方法论知识卡片条目（method/theorem/concept/case）。 */
export interface ApiAgentMethodologyPoint {
  title: string
  pointType: 'method' | 'theorem' | 'concept' | 'case' | string
  body: string
}

/** 方法论基座可视化载荷（配置页只读；null = 未绑定知识源）。 */
export interface ApiAgentMethodologyView {
  sourceId: number
  sourceName: string
  outline: string
  disciplines: ApiAgentMethodologyDiscipline[]
  points: ApiAgentMethodologyPoint[]
}

/** Agent 作业技能包可视化（配置页「作业技能」区，D30）。
 * trading 技能不进 skill 表（广场不可见），后端直读镜像 skills/<id>/ 目录。 */
export interface ApiAgentSkillFilesResponse {
  skillId: string
  skillLabel: string
  skillIsSharedDefault: boolean
  files: import('./skill').ApiSkillFile[]
  methodology: ApiAgentMethodologyView | null
}
