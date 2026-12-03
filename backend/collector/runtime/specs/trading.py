"""交易域任务声明：模拟盘盘后同步与复盘生成（internal 直调服务层）。"""

from datetime import date

from collector.runtime.specs.base import TaskSpec

SPECS: tuple[TaskSpec, ...] = (
    TaskSpec(
        name="paper-trade-sync",
        label="模拟盘委托成交同步",
        description="盘后拉取掘金仿真当日委托/成交/资金快照，幂等落库",
        data_type="paper-trade-sync",
        collectors={
            "internal": "collector.spiders.paper_trade_sync:PaperTradeSyncCollector",
        },
        queue="batch",
        run_params=("trade_date",),
        converters={"trade_date": date.fromisoformat},
    ),
    TaskSpec(
        name="paper-trade-position-replay",
        label="模拟盘历史持仓快照重放",
        description="按成交回报重建 agent 账户历史每日持仓快照，补齐多周期复盘的仓位底座（按需手动运行，不设定时）",
        data_type="paper-trade-position-replay",
        collectors={
            "internal": "collector.spiders.paper_trade_position_replay:PaperTradePositionReplayCollector",
        },
        queue="batch",
        run_params=("start_date", "end_date"),
        converters={"start_date": date.fromisoformat, "end_date": date.fromisoformat},
    ),
    TaskSpec(
        name="paper-trade-review",
        label="模拟盘 AI 分层复盘",
        description=(
            "盘后对 agent 账户交易做日/周/月分层归因复盘（选股/计划/执行 verdict + "
            "经验提取），周期末日历判定加发；传 agent_key 与窗口入参时按需生成单 "
            "Agent 指定窗口（季/半年/年、上期与自定义区间由页面或对话触发，不设定时）"
        ),
        data_type="paper-trade-review",
        collectors={
            "internal": "collector.spiders.paper_trade_review:PaperTradeReviewCollector",
        },
        queue="heavy",
        run_params=(
            "trade_date",
            "agent_key",
            "period",
            "scope",
            "start_date",
            "end_date",
            "regenerate",
        ),
        converters={"trade_date": date.fromisoformat},
    ),
    TaskSpec(
        name="agent-daily-plan",
        label="交易 Agent 每日选股与交易计划",
        description="盘后 19:30（晚于 agent 复盘 19:00）基于复盘解读/涨停归因/异动/持仓生成选股清单与交易计划，同步 agent 自选分组",
        data_type="agent-daily-plan",
        collectors={
            "internal": "collector.spiders.agent_daily_plan:AgentDailyPlanCollector",
        },
        queue="heavy",
        run_params=("trade_date",),
        converters={"trade_date": date.fromisoformat},
    ),
    TaskSpec(
        name="agent-plan-calibration",
        label="交易 Agent 盘中计划校准",
        description="盘中 10:20/13:20 慢模型读观察报告对当日计划出修正单（§11.5），shadow 留痕先行，修正过确定性硬校验",
        data_type="agent-plan-calibration",
        collectors={
            "internal": "collector.spiders.agent_plan_calibration:AgentPlanCalibrationCollector",
        },
        queue="heavy",
        run_params=("trade_date", "window"),
        converters={"trade_date": date.fromisoformat},
    ),
    TaskSpec(
        name="agent-plan-preopen",
        label="交易计划开盘前预检",
        description=(
            "09:26（开盘前）确定性预检：pending 计划超 valid_until 或关联 thesis "
            "已失效 → expired，active thesis 超期 → expired（纯规则无 LLM，幂等）"
        ),
        data_type="agent-plan-preopen",
        collectors={
            "internal": "collector.spiders.agent_plan_preopen:AgentPlanPreopenCollector",
        },
        queue="batch",
        run_params=("trade_date",),
        converters={"trade_date": date.fromisoformat},
    ),
    TaskSpec(
        name="memory-consolidation",
        label="盘后记忆整理（sleep-time）",
        description=(
            "19:15（19:00 复盘后、19:30 计划前）整理 + 链路核对（未到点项自动跳过）；"
            "20:35（计划生成后）全项核对轮：市场洞察候选过期归档/同义合并、"
            "LLM 输入快照 90 天滚动清理、盘后链路应跑 vs 实跑核对（缺项 FAILED "
            "进采集健康监测告警，方案 #11 §4.3）"
        ),
        data_type="memory-consolidation",
        collectors={
            "internal": "collector.spiders.memory_consolidation:MemoryConsolidationCollector",
        },
        queue="batch",
        run_params=("trade_date",),
        converters={"trade_date": date.fromisoformat},
    ),
)
