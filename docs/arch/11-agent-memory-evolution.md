# Agent 记忆与自进化机制

> 终态架构方案。需求背景：2026-12-02 用户对复盘机制的系统性反馈（复盘时间尺度过于微观、
> 复盘无自我反思能力、中期交易计划被日切刷掉）。现状架构见
> [04-ai-agent.md](04-ai-agent.md) 与 [10-simulated-trading.md](10-simulated-trading.md)。

## 1. 定位与问题诊断

### 1.1 三个问题的生产证据（2026-12-02 核查）

| 问题 | 生产证据 |
|---|---|
| 中期计划被刷掉 | 11-30 复盘显示情绪温度 100、科技主线建制完整（当日适合布局回踩类计划）；12-01 交易计划 `items=[]`、账户空仓（NAV 198,441）。12-01 恰是缩量回踩日——计划的触发场景，计划却已不存在 |
| 复盘只看当日 | 11-25 至 12-01 逐日复盘全部为当日快照叙事，无任何一段把「11-25 恐慌阴跌 → 11-27 放量 +51.8% 反弹 → 11-30 情绪 100 → 12-01 缩量分化」串成整段走势；全程无集合竞价数据 |
| 复盘静态无反思 | 11-27 复盘明确写了「次日观察点：量能能否维持、沪指能否收复 MA30」，后续复盘无一回看这些预测是否兑现；另 11 月月度交易复盘查询 not_ready，分层复盘机制存在但实际未产出（待排查定时生成失败或周期边界判定问题） |

### 1.2 代码级根因

- **计划生命周期日切、零继承**：`agent_trade_plan` 按 `(agent_key, plan_date, stock_code, plan_type)` 唯一，
  无有效期字段；尾盘强检 `run_tail_check`（`backend/app/services/trading/agent_intraday_service.py:294`）
  将当日未触发 active 计划全部置 expired，设计意图即「不跨日复用」（`:371`）；次日计划生成输入
  `collect_plan_input`（`backend/app/services/trading/agent_plan_input.py:528`）不含任何前日挂起计划字段，
  prompt 亦无延续概念 → LLM 每日从零决策。
- **复盘感知单日化**：`market_review_agent.py:76` 注入的工具几乎全为单日快照，多日窗口仅
  400 根日 K 派生指标与散户近 7 日情绪；集合竞价工具 `get_auction_summary`
  （`backend/app/agent/tools/market_tools.py:148`，实现完整、默认近 5 日）只接入了助手对话子代理，
  未进入复盘 Agent 工具清单；行情侧无周/月级复盘产物（分层复盘的周/月是交易绩效复盘，非行情复盘）。
- **有存储、无反思**：交易复盘已有 `experiences → agent_memory → 次日计划注入 Top20` 的单向通道，
  但大盘复盘 Agent 完全无记忆、无「预测 vs 实际」回溯校验；方法论与提示词只能人工改。

### 1.3 统一诊断

三个问题是同一架构缺陷的三个投影：**系统是无状态流水线**——18:35 行情复盘、19:00 交易复盘、
19:30 计划生成是三个各自从零开始的孤立 LLM 调用，之间只有「当日盘面缓存」一条窄通道。
缺的是把感知、决策、学习串成闭环的**状态**：记忆系统（时间纵深）、持续市场状态（宏观锚点）、
意图层（决策连续性）、进化闭环（自我修正）。本方案不逐问题打补丁，而是补齐这四个器官。

## 2. 行业调研与技术选型

| 技术 | 核心思想 | 采纳点 |
|---|---|---|
| Letta / MemGPT + sleep-time compute | 分层记忆（core/recall/archival），Agent 通过工具自编辑记忆；闲置期由后台 Agent 异步整理记忆 | 记忆分层模型；盘后时段作为「睡眠期」挂记忆整理任务，白天决策只读 |
| FinMem（arXiv:2311.13743，金融领域最相关） | 交易 Agent 三层记忆：收益教训 → 因子洞察 → 交易教训，认知结构对齐人类交易员 | 记忆不只存交易纪律，必须扩展出**市场状态判断**域 |
| Reflexion / Voyager | 言语强化学习：act → evaluate → reflect → store；Voyager 将可验证技能沉淀为技能库复利 | 「预测登记 → 次日验证 → 归因」内环闭环；方法论 yaml 视为技能库，经人工审核进化 |
| TradingAgents（arXiv:2412.20138） | 模拟交易公司：分析师 → 多空辩论 → 交易员 → 风控辩论 | 可选增强：regime 重判与 thesis 作废采用多空辩论，对冲单次 LLM 偏置 |
| A-MEM（NeurIPS 2025）/ Mem0 | 原子笔记自主组织演化；生产级记忆生命周期（写入-更新-淘汰） | 记忆必须有过期与淘汰：市场判断类记忆随状态失效归档 |
| Self-Evolving Agents 综述（arXiv:2507.21046 / 2508.07407） | 进化维度：what（提示词/记忆/技能库/工作流/权重）× when（任务内/任务间）× how（内在/外部反馈） | 选定路径：任务间节奏（日/周/月），先进化记忆与提示词，不动模型权重 |
| 记忆机制综述（arXiv:2605.06716「Storage → Reflection → Experience」） | 记忆系统三阶段演化 | 我们已有 Storage，缺 Reflection 与 Experience 两级 |

## 3. 目标架构总览

```
                        ┌────────────────────────────────────────────────┐
                        │              进化层（Evolution Loop）            │
                        │  内环·每日：预测回溯校验 → L1 写入                │
                        │  中环·每周：进化报告（命中率/存活率/记忆有效性）     │
                        │  外环·每月：方法论修订提案 → 人工审核 → skills yaml │
                        └───────────────▲───────────────────▲────────────┘
                                        │ 反馈               │ 修订
   ┌────────────────┐          ┌───────┴────────┐   ┌──────┴─────────┐
   │  感知层          │          │  决策层          │   │  记忆层          │
   │  Market Regime  │ regime   │  Thesis（意图）   │   │  L0 工作记忆     │
   │  日复盘=增量维护  ├─────────►│  战术计划（触发）  │   │  L1 情景记忆     │
   │  周复盘=重判     │  约束    │  盘中执行         │   │  L2 语义记忆     │
   │  + 竞价/周K数据  │          │  尾盘条件过期      │   │  L3 程序记忆     │
   └────────┬───────┘          └───────┬────────┘   └───▲────────────┘
            │ 情景写入                   │ 留痕            │ 检索注入
            └──────────────►  每日 LLM 调用（复盘×2 / 计划） ─┘
                        盘后 sleep-time：L1→L2 提炼 / 去重 / 过期归档
```

## 4. 记忆层设计

### 4.1 分层模型

| 层 | 内容 | 载体 | 写入时机 | 消费方 |
|---|---|---|---|---|
| L0 工作记忆 | 当日盘面、持仓、挂起计划、竞价 | 现有 `collect_plan_input` 各字段 | 采集链路（已有） | 每日 LLM 调用 |
| L1 情景记忆 | 每日结构化判断：市场状态摘要、拐点信号、**预测登记** | 新表 `agent_prediction_ledger` + 复盘缓存行 + regime 链 | 每日复盘时登记 | 次日回溯校验、周度串联、L2 提炼 |
| L2 语义记忆 | 从 L1 提炼的规律与教训（市场洞察域 + 交易纪律域） | `agent_memory` 扩展 | 复盘沉淀（已有）+ sleep-time 提炼 | 计划生成、复盘、助手问答 |
| L3 程序记忆 | 方法论与提示词（skills yaml、KB 方法论） | 现有 skills 目录 + KB | 外环人工审核合入（git 版本化） | 所有 Agent |

### 4.2 `agent_memory` 扩展

- 新增 `domain` 字段：`market_insight`（市场判断域）/ `trading_discipline`（交易纪律域，现 discipline/method/lesson 归入此域）。
- 新增 `evidence_ref`（JSONB）：记忆条目关联的预测/交易证据，供进化报告计算「记忆有效性」。
- 检索：短期维持「domain + status + 时间窗 + TopN」结构化筛选（当前量级千条/年级，无需向量检索）；
  量级或召回需求上来后演进 pgvector 语义检索（Mem0 模式），作为独立迭代，不阻塞本期。

### 4.3 sleep-time 记忆整理（每日 19:15，新增定时任务）

- **提炼**：扫描近 N 日 L1（预测、regime 转移、复盘关键结论），将重复出现的模式提炼为 L2 候选
  （`status=candidate`），周报聚合后转正或丢弃——人工可介入。
- **去重与合并**：同义 L2 条目合并（沿用现有 `(agent_key, source_result_id, title)` 幂等键思路）。
- **过期归档**：市场判断域记忆随其依据的 regime 失效而标记 `archived`（防陈旧结论污染决策）。
- 挂在 19:00 复盘之后、19:30 计划之前，整理结果当日即可被计划生成消费。

## 5. 感知层设计：Market Regime 状态机

### 5.1 核心对象

持久化的市场状态对象（新表 `agent_market_regime`，全局单例如同市场复盘），字段：

- `phase`（结构化枚举大类）+ `phase_label`（LLM 自由表述，如「下降通道中的政策驱动放量反弹期」）
- `started_at`（进入日期）、`status`（active / superseded / invalidated）
- `evidence`（JSONB：进入证据——量能、资金、建制、情绪、技术信号，含数值与来源日期）
- `transfer_conditions`（JSONB：转移/证伪条件，如「量能连续 2 日萎缩至 1.5 万亿以下 → 退回下降通道」）
- `confidence`、`source_review_id`（产出该判定的复盘引用）、`prev_regime_id`（演化链表）

### 5.2 维护节奏

- **周度重判（主判）**：新增 `market-weekly-review` 技能，周五盘后（复用 `is_period_end` 日历门控，
  与分层复盘同模式）。输入 = 窗口内逐日复盘结构化结论串联（改 `agent_review_inputs.py`，现状只注入末日）
  + 周 K + 板块轮动路径 + 竞价序列。输出 = regime 重判（延续/转移，转移须引用证伪旧 regime 的证据）
  + 整段走势结构叙事（正是 11-25→12-01 这类尺度的复盘）。
- **日度增量维护**：`market-daily-review` 在现有六分区外新增两步——
  ① **预测回溯校验**（见 §7.1）；② **regime 增量核对**：对照当前 regime 的 transfer_conditions
  核对当日数据，输出「维持 / 触发转移预警 / 建议转移」。日度不重判，只核对。
- **月度演化史**：月末将 regime 链整理为「本月状态演化叙事」，并入月度分层复盘的行情语境。

### 5.3 数据源补齐

- 集合竞价：`get_auction_summary` 加入 `market_review_agent.py` 工具清单与 SKILL.md allowed-tools；
  日复盘量能段增加竞价量能与竞价异动分析（地量/爆量识别）。
- 多日窗口：`get_index_technical` 增加近 5/20 日量能序列与 20 日高低点位置输出（400 根日 K 已在库，纯派生）。

### 5.4 大盘复盘 Agent 的进化闭环（2026-12-02 补充：与交易 Agent 对称）

现状：`market_review_agent.py` 为 deepagents 工具循环型 Agent（LLM 自主调用 8 个工具），
但无记忆工具、无校验、无沉淀，进化只能人工改 SKILL.md / prompt.yaml。补齐四环节，
与交易 Agent 的进化闭环完全对称：

| 环节 | 交易 Agent（对照） | 大盘复盘 Agent（本方案） |
|---|---|---|
| 读（注入） | `collect_plan_input` memories Top20 硬注入 | 工具清单新增 **`get_market_memory`**（纯读、规则拼装）：当前 regime 与转移条件余量 + 市场洞察域记忆（domain=market_insight，TopN）+ 近 30 日预测分类型命中率摘要。工具循环形态下由 Agent 自主检索，比硬拼 prompt 更省 context；SKILL.md 分析流程新增「步骤 0：先调用 get_market_memory，获取市场阶段定位与历史相关经验」 |
| 自我校验 | 复盘三判定 + thesis_verdict | **预测回溯校验**（§7.1）：生成 T 日复盘时先取 T-1 预测逐条比对当日实际，输出 hit/miss/partial + 归因，进入复盘新分区与台账 |
| 写（沉淀） | 复盘 experiences → `agent_memory` | 复盘生成成功后新增**沉淀步骤**（复用 `agent_memory_service.sediment_experiences` 模式，`agent_key='market-review'`、`domain=market_insight`）：从复盘结论提炼市场洞察候选（`status=candidate`），由 19:15 整理任务统一评估转正/丢弃，人工可介入 |
| 进化（人在回路） | 方法论修订提案（外环） | 同一条外环链：预测台账分类型命中率（如拐点类持续偏低）→ 月度修订提案 → **SKILL.md / prompt.yaml** 人工审核合入（git 版本化）——Agent 的「分析流程」本身也纳入进化对象 |

要点：大盘复盘 Agent 的记忆消费以 **工具检索** 而非 prompt 注入为主（工具循环形态的自然做法）；
沉淀只产 candidate，转正决策集中在周度整理与人工，防止自我强化的偏见闭环（Agent 读自己写的
结论 → 强化同一判断 → 命中率失真）——预测台账的外部结算（规则引擎判 hit/miss）是对冲该风险的
独立证据源。

实现补记（2026-12-16）：转正机制落地为**「预测证据门」**（`memory_consolidation.promote_evidenced_candidates`，
排在过期归档之前执行）。候选在沉淀时显式引用支撑它的当日预测
（`MarketInsightItem.supporting_predictions` 下标 → 台账行 id，写入
`evidence_ref.prediction_ids`）；固化轮仅当引用的**每一条**台账行都被规则引擎结算为
`status='settled' AND verdict='hit'` 时才置 `active`（并补 `promoted_at` /
`promoted_by='prediction_evidence'` 标记键，不新增列）。任一条为 miss / partial / open /
unverifiable 或 id 查不到即不转正；未引用预测的候选只能人工转正。转正后的洞察被
`where status != 'active'` 冻结，不再被后续同标题沉淀改写。

## 6. 决策层设计：意图挂载的计划生命周期

### 6.1 三层结构

```
Thesis（战略意图）─── 为什么、依据、失效条件、有效期
   └── 战术计划 ──── 标的 + 触发条件（如回踩 M5 入场）+ 最长等待天数 + 仓位
          └── 执行 ─── 盘中 tick 触发 / 校准 amendment / 尾盘强检
```

### 6.2 数据模型

- 新表 `agent_thesis`：`agent_key`、`direction`（多/空/观望）、`scope`（市场/板块/个股）、
  `target`、`rationale`（JSONB：regime + 资金 + 建制证据）、`invalidation_conditions`（JSONB）、
  `valid_until`、`status`（active / superseded / invalidated / expired）、`invalidated_reason`（作废必须显式写理由）、`source`。
- `agent_trade_plan` 扩展：`thesis_id`（FK，可空——无意图支撑的日内计划允许存在）、
  `valid_until` / `max_wait_days`、状态机新增 `pending`（跨日等待触发）。
- 消费与过期逻辑（`agent_intraday_service.py` 改造）：
  - tick 触发范围从「plan_date == 当日 AND active」扩展为「status IN (active, pending) AND 未超 valid_until」；
  - 尾盘强检从「全部置 expired」改为**条件过期**：触发条件未失效且未到期的计划保持 pending 跨日，
    触发条件失效（如标的放量跌破关键位、thesis 被证伪）或超 max_wait_days 才置 expired；
  - 每日开盘前对挂起计划做一次触发条件有效性预检（防止结构性脱锚死单跨日残留）。

### 6.3 每日计划生成流程（19:30，`collect_plan_input` + prompt 改造）

输入新增：当前 regime（含 transfer_conditions）、挂起 thesis 及其计划（标的、触发条件、当初依据、
已等待天数、现价与触发位距离）、`agent_memory` 双域记忆、多日行情锚点（price_anchors 6 根 → 20 根 + 周线位）、竞价序列。

生成流程改为三步（同一次结构化输出内完成）：

1. **regime 复核**：确认或预警转移（与 18:35 复盘结论互证）；
2. **thesis 生命周期管理**：对每个挂起 thesis 输出 延续 / 作废（必须给理由，落 `invalidated_reason`）；
3. **战术计划**：在存续 thesis 下新增/调整触发计划；新 thesis 需完整依据与失效条件。

prompt 增加「计划延续性」纪律：默认继承，作废必须显式理由——消灭「每日从零决策」。

### 6.4 交易复盘（19:00）联动

- 复盘对象从「当日成交」扩展为「当日 thesis 与计划全景」：挂起计划为何未触发、触发计划质量、
  作废 thesis 的理由是否事后成立；
- 每笔计划的 selection/plan/execution 三判定（已有）增加第四维 **thesis_verdict**（意图质量）。

## 7. 进化层设计：三环闭环

### 7.1 内环（每日，全自动）——预测回溯校验

- 生成 T 日复盘时，先取 T-1 复盘的「次日观察点 / 预测登记」，逐条对照 T 日实际数据，
  输出 `hit / miss / partial / unverifiable` + 归因一句话，写入 `agent_prediction_ledger`。
- 预测登记结构化（新表 `agent_prediction_ledger`）：`trade_date`、`prediction`（事件/方向/指标阈值）、
  `verify_window`（1d/3d/5d）、`verify_criteria`、`status`、`actual_outcome`、`related_regime_id`、`review_ref`。
- 作用：复盘文本从「 opinions 」变成「可验证的 commitments」——这是自我进化的最小闭环，也是
  问题 2 的直接回应。

### 7.2 中环（每周，全自动）——进化报告

新增周度「复盘的复盘」（挂在周度行情复盘之后，产出并入分层周复盘的新分区 `evolution_report`）：

- 预测命中率（滚动 4 周，按预测类型分解：量能类 / 拐点类 / 情绪类——暴露系统性盲区）；
- thesis 质量：存活率、触发率、作废理由分布、作废事后成立率；
- **记忆有效性**：哪些 L2 条目被注入后对应的决策结果更好（evidence_ref 关联统计），低效条目降权；
- 输出修订建议清单（供外环）。

### 7.3 外环（每月，人在回路）——方法论修订

- 月度聚合进化报告 → LLM 产出方法论/提示词修订提案（每条必须引用高频偏差证据，diff 形式呈现）；
- 人工在审核后台批准/驳回/改写 → 合入 skills yaml（git 版本化，可回滚）；
- **红线：Agent 永不自动修改自己的提示词与方法论**。生产资金系统，程序记忆的进化必须人在回路。

## 8. 机制应用映射（哪些 Agent / 功能 / 场景）

| 机制 | 应用于 | 场景说明 |
|---|---|---|
| L1 预测登记与回溯 | 大盘复盘 Agent（登记+回溯）、交易复盘 Agent（计划预期 vs 实际） | 每日 18:35 / 19:00 |
| Market Regime | 大盘复盘（增量核对）、周度行情复盘（重判）、交易计划（输入约束）、交易复盘（语境）、web 市场状态页 | 所有决策的宏观锚点 |
| Thesis 生命周期 | 交易计划 Agent（生成/续期/作废）、盘中校准与 tick（触发/失效监控）、尾盘强检（条件过期）、交易复盘（thesis_verdict） | 中期计划连续性 |
| L2 双域记忆 | 交易复盘（沉淀）、交易计划与行情复盘（注入）、助手对话（问答引用） | 市场洞察 + 交易纪律 |
| sleep-time 整理 | 新增 19:15 定时任务 | 盘后低峰，当日生效 |
| 内环回溯 | 大盘/交易复盘内置步骤 | 每日 |
| 中环进化报告 | 分层周复盘新分区 | 每周五盘后 |
| 外环修订提案 | 审核后台（admin）、方法论 KB、skills yaml | 每月，人工审核 |
| 多空辩论（可选，P3） | 周度 regime 重判、thesis 作废决策 | 对冲单次 LLM 偏置，双份独立生成+辩论收敛 |
| 竞价数据 | 大盘复盘（量能段）、交易计划（开盘语境）、助手对话（已有） | 感知补齐 |

不改变的部分：涨停归因、异动归因、个股每日分析、自选识别等技能保持只读消费；
助手对话子代理作为记忆/regime 的问答入口复用现有注入模式。

## 9. 功能呈现与可观测性

### 9.1 前端功能与页面设计

呈现原则（2026-12-02 用户反馈修订）：**机制在后端系统性重构，概念不进 UI**——
不新建独立路由页、不引入「战略意图 / 进化报告」等新概念，一切呈现挂靠现有页面与 tab，
信息密度与交互习惯对齐现状。HTML 设计稿见 `docs/prototypes/`（index.html 分组
「智能体 · 记忆与自进化」），共 4 份：

| # | 呈现 | 挂载 | 设计稿 | 权限 |
|---|---|---|---|---|
| 1 | 市场阶段评估 + 预测台账 | 每日复盘页 `/review`：新增「市场阶段评估」板块、「昨日预测回看」摘要条与「预测台账」tab | `prototypes/daily-review-enhanced.html` | 全员 |
| 2 | 跨日等待计划 | 交易 Agent「计划」tab：状态机新增「等待中」，展示等待进度与失效原因 | `prototypes/plan-enhanced.html` | admin |
| 3 | 经验列表增强 | 交易 Agent「记忆」tab（现有经验总结）：市场洞察域 / 待转正状态 / 被引用与有效性统计 | `prototypes/memory-enhanced.html` | admin |
| 4 | 机制运行监控 | 交易 Agent 新增「运行监控」tab：链路应跑 vs 实跑、健康指标、异常与待办（含修订提案审核） | `prototypes/agent-ops-monitor.html` | admin |

各设计稿要点：

**1）每日复盘页（不新建页面）。** 「市场阶段评估」为置于 AI 大盘综述上方的一张紧凑卡：
当前阶段一句话 + 关键条件余量刻度（量能 vs 阈值、指数 vs 均线）+ 阶段变化条件，历史阶段折叠。
「昨日预测回看」为一行摘要（✓/✗/◐ chips + 命中计数，可展开逐条归因）；
「预测台账」tab 承接逐条登记与结算（按类型命中率分解，暴露系统性盲区）。
复盘六分区结构不变，技术面分区末尾增加阶段核对对照；量能段接入集合竞价数据。

**2）计划 tab（不引入「战略意图」概念）。** 用户视角始终是「计划」：状态分色新增
「等待中（跨日）」；等待中的计划显示等待条件、现价距触发距离、已等待 N/M 日；
失效/超期计划在卡内显示「失效原因」（后端 thesis 作废理由的 UI 投影，不出现 thesis 字样）。
日期轴语义从「制定→执行」扩展为「制定→等待→执行」。§6 三层机制仅存在于后端。

**3）记忆 tab（与现有经验融合，不拆分呈现）。** 「记忆」= 现有「经验总结」（agent_memory
表）同一列表的扩展：新增「市场洞察」域标签（筛选维度）、「待转正」状态（周度整理候选，
周五自动评估）、来源新增「周度整理」、每条尾部「被引用 N 次 · 有效性 ▲/▼」轻统计。
L1 情景不单独做 UI（复盘历史与预测台账即其载体，可回链）；L3 方法论版本史归技能配置管理。

**4）运行监控 tab（机制运行可观测，非「进化报告」页）。** 三块：
① 盘后链路应跑 vs 实跑时间线（16:00 同步 → 18:35 复盘[含预测回溯/阶段核对] → 19:00 复盘 →
19:15 记忆整理 → 19:30 计划生成[含延续检查] → 尾盘条件检查；缺失即红色告警——
直接回应 11 月月报 not_ready 无人发现的教训）；
② 机制健康指标卡（预测登记覆盖率 / 命中率 / 等待中与超期计划数 / 经验引用率 / 生成成功率）；
③ 异常与待办列表，内嵌提示词修订提案审核卡（diff + 批准/驳回/改写，人工触发合入）。
周期性质量分析（命中率趋势、偏差归因）并入分层复盘的周/月分区，不设独立页面。


### 9.2 系统可观测（ops）

- **指标（metrics，接入现有监控口径）**：
  - 进化健康：预测登记覆盖率、回溯校验及时率、预测命中率（分类型）、regime 平均存活天数；
  - 决策健康：thesis 触发率、跨日存活计划数、pending 超期数（僵尸率）、作废事后成立率；
  - 记忆健康：记忆注入数/条、注入后引用率、L2 candidate 转正率、过期归档率；
  - 任务健康：各复盘生成成功率与延迟、记忆整理任务成功率（对齐 11 月月报 not_ready 的教训）。
- **告警**：复盘/进化任务 not_ready 或失败（当天必须有复盘，缺失即告警）、thesis 超 valid_until 未处理、
  pending 计划超 max_wait_days、regime 超过 N 个交易日未重判。
- **审计与可重放**：每次 LLM 决策的**完整输入快照**落库（现有 `input_hash` 缓存键之外保留原文快照表，
  保留策略 90 天滚动）。任何一次计划/复盘都可回答「当时 Agent 看到了什么、依据哪条记忆、哪个 regime」——
  这既是排障基础，也是外环修订提案的证据链来源。沿用 `paper_trade_exec_observation` 式追加留痕惯例。

## 10. 数据模型与代码变更汇总

| 变更 | 对象 | 说明 |
|---|---|---|
| 新表 | `agent_market_regime` | 市场状态机，链式演化，全局单例 |
| 新表 | `agent_prediction_ledger` | 预测登记与验证，幂等键 `(trade_date, prediction_hash)` |
| 新表 | `agent_thesis` | 战略意图，作废必须显式理由 |
| 新表 | `agent_llm_input_snapshot` | LLM 决策输入快照（审计/可重放），90 天滚动 |
| 改表 | `agent_trade_plan` | + `thesis_id` / `valid_until` / `max_wait_days`；状态机 + `pending`；消费与尾盘过期逻辑改造 |
| 改表 | `agent_memory` | + `domain` / `evidence_ref` |
| 改逻辑 | `agent_plan_input.py` / `agent_plan_service.py` / `agent_intraday_service.py` / `market_review_agent.py`（+`get_market_memory` 工具与沉淀步骤，§5.4）/ `agent_review_generate.py` / `agent_review_inputs.py` / `market_review_generator.py`（复盘后沉淀调用） | 对应 §5-§7 |
| 新技能 | `skills/market-weekly-review/` | 周度行情复盘（regime 重判） |
| 新定时 | 19:15 记忆整理；周五盘后周度行情复盘；月末外环提案生成 | 接入 `collector_task` 声明式调度 |
| web 端 | **无新路由**：`/review` 增「市场阶段评估」板块、预测回看摘要条与「预测台账」tab；`/trading-agent/:agentKey` 计划 tab 增「等待中」状态与失效原因、记忆 tab 轻量增强、新增「运行监控」tab | 设计稿见 §9.1（4 份） |

## 11. 调度时序（改造后）

```
交易日                     任务                          改造点
16:00  paper-trade-sync                                  —
16:30  涨停归因                                           —
17:45  异动归因                                           —
18:35  大盘复盘                  + 预测回溯校验 + regime 增量核对 + 竞价/多日窗口注入
19:00  交易复盘                  + thesis 全景复盘 + thesis_verdict + 计划预期登记
19:15  记忆整理（新增）            sleep-time：L1→L2 提炼 / 去重 / 过期归档
19:30  交易计划                  输入重构；三步流程：regime 复核 → thesis 生命周期 → 战术计划
盘中   tick 循环                 pending 计划触发检查 + thesis 失效条件监控
14:50  尾盘强检                  条件过期（替代全量 expired）
周五盘后  周度行情复盘（新增）      regime 重判 + 逐日结论串联 + 进化报告（并入分层周复盘）
月末      月度 regime 演化史       + 方法论修订提案（外环，人工审核）
```

## 12. 实施路线与验收

| 阶段 | 内容 | 验收标准 |
|---|---|---|
| Phase 1 记忆与反思 | 预测登记表 + 内环回溯校验 + agent_memory 扩展 + 输入快照 + 记忆整理任务 + 复盘 not_ready 告警 | 连续 20 个交易日预测登记覆盖率 100%；回溯校验无滞后；月报缺失类告警上线 |
| Phase 2 状态与生命周期 | regime 状态机 + 周度行情复盘 + thesis 表 + 计划 pending/valid_until + 计划输入与流程重构 + 竞价接入 | 用 11-30→12-01 历史场景回放验证：回踩类计划在回踩日存活并可触发；跨日计划不再凭空消失 |
| Phase 3 进化外环 | 周度进化报告 + 记忆有效性统计 + 修订提案审核流 +（可选）多空辩论 | 首份方法论修订提案走完人工审核闭环；记忆有效性统计可用 |

依赖关系：Phase 2 依赖 Phase 1 的预测登记（regime 转移证据）与输入快照（回放验证）；
Phase 3 依赖前两者的数据积累（约一个季度后见效）。Phase 1 独立有价值：即使不动计划机制，
预测回溯也会立刻让复盘从静态变为可验证。

## 13. 设计原则与风险

- **人在回路红线**：L3 程序记忆（方法论/提示词）的修改永远经人工审核；Agent 可提案、不可自改。
- **可验证性**：每条记忆/预测/thesis 携带证据引用与验证状态；进化结论必须可追溯到原始输入快照。
- **成本受控**：sleep-time 与周/月复盘安排在盘后低峰；每日新增 LLM 调用 ≤ 2 次（记忆整理可规则化为主、
  LLM 为辅）；记忆检索先用结构化筛选不上向量库。
- **防退化**：skills yaml 走 git 版本化，修订提案可 diff 可回滚；记忆整理任务失败不阻塞主链路（降级为跳过）。
- **渐进迁移**：`agent_trade_plan` 状态机扩展保持向后兼容——无 thesis_id 的计划行为不变（视为日内计划），
  pending 仅对显式声明了 valid_until/max_wait_days 的计划生效。
- 本方案不构成投资建议；Agent 判断质量的可观测化（§9）本身就是对「机械输出被误当投资建议」的防线。
