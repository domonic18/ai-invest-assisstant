# Agent 回放回测系统（Replay & Evaluation）

> 终态架构方案。背景：2026-12-02/03 两轮 staging 手工回放演练（11 月政策反弹窗口、
> 9-10 月顶部崩盘窗口）验证了「时点回放 + 机械评分」对发现 Agent 设计/策略问题的价值
> （regime 全程零误判 vs 执行滞后 6 日、预测幻觉指标 15%、反抽日满血进场等），暴露了
> 脚本式协议的脆弱性（清空实盘表靠时段纪律人工保证、评分覆盖 60%、无实验对比能力）。
> 本方案将其系统化为可持续运转的回测设施。前置方案见
> [11-agent-memory-evolution.md](11-agent-memory-evolution.md)。

## 1. 定位

**Agent 行为回测**，不是量化撮合回测：在历史时间点 T 模拟「只知道 T 及之前数据」的
晚间链路（复盘 → 周度重判 → 预测登记/结算 → regime 核对 → 双 Agent 计划），事后用
真实行情机械评分，形成「跑 → 评 → 学 → 验」闭环，持续发现系统问题并沉淀方法论。

明确不做：撮合引擎/滑点建模（计划评分只用日线触达近似）、自动改提示词（人工在环）。

## 2. 行业实践对照

| 行业实践 | 来源要点 | 本系统对应 |
|---|---|---|
| Walk-forward 回放 | 滚动窗口时点前推，样本外验证，防过拟合单一路径 | 逐日 day(T) 回放协议（已验证） |
| 事件驱动回测与实盘同代码路径 | 回测/实盘共用策略代码，避免双实现漂移 | 直接复用 service 层（generate_market_review / generate_daily_plan 等），不造影子链路 |
| Point-in-time 数据 | 只让「当时可得」的信息进输入，防前视偏差 | 时点闸门（§4.2）：工具按 trade_date 过滤 + 输入快照审计 |
| Offline evaluation 进 CI | 「离线评估证明 Agent 没在昨天的任务上变差」，可复现、属回归测试 | 考题集（benchmark 窗口 + 行为锚点），Agent 提示词变更后重放对比 |
| Trace-based evals | 评完整轨迹（工具调用/输入/推理），不只评最终输出 | agent_llm_input_snapshot 全量落库 + 评分明细 |
| Rubric-based scoring | 按任务定制量规，非单一二元结果 | 多维机械指标 + 行为锚点达成率 |
| Look-ahead / 数据偏差 | 剔除幸存者偏差与前视数据 | 评分剔除除权坏行（suspicious）、数据覆盖预检（verify） |

## 3. 总体架构

```
┌─ 展示层  web 管理端 /admin/backtest ─────────────────────────────┐
│  实验列表 · 实验详情（时间线/评分明细/基线对比/洞察） · 触发新实验 │
├─ 洞察层  离线分析器（LLM）                                        │
│  评分 JSON + 每日复盘/计划文本 + 锚点差距 → 问题清单 + 方法论候选   │
│  → 人工审定 → skills/ 提示词 / 纪律卡 PR（唯一真源，不建第二套）   │
├─ 评估层  指标引擎 services/backtest/scoring.py                    │
│  预测命中率/unverifiable率 · regime误判/滞后 · 计划触达与pnl       │
│  · 执行-regime一致性 · 锚点达成率 · 同窗N次重放方差                │
├─ 编排层  实验运行器 runner + celery heavy 队列                     │
│  实验配置驱动（窗口/考题/Agent版本指纹/LLM配置），进度落库          │
├─ 数据层  回放命名空间（schema 隔离）+ 行情库（共享只读）           │
│  backtest_exp_<id> schema 内重建进化 9 表 + 审计 3 表               │
│  行情/日历/基本面表共享 public 只读 → 时点闸门                     │
└──────────────────────────────────────────────────────────────────┘
```

## 4. 关键设计决策

### 4.1 隔离：search_path 命名空间（核心决策）

**问题**：现行协议用「备份-TRUNCATE 实盘表-恢复」，回放与实盘共表，只能单实验、
靠人工时段纪律，且曾发生 restore FK 顺序事故。系统化的前提是回放不碰实盘表。

**方案**：每个实验一个独立 schema `backtest_exp_<id>`，回放 runner 用独立 engine
（asyncpg `server_settings={'search_path': 'backtest_exp_<id>,public'}`）构造
sessionmaker 注入现有 service 函数：

- 进化表（agent_trade_plan / agent_memory / agent_market_regime /
  agent_prediction_ledger 等 9 张）+ 审计表（ai_analysis_result / agent_run /
  collector_log）在 schema 内 `CREATE TABLE ... (LIKE public.X INCLUDING ALL)`
  重建，序列单独建并重指列默认值（并行实验互不干扰 id 空间）；
- 行情/日历表不在 schema 内建 → search_path 回落到 public 只读；
- service 层函数全部 `session` 参数注入（generate_market_review /
  generate_daily_plan / settle / register 等已核），**产品代码零改动**；
- 跑完导出评分与 day log，schema 整体 DROP。

**M1 验证项**：审计复盘/计划工具层有无绕过注入 session 的自建连接
（`get_engine()` 直连），有则收敛；raw SQL 中有无显式 `public.` 前缀。

**收益**：实盘库永不被清空（时段纪律降级为提示）、多实验可并行、实验可随时废弃。

### 4.2 时点闸门与前视审计

- 输入侧：工具均按 trade_date 参数取「≤T」数据（两轮演练已核无泄露）；
  复盘生成器对数据未就绪 fail-fast，runner 在 day(T) 前跑数据完备性预检（verify 逻辑内化）。
- 审计侧：每日输入快照（agent_llm_input_snapshot）落库后，机械扫描快照文本中
  「> T 的日期字符串」与「verify_date > T 的结算结果」，发现即标记实验
  `contaminated=true` 并定位泄露面——前视偏差从「相信设计」变为「可检测」。

### 4.3 实验数据模型（public，实验元数据不进回放 schema）

| 表 | 关键字段 |
|---|---|
| `backtest_experiment` | id、name、window_start/end、hypothesis（目的/假设）、agent_version（git sha + skills 文件指纹）、llm_config、benchmark_id、status（pending/running/done/failed/contaminated）、score_summary JSONB、findings JSONB（问题清单）、conclusion |
| `backtest_day_log` | experiment_id、trade_date、step（review/weekly/plan_short/plan_long）、output_ref（schema 内 ai_analysis_result id）、metrics JSONB |
| `backtest_benchmark` | id、name、window、anchors JSONB（机械可判的期望行为，如「窗口内顶部 3 交易日后新开仓数=0」「衰竭信号次日空仓」）、notes |

考题集初版（基于两轮演练起草，人工审定）：
9-29 顶部崩盘窗、11-27 政策反弹窗、6-09 半导体启动窗（待资金流 backfill 解锁）、
12-01 衰竭信号窗、10-20 反抽窗（防「下跌中满血」）。

### 4.4 指标引擎

复用已验证的评分逻辑（`backend/scripts/replay_pipeline.py` score 阶段）产品化为
`app/services/backtest/scoring.py`，纯函数、输入 day_log + 行情库、输出 JSONB：

- 预测：命中率 / unverifiable 率（幻觉指标监控）/ 分类别；
- regime：主判误升级次数、执行滞后交易日数（首次应空仓日 vs 实际空仓日）；
- 计划：买区触达率、等权 pnl（剔除 suspicious 除权坏行）、no_bar 率（数据覆盖监控）；
- 一致性：regime=下降趋势期间的新开仓数与损益（执行-regime 分离度量）；
- 锚点达成率：benchmark anchors 逐条判定；
- 方差：同窗口同配置 N 次重放的指标分布（LLM 非确定性显式化，关键结论看跨窗口/多次）。

### 4.5 洞察闭环（学 → 验）

1. 离线分析器（一次 LLM 调用）：输入实验评分 JSON + 逐日复盘/计划文本 + 锚点差距，
   输出结构化问题清单（现象 / 证据 / 根因假设 / 方法论候选）；
2. 人工审定 → 有效候选走 `skills/` 提示词或纪律卡 PR（生产唯一真源）；
3. 变更合入后对同 benchmark 重放 → `backtest_experiment` 中 A/B 对比 → 证据链闭环。
   不做自动改提示词；方法论沉淀不进第二存储。

### 4.6 可视化（web 管理端）

挂 `/admin/backtest`，复用现有 admin 范式（`ProtectedAdmin` + Sidebar 注册 +
`PaginatedResponse` service 层 + react-query），echarts 6 已在依赖内：

| 页面 | 内容 |
|---|---|
| 实验列表 | 状态、窗口、Agent 版本指纹、评分摘要、benchmark 标签；「跑新实验」入口（选窗口/考题/重复次数） |
| 实验详情-时间线 | 逐日卡片流：regime stance 色标、周度 transfer 事件、预测登记与结算（hit/miss）、每日计划；右侧指数 K 线叠加买区/止损标记与触及点（candlestick + markPoint） |
| 实验详情-评分 | 指标明细表 + 分类饼图 + 逐笔计划 pnl 条形图（suspicious 灰显） |
| 实验详情-对比 | 选基线实验：指标 diff 表、时间线并排、双版本同日计划 diff |
| 实验详情-洞察 | 问题清单与方法论候选（人工审定状态流转） |

## 5. 分期落地

| 里程碑 | 内容 | 量级 |
|---|---|---|
| M1 隔离与核心 | schema runner（DDL/序列/引擎构造/审计项）+ 实验三表 + 指标引擎产品化 + CLI 跑通 9-28 窗口复现两轮结论 | 1-2 天 |
| M2 编排与最小页面 | celery heavy 任务化 + admin API + 列表/详情（时间线+评分）页 | 2-3 天 |
| M3 考题与洞察 | benchmark/锚点评分 + 对比视图 + 离线分析器 + N 次重放 | 1-2 天 |
| M4 自动化（可选） | Agent 变更触发夜间考题回归、资金流历史 backfill（解锁 6 月窗口）、通知推送 | 后置 |

## 6. 风险与限制

- **LLM 非确定性**：单次回放是样本不是真理；锚点与 A/B 结论须跨窗口或 N 次重放确认；
- **历史数据覆盖**：板块资金流 7-12 起、涨停梯 8-03 起（6 月窗口锁死），backfill 前考题集避开或补数据；
- **成本**：每 12 交易日窗口 ≈ 50 次 LLM 调用；夜间档 + heavy 队列消化；
- **前视残留**：时点闸门 + 快照审计双保险，污染实验显式标记不进结论；
- **过度设计边界**：不做撮合引擎、不做自动提示词修改、不做独立回测服务进程——
  全部长在现有 web/backend/celery 设施上。
