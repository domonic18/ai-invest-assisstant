# Agent 记忆与自进化 · 开发计划（2026-12-02）

> 方案真源：[`docs/arch/11-agent-memory-evolution.md`](../arch/11-agent-memory-evolution.md)
> （诊断 / 选型 / 目标架构 / 数据模型 / 调度时序 / 验收标准，均以该文档为准）。
> 本文档只维护**实施级**工作包分解、文件落点与提交切分，不重复方案论证。
> 前端设计稿：[`docs/prototypes/`](../prototypes/index.html) 分组「智能体 · 记忆与自进化」共 4 份。

## 1. 阶段划分

| 阶段 | 主题 | 依赖 | 验收（对照 arch §12） |
|---|---|---|---|
| Phase 1 记忆与反思 | 预测台账 + 内环回溯 + 记忆域扩展 + 输入快照 + 记忆整理任务 + not_ready 告警 | 无 | 连续 20 个交易日预测登记覆盖率 100%；回溯校验无滞后；月报缺失类告警上线 |
| Phase 2 状态与生命周期 | regime 状态机 + 周度行情复盘 + thesis + 计划 pending/valid_until + 三步生成流程 + 竞价接入 | P1 预测登记、输入快照 | 11-30→12-01 场景回放：回踩类计划在回踩日存活并可触发 |
| Phase 3 进化外环 | 周度进化统计 + 记忆有效性 + 修订提案审核流 +（可选）多空辩论 | P1+P2 数据积累（约一季度） | 首份修订提案走完人工审核闭环 |

节奏：单人 1~2 周/迭代惯例下，Phase 1 ≈ 迭代 29（本文档），Phase 2 ≈ 迭代 30，Phase 3 视数据积累排期。
Web 呈现（§9.1 四份设计稿对应的前端 + 查询 API）归 Phase 2 交付——Phase 1 的可观测以
collector_log / DB 为准，不阻塞机制上线。

## 2. Phase 1 工作包（本迭代实施）

### W1 数据模型与迁移

| 落点 | 内容 |
|---|---|
| `backend/app/models/agent_evolution.py`（新） | `AgentPredictionLedger`（预测台账）、`AgentLLMInputSnapshot`（输入快照） |
| `backend/app/models/agent_trading.py` | `AgentMemory` + `domain`（market_insight / trading_discipline，默认后者）/ `evidence_ref`（JSONB） |
| `docker/database/migrations/20261202a_agent_evolution.sql`（新） | 建两表 + agent_memory 加列（IF NOT EXISTS）+ 索引；collector_task 种子 `memory_consolidation_1915`（`15 19 * * 1-5`，ON CONFLICT DO NOTHING） |
| `backend/app/models/__init__.py` | 导出新模型 |

幂等键：台账 `(trade_date, input_hash)`；快照无唯一键（追加审计）。结算查询索引 `(status, verify_date)`。

### W2 预测登记与内环回溯（18:35 复盘链路）

| 落点 | 内容 |
|---|---|
| `backend/app/services/trading/prediction_ledger.py`（新） | `settle_due_predictions`（规则引擎结算 open 且到期行）+ `register_predictions`（复盘文本 → 结构化预测登记）+ `run_daily_loop`（先结算后登记，供复盘服务调用） |
| `backend/app/services/trading/prediction_metrics.py`（新） | 指标解析器（DSL → T 日实际值）：指数收盘 vs MA(n)、量能绝对值/环比、涨停家数、散户情绪温度；解析失败 → `unverifiable` |
| `backend/app/services/trading/agent_review_experiences.py` 或就近 | 复盘生成成功后同步沉淀**市场洞察候选**（`agent_key='market-review'`、`domain='market_insight'`、`status='candidate'`，复用 sediment 幂等模式） |
| `backend/app/services/review/market_review_generator.py` | `_persist` 成功后调用 `run_daily_loop`；**失败只告警不阻塞复盘主链路** |

- 提取与洞察沉淀**合并为一次 LLM 结构化调用**（输入=当日分区文本，输出=预测数组+洞察数组），
  日增量 LLM 调用 ≤1 次（结算为纯规则，无 LLM）。
- 结算 DSL（criteria JSONB）：`{"metric": str, "params": {...}, "op": ">="|"<="|…, "value": num}`；
  LLM 只允许产 DSL 可表达的 criteria，否则 criteria=null → 登记 `unverifiable`（保覆盖、不虚报命中）。
- 契约要求每次复盘至少登记 1 条预测；「确无可验证预测」为显式空 + 理由（覆盖率按「流程执行成功」计）。

### W3 LLM 输入快照（审计 / 可重放）

| 落点 | 内容 |
|---|---|
| `backend/app/services/trading/agent_llm_snapshot.py`（新） | `record_snapshot`（追加写）+ `purge_before`（90 天滚动） |
| `backend/app/agent/skills/market_review_agent.py` | run_skill 成功后快照（system_prompt + user_prompt + 分区输出 + model + latency） |
| `backend/app/services/trading/agent_plan_service.py` | `_run_llm` 成功后快照（复用现成 `prompt_out`/`meta_out`） |

### W4 19:15 记忆整理 + 盘后链路检查（sleep-time）

| 落点 | 内容 |
|---|---|
| `backend/app/services/trading/memory_consolidation.py`（新） | ① candidate 过期归档（超 N 天未转正 → archived + 原因）；② 同义候选合并（标题归一化精确匹配，近义合并留 Phase 3）；③ 快照 90 天清理；④ **盘后链路应跑 vs 实跑检查**（当日 market-daily-review / paper-trade-review / 各 agent daily-plan 产出缺失清单） |
| `backend/collector/spiders/memory_consolidation.py`（新） | 交易日门控（SKIPPED）；链路缺项 → CollectResult FAILED（进 collector_log / 死信，现有采集健康监测直接可见——月报 not_ready 类问题的告警通道） |

### W5 任务注册

| 落点 | 内容 |
|---|---|
| `backend/collector/runtime/specs/trading.py` | TaskSpec `memory-consolidation`（internal，queue=batch，run_params=trade_date） |
| `backend/collector/runtime/registry.py` | SPECS 聚合（若 specs 模块自动汇总则零改动） |

### W6 测试与验收

- 单测：结算 DSL 各指标（hit/miss/partial/unverifiable）、登记幂等、候选归档/合并、快照清理、链路检查缺项判定。
- 既有链路回归：market review / plan 生成相关单测全绿。
- 门槛：backend `pytest` / `mypy` / `ruff` 全绿；`scripts/check_migration_idempotency.py` 通过。

## 3. Phase 2 工作包（迭代 30 实施细化）

### W1 数据模型与迁移

| 落点 | 内容 |
|---|---|
| `backend/app/models/agent_evolution.py` | `AgentMarketRegime`（phase/phase_label/started_at/status/evidence/transfer_conditions/confidence/source_review_id/prev_regime_id；partial unique 保证全局单 active）、`AgentThesis`（agent_key/direction/scope/target/rationale/invalidation_conditions/valid_until/status/invalidated_reason/source） |
| `backend/app/models/agent_trading.py` | `AgentTradePlan` 扩列：`thesis_id`（可空）、`valid_until`、`max_wait_days`；状态机 docstring 增 `pending`（服务层维护，不加 DB CHECK，向后兼容） |
| `docker/database/migrations/20261202b_agent_regime_thesis.sql` | 两张新表 + trade_plan 扩列 + 索引（expand-only 幂等）；collector_task 种子：`market_weekly_review_fri`（周五 `10 20 * * 5`）、`agent_plan_preopen`（`26 9 * * 1-5`） |

### W2 Regime 服务与日度增量核对

| 落点 | 内容 |
|---|---|
| `backend/app/services/trading/market_regime.py`（新） | `current_regime` / `apply_weekly_decision`（重判落库：maintain 更新 confidence，transfer 置 superseded + 新建 active 行）/ `daily_check`（对照 transfer_conditions 的结构化核对，写 `ai_analysis_result` skill_id=`market-regime-check`，输出 maintain/warn/suggest_transfer） |
| `backend/app/services/trading/prediction_ledger.py` | `run_daily_loop` 增第三步 `regime_check`（同 fail-soft 约定；量能/广度等事实输入复用 `prediction_metrics` 数据源） |

- 日度**只核对不重判**（arch §5.2）：LLM 输入 = 当前 regime + transfer_conditions + 当日核心事实，输出 stance + 理由；周度重判才改状态。

### W3 get_market_memory 工具

| 落点 | 内容 |
|---|---|
| `backend/app/agent/tools/market_tools.py` | 新增 `get_market_memory`：纯读规则拼装 = 当前 regime（phase/存续天数/转移条件余量）+ market_insight 域 active 记忆 TopN + 近 30 日预测分类型命中率摘要 |
| `backend/app/agent/skills/market_review_agent.py` | 工具清单注册 |
| `skills/market-daily-review/SKILL.md` | allowed-tools 增补 + 分析流程「步骤 0：先调用 get_market_memory」 |

### W4 Thesis 生命周期与计划跨日存续

| 落点 | 内容 |
|---|---|
| `backend/app/services/trading/agent_thesis_service.py`（新） | `active_theses` / `expire_overdue`（valid_until 过期 → expired）/ `invalidate`（必须显式理由） |
| `backend/app/services/trading/agent_intraday_service.py` | tick 触发范围扩为 `status IN (active, pending) AND 未超 valid_until`；尾盘强检改**条件过期**：带 thesis/max_wait_days 的计划未触发 → `pending`（valid_until = plan_date + max_wait_days），纯日内计划行为不变 |
| `backend/app/services/trading/agent_plan_preopen.py`（新） | 开盘前预检（确定性规则，无 LLM）：超 valid_until / 关联 thesis 已失效的挂起计划 → expired + 理由 |
| `backend/collector/spiders/agent_plan_preopen.py`（新）+ specs | TaskSpec `agent-plan-preopen`（internal，09:26） |

- 兼容红线（arch §13）：无 thesis_id / 无 max_wait_days 的计划一律视为日内计划，行为与现状完全一致。

### W5 19:30 计划生成三步流程 + 输入重构

| 落点 | 内容 |
|---|---|
| `backend/app/services/trading/agent_plan_input.py` | 新增输入区块：当前 regime、挂起 thesis 及其计划全景（标的/触发条件/已等待天数/现价距离）、竞价序列（5 日）、price_anchors 6 根 → 20 根 + 20 日高低点位；`_active_memories` 增 domain 列（双域各自配额注入） |
| `skills/trading-default/prompt.yaml`（及其余 trading-*） | system_prompt 增三步纪律：① regime 复核（与 18:35 互证）② thesis 生命周期（延续/作废必须显式理由）③ 战术计划（默认继承、作废必须理由）；输出契约增 regime_check / thesis_reviews / theses 块，plan 增 thesis_ref / max_wait_days |
| `backend/app/services/trading/agent_plan_service.py` | 输出契约扩展解析：thesis 落库（新建/延续/作废写 invalidated_reason）、plan 挂 thesis_id 与 valid_until，regime_check 结论与 18:35 核对互证留痕 |

### W6 周度行情复盘（周五盘后）

| 落点 | 内容 |
|---|---|
| `skills/market-weekly-review/`（新） | SKILL.md + prompt.yaml：输入=窗口逐日复盘结构化结论串联 + 周 K + 板块轮动 + 竞价序列；输出两分区 = regime 重判（延续/转移，转移须引用证伪证据 + 新 transfer_conditions）+ 走势结构叙事 |
| `backend/app/services/review/market_weekly_review_generator.py`（新） | 输入串联（改用窗口内逐日 market-daily-review 的 structured_output）、调用、落库（ai_analysis_result skill_id=`market-weekly-review`）、regime 决策交 `market_regime.apply_weekly_decision` |
| `backend/collector/spiders/market_weekly_review.py`（新）+ specs | TaskSpec `market-weekly-review`（internal，queue=heavy，`is_last_trading_day_of_week` 门控非周期末 SKIPPED） |

### W7 查询 API 与前端（挂现有页，无新路由）

| 落点 | 内容 |
|---|---|
| `backend/app/api/v1/market.py` | `GET /market/regime`（当前 + 近期演化链 + 当日核对 stance）、`GET /market/predictions`（台账分页 + 分类型命中率摘要）——复盘页全员可读 |
| `web/src/pages/Dashboard`（复盘页） | 「市场阶段评估」板块（当前 regime + 存续天数 + 转移条件 + 当日核对 stance）、「昨日预测回看」摘要条、预测台账 tab |
| `web/src/pages/TradingAgent/PlanPanel.tsx` | 「等待中」状态徽标 + valid_until / 已等待天数展示 |
| `web/src/pages/TradingAgent/AgentMemoryPanel.tsx` | 域（交易纪律 / 市场洞察）筛选与标注 |

- 运行监控 tab 最小版（进化链路当日应跑实跑状态）随 Phase 3 外环审核流一并细化，本迭代先交付 collector 健康页既有口径。

### W8 测试与验收

- 单测：regime 单 active 约束与重判落库、日度核对三种 stance、thesis 过期/作废、tick pending 触发、尾盘条件过期 vs 日内计划不变、开盘前预检、周度生成器输入串联与门控、API 契约。
- 场景回放验收（arch §12）：11-30 回踩类计划在 12-01 存活为 pending 且可触发。
- 门槛：backend `pytest` / `mypy` / `ruff` 全绿；迁移幂等检查通过；web `tsc` 构建通过。

## 4. Phase 3 工作包概要（视数据积累排期）

周度进化报告（命中率分类型 / thesis 存活率 / 记忆有效性，并入分层周复盘新分区）；
月度修订提案生成 + 运行监控 tab 内嵌审核流（批准/驳回/改写 → skills yaml git 合入）；
（可选 P3）周度 regime 重判多空辩论。

## 5. 风险与回滚

- **不阻塞主链路**：预测登记/结算、洞察沉淀、记忆整理任何一步失败均降级为日志告警，不影响复盘与计划生成（arch §13 防退化）。
- **向后兼容**：`agent_memory` 新列带默认值，现读写路径不变；`domain` 未显式声明的一律 `trading_discipline`。
- **覆盖率的诚实口径**：登记覆盖率按「复盘成功 + 登记流程执行成功」计，`unverifiable` 也算登记成功——宁可不可验证，不虚报命中。
- **迁移**：全部幂等（IF NOT EXISTS / ON CONFLICT），单事务可回滚；不删列不改列型，expand-only。
