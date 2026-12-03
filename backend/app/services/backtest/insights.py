"""回放回测离线洞察分析器（docs/arch/12-agent-replay-backtest.md §4.5）。

一次 LLM 调用：实验评分 JSON + 逐日步骤摘要 + 锚点差距 → 结构化问题清单
（现象/证据/根因假设/方法论候选），人工审定后走 skills/ 提示词或纪律卡 PR。
不做自动改提示词；findings 落 backtest_experiment.findings 供前端呈现。
"""

import json
from collections.abc import Sequence
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models.backtest import BacktestDayLog, BacktestExperiment

# 复用复盘任务的 LLM 绑定（同类结构化分析；避免为回测洞察单建绑定行，
# 配额与用量归因到 market_daily_review）。独立绑定需求出现时再拆。
TASK_KEY = "market_daily_review"


class Finding(BaseModel):
    """单条问题发现。"""

    phenomenon: str = Field(description="现象（一句话，如：顶部日加仓）")
    evidence: str = Field(description="证据（引用评分数据或某日行为）")
    root_cause_hypothesis: str = Field(description="根因假设（设计/提示词/机制层面）")
    methodology_candidate: str = Field(description="方法论候选（可操作的改进建议）")
    severity: str = Field(description="high / medium / low")


class InsightExtraction(BaseModel):
    """洞察提取结果。"""

    findings: list[Finding] = Field(default_factory=list)
    summary: str = Field(default="")


_PROMPT_HEADER = """\
你是交易 Agent 系统的回测分析师。以下是一次历史窗口回放实验的机械评分与逐日
行为摘要。请输出结构化的问题清单（只报告有证据的问题，不臆造；锚点未达成、
一致性与计划损益异常优先）。方法论候选必须是可落地的一句话改进（提示词约束、
纪律卡、机制门控），不要泛泛而谈。

"""


def _build_prompt(experiment: BacktestExperiment, day_logs: Sequence[BacktestDayLog]) -> str:
    summary = experiment.score_summary or {}
    days: list[dict[str, Any]] = []
    for log in day_logs:
        days.append(
            {
                "trade_date": str(log.trade_date),
                "step": log.step,
                "metrics": log.metrics,
            }
        )
    payload = {
        "name": experiment.name,
        "window": [str(experiment.window_start), str(experiment.window_end)],
        "hypothesis": experiment.hypothesis,
        "score_summary": {
            k: v for k, v in summary.items() if k not in ("prediction_items", "plan_items")
        },
        "plan_items": summary.get("plan_items", []),
        "days": days,
    }
    return _PROMPT_HEADER + json.dumps(payload, ensure_ascii=False, default=str)


async def analyze_experiment(experiment_id: int) -> dict[str, Any]:
    """生成洞察并落库，返回 findings。"""
    from app.agent.runtime.structured import run_structured

    async with AsyncSessionLocal() as s:
        exp = await s.get(BacktestExperiment, experiment_id)
        if exp is None:
            raise ValueError(f"experiment {experiment_id} not found")
        if exp.status != "done":
            raise ValueError(f"experiment {experiment_id} 未完成（status={exp.status}）")
        logs = (
            (
                await s.execute(
                    select(BacktestDayLog)
                    .where(BacktestDayLog.experiment_id == experiment_id)
                    .order_by(BacktestDayLog.trade_date, BacktestDayLog.id)
                )
            )
            .scalars()
            .all()
        )
        prompt = _build_prompt(exp, logs)

    async with AsyncSessionLocal() as llm_session:
        meta: dict[str, Any] = {}
        extraction = await run_structured(
            llm_session,
            result_type=InsightExtraction,
            user_prompt=prompt,
            task_key=TASK_KEY,
            meta_out=meta,
        )

    findings = [f.model_dump() for f in extraction.findings]
    async with AsyncSessionLocal() as s:
        exp = await s.get(BacktestExperiment, experiment_id)
        assert exp is not None
        exp.findings = findings
        await s.commit()
    return {"findings": findings, "summary": extraction.summary}
