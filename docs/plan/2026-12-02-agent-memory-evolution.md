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

## 3. Phase 2 工作包概要（迭代 30，另行细化）

1. `agent_market_regime` 表 + 增量核对步骤（18:35 复盘新分区）；
2. `skills/market-weekly-review/` 周度行情复盘（regime 重判 + 逐日结论串联，周五盘后，`is_period_end` 门控）；
3. `agent_thesis` 表 + `agent_trade_plan` 扩展（thesis_id / valid_until / max_wait_days / pending）+ tick/尾盘/开盘前检查改造（`agent_intraday_service.py`）；
4. 19:30 计划生成三步流程（`collect_plan_input` 输入重构 + prompt 纪律）+ 竞价数据接入（复盘工具清单 + SKILL.md）；
5. 查询 API + 前端四份设计稿落地（/review 市场阶段评估与预测台账 tab、计划 tab 等待中、记忆 tab 增强、运行监控 tab）；
6. `get_market_memory` 工具（regime + market_insight 记忆 + 命中率摘要）接入 `market_review_agent.py`。

## 4. Phase 3 工作包概要（视数据积累排期）

周度进化报告（命中率分类型 / thesis 存活率 / 记忆有效性，并入分层周复盘新分区）；
月度修订提案生成 + 运行监控 tab 内嵌审核流（批准/驳回/改写 → skills yaml git 合入）；
（可选 P3）周度 regime 重判多空辩论。

## 5. 风险与回滚

- **不阻塞主链路**：预测登记/结算、洞察沉淀、记忆整理任何一步失败均降级为日志告警，不影响复盘与计划生成（arch §13 防退化）。
- **向后兼容**：`agent_memory` 新列带默认值，现读写路径不变；`domain` 未显式声明的一律 `trading_discipline`。
- **覆盖率的诚实口径**：登记覆盖率按「复盘成功 + 登记流程执行成功」计，`unverifiable` 也算登记成功——宁可不可验证，不虚报命中。
- **迁移**：全部幂等（IF NOT EXISTS / ON CONFLICT），单事务可回滚；不删列不改列型，expand-only。
