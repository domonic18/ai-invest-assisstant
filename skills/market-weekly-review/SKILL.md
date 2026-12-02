---
name: market-weekly-review
description: 大盘周度行情复盘：串联本周逐日复盘结论、regime 日度核对、指数周 K 与板块轮动，输出市场阶段（regime）周度重判（maintain/transfer，转移必须引用证伪证据）与整段走势结构叙事。周五盘后定时任务（market_weekly_review，20:10）经由本技能执行；日度只预警不转移，周度重判是 regime 唯一主判入口。
allowed-tools: ""
---

# 大盘周度行情复盘（regime 重判）

## 描述
确定性取数 + 单次结构化 LLM 调用（不走 deepagents 工具循环）：生成器按复盘窗口组装全部输入切片，LLM 只做判定与叙事。产出经 `market_regime.apply_weekly_decision` 落库——maintain 原地更新证据与置信度，transfer 置旧 regime superseded 并新建 active 行（演化链表 prev_regime_id）。

## 触发条件
- 周五盘后定时任务（collector 任务 `market-weekly-review`，cron `10 20 * * 5`，晚于 19:00 计划生成与 18:35 日度复盘）
- 手动补跑：指定周五（或任意周期末交易日）重跑周度重判

## 前置门控（生成器与 spider 双侧）
1. `trade_date` 必须是交易日；
2. `is_period_end(session, "week", trade_date)` 必须为真（本周最后一个交易日）；
3. 就绪预检：窗口内至少已成功生成 1 篇大盘每日复盘，否则抛 `ReviewInputDataNotReadyError` 供 Celery 退避重试。

## 输出 Schema
```json
{
  "trade_date": "2026-12-04",
  "regime_decision": {
    "action": "maintain | transfer",
    "phase": "bull_trend",
    "phase_label": "趋势上行·主线扩散",
    "confidence": 0.7,
    "evidence": ["12-01 上证放量突破 60 日线（成交额环比 +12%）", "…"],
    "falsify_evidence": "仅 transfer 时必填：逐条引用证伪旧 regime 的日期+数值",
    "transfer_conditions": ["…可量化、可日度核对的触发条件…"]
  },
  "narrative": "整段走势结构叙事（Markdown）"
}
```

## 输入切片（生成器组装，全部确定性查询）
| 切片 | 来源 |
|---|---|
| 复盘窗口 | 周历窗口：trade_calendar get_range + ISO 周匹配（取本周交易日升序；日历缺口回退 `[trade_date]`） |
| 逐日复盘结论 | `agent_review_inputs.market_review_window`（skill `market-daily-review` 窗口内逐日 sections） |
| 逐日 regime 核对 | `agent_review_inputs.regime_check_window`（skill `market-regime-check` 窗口内 stance/rationale/triggered_condition） |
| 指数周度统计 | `fetch_daily_bars_multi(["sh000001"])` 合成：周涨跌幅、周高低收、日均量能与环比 |
| 板块轮动序列 | 逐日 `sector_service.get_sector_overview` 的流入 TOP5/领涨板块（fail-soft，缺失日跳过） |
| 竞价趋势 | `auction_service.get_index_auction_trend`（窗口区间，亿元） |
| 当前 regime | `market_regime.current_regime`（phase/表述/进入日/转移条件） |

## 判定规则
- **maintain**：本周无转移条件被实际触发；evidence 须覆盖全周支撑延续的关键证据；
- **transfer**：至少一条转移条件本周被实际触发，`falsify_evidence` 必填且须引用具体日期与数值；同时给出新阶段 phase/phase_label/transfer_conditions/confidence；
- 日度全部 maintain 但周线结构破位 → 可 transfer，证据须落在周线级别；日度 suggest_transfer 但条件未实际触发 → maintain 并在 evidence 说明观察状态。

## 交付
生成器负责落库与后续动作，LLM 只输出 JSON：
1. `ai_analysis_result` 缓存行（skill_id=`market-weekly-review`，structured 含 trade_date/regime_decision/narrative）；
2. `apply_weekly_decision`（主判落库：maintain 原地更新 / transfer 换 active 行）；
3. `record_snapshot`（scene=`weekly-review`，审计快照）。
