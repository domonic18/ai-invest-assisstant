"""盘后记忆整理（sleep-time，方案 #11 §4.3 / §11 19:15 定时任务）。

盘后低峰把白天的记忆与台账收拾干净，整理结果当日即可被 19:30 计划生成消费。
两轮调度、一套逻辑（2026-12-03 时序修正）：

- **19:15 整理轮**（memory_consolidation_1915）：转正 → 归档 → 合并 → 清理 →
  链路检查（按检查时刻自动跳过未到点项——每日计划 19:30 才生成，19:35 前检查
  必然误报，渠道可用日天天假 FAILED）；
- **20:35 核对轮**（memory_consolidation_2035）：同一链路检查全项核对，
  含每日计划产出。

五步全部规则化（每日新增 LLM 调用 0 次）：

1. **预测证据转正**：market_insight 候选引用的预测台账行全部被规则引擎结算为
   hit → active（外部证据源，不经 LLM，见方案 §5.4）；
2. **候选过期归档**：market_insight 候选超 N 天未转正 → archived + 原因
   （防陈旧结论污染决策，Mem0 式生命周期）；
3. **同义候选合并**：market_insight 候选内标题归一化相同 → 留最新归档重复
   （沿用复盘沉淀同标题幂等思路的延伸）；
4. **快照滚动清理**：LLM 输入快照 90 天保留策略；
5. **盘后链路应跑 vs 实跑检查**：18:35 大盘复盘 / 预测登记 / 19:00 交易复盘 /
   19:30 计划生成的当日产出核对，缺项清单返回给 spider 置 FAILED——
   进 collector_log 与死信，现有采集健康监测直接可见（11 月月报 not_ready
   无人发现的告警通道；分层周期复盘的周期边界判定检查随 Phase 2 运行监控补齐）。
"""

from datetime import date, datetime, time, timedelta
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import CN_TZ, utc_now
from app.models.agent_evolution import AgentPredictionLedger
from app.models.agent_trading import AgentMemory

logger = structlog.get_logger(__name__)

#: 候选未转正的最大保留天数（超期归档，周五评估为主、本任务兜底）
CANDIDATE_MAX_AGE_DAYS = 14

#: 市场洞察候选的 Agent 归属（与 prediction_ledger.AGENT_KEY 一致）
MARKET_REVIEW_AGENT_KEY = "market-review"
MARKET_INSIGHT_DOMAIN = "market_insight"

#: 每日计划的核对起始时刻（北京时间）：19:30 触发生成，此前检查必然误报
_PLAN_CHAIN_GUARD_AFTER = time(19, 35)


def _cited_prediction_ids(evidence_ref: Any) -> list[int]:
    """候选引用的预测台账行 id（非 list / 脏元素一律丢弃）。"""
    if not isinstance(evidence_ref, dict):
        return []
    ids = evidence_ref.get("prediction_ids")
    if not isinstance(ids, list):
        return []
    return [v for v in ids if isinstance(v, int) and not isinstance(v, bool)]


async def promote_evidenced_candidates(session: AsyncSession) -> int:
    """有预测证据支撑的候选转正，返回转正行数。

    判据（严格，宁缺毋假）：候选 ``evidence_ref.prediction_ids`` 非空，且其中
    **每一条**预测台账行都是 ``status='settled' AND verdict='hit'``。任一条为
    miss / partial / open / unverifiable 或 id 查不到，即不转正。

    证据源是规则引擎对当日实际数据的结算（不经 LLM），不构成「Agent 读自己
    结论」的自我强化——预测台账的外部结算正是方案 §5.4 指定的对冲手段。
    """
    rows = list(
        (
            await session.execute(
                select(AgentMemory).where(
                    AgentMemory.agent_key == MARKET_REVIEW_AGENT_KEY,
                    AgentMemory.domain == MARKET_INSIGHT_DOMAIN,
                    AgentMemory.status == "candidate",
                )
            )
        ).scalars().all()
    )
    cited = {row.id: _cited_prediction_ids(row.evidence_ref) for row in rows}
    cited = {row_id: ids for row_id, ids in cited.items() if ids}
    if not cited:
        return 0

    wanted = {pid for ids in cited.values() for pid in ids}
    ledger = {
        row_id: (status, verdict)
        for row_id, status, verdict in (
            await session.execute(
                select(
                    AgentPredictionLedger.id,
                    AgentPredictionLedger.status,
                    AgentPredictionLedger.verdict,
                ).where(AgentPredictionLedger.id.in_(wanted))
            )
        ).all()
    }

    promoted = 0
    for row in rows:
        ids = cited.get(row.id)
        if not ids or not all(ledger.get(pid) == ("settled", "hit") for pid in ids):
            continue
        row.status = "active"
        # JSONB 无 MutableDict：必须整体赋新 dict，原地 mutate 不落库
        row.evidence_ref = {
            **(row.evidence_ref or {}),
            "promoted_at": utc_now().isoformat(),
            "promoted_by": "prediction_evidence",
        }
        promoted += 1
    if promoted:
        await session.commit()
        logger.info("memory_candidate_promoted", promoted=promoted)
    return promoted


async def expire_stale_candidates(session: AsyncSession) -> int:
    """market_insight 候选超期归档（updated_at 起算），返回归档行数。"""
    cutoff = utc_now() - timedelta(days=CANDIDATE_MAX_AGE_DAYS)
    stmt = select(AgentMemory).where(
        AgentMemory.agent_key == MARKET_REVIEW_AGENT_KEY,
        AgentMemory.domain == MARKET_INSIGHT_DOMAIN,
        AgentMemory.status == "candidate",
        AgentMemory.updated_at < cutoff,
    )
    rows = list((await session.execute(stmt)).scalars().all())
    for row in rows:
        row.status = "archived"
        row.archived_reason = (
            f"候选超 {CANDIDATE_MAX_AGE_DAYS} 天未获证据转正"
            f"（最后更新 {row.updated_at.date().isoformat()}），自动归档防陈旧结论污染决策"
        )
    if rows:
        await session.commit()
        logger.info("memory_candidate_expired", archived=len(rows))
    return len(rows)


async def merge_duplicate_candidates(session: AsyncSession) -> int:
    """同标题候选合并：留最新、归档重复，返回归档行数。

    标题归一化 = 去首尾空白 + 压缩连续空白。冲突更新链已保证同标题自动沉淀
    只有一行，此处主要兜底人工/整理路径产生的近似重复。
    """
    stmt = select(AgentMemory).where(
        AgentMemory.agent_key == MARKET_REVIEW_AGENT_KEY,
        AgentMemory.domain == MARKET_INSIGHT_DOMAIN,
        AgentMemory.status == "candidate",
        AgentMemory.source == "auto",
    ).order_by(AgentMemory.updated_at.desc())
    rows = list((await session.execute(stmt)).scalars().all())
    seen: dict[str, int] = {}
    archived = 0
    for row in rows:
        normalized = " ".join(row.title.split())
        keep_id = seen.get(normalized)
        if keep_id is None:
            seen[normalized] = row.id
            continue
        row.status = "archived"
        row.archived_reason = f"与候选 #{keep_id} 同义（标题归一化相同），合并归档"
        archived += 1
    if archived:
        await session.commit()
        logger.info("memory_candidate_merged", archived=archived)
    return archived


async def purge_snapshots(session: AsyncSession) -> int:
    """LLM 输入快照滚动清理（90 天保留），返回删除行数。"""
    from app.services.trading.agent_llm_snapshot import purge_before

    return await purge_before(session)


async def check_post_close_chain(
    session: AsyncSession,
    trade_date: date,
    *,
    now: datetime | None = None,
) -> list[dict[str, str]]:
    """盘后链路应跑 vs 实跑核对，返回缺项清单（空列表 = 全部就绪）。

    ``now``（UTC）为检查时刻，缺省取当前：北京时刻早于 19:35 时「每日计划」
    视为未到点、不纳入核对（19:30 才触发生成，提前检查必然误报缺项）。
    """
    from app.models.ai_analysis_result import AiAnalysisResult
    from app.models.paper_trade import TradingAgent
    from app.repositories.review import ai_analysis_repository
    from app.services.trading.agent_llm_snapshot import has_snapshot
    from app.services.trading.agent_plan_service import plan_skill_id

    missing: list[dict[str, str]] = []

    market_row = await ai_analysis_repository.load_latest_success(
        session, skill_id="market-daily-review", trade_date=trade_date
    )
    if market_row is None:
        missing.append(
            {"item": "大盘复盘", "detail": "当日 market-daily-review 无成功产出（18:35 链路）"}
        )

    if not await has_snapshot(
        session,
        agent_key=MARKET_REVIEW_AGENT_KEY,
        scene="prediction-extract",
        trade_date=trade_date,
    ):
        missing.append(
            {"item": "预测登记", "detail": "当日预测登记快照缺失（复盘后内环未执行或失败）"}
        )

    agents = list(
        (
            await session.execute(
                select(TradingAgent).where(TradingAgent.status == "active")
            )
        ).scalars().all()
    )

    review_count = (
        await session.execute(
            select(func.count())
            .select_from(AiAnalysisResult)
            .where(
                AiAnalysisResult.skill_id == "paper-trade-review",
                AiAnalysisResult.status == "success",
                func.coalesce(
                    AiAnalysisResult.structured_output["trade_date"].as_string(),
                    "",
                )
                == trade_date.isoformat(),
            )
        )
    ).scalar_one()
    if review_count < len(agents):
        missing.append(
            {
                "item": "交易复盘",
                "detail": f"当日 paper-trade-review 成功 {review_count} 行 < active Agent {len(agents)} 个（19:00 链路）",
            }
        )

    if (now or utc_now()).astimezone(CN_TZ).time() >= _PLAN_CHAIN_GUARD_AFTER:
        for agent in agents:
            plan_row = await ai_analysis_repository.load_latest_success(
                session, skill_id=plan_skill_id(agent.agent_key), trade_date=trade_date
            )
            if plan_row is None:
                missing.append(
                    {
                        "item": "每日计划",
                        "detail": f"Agent {agent.agent_key} 当日计划无成功产出（19:30 链路）",
                    }
                )
    return missing


async def run_consolidation(session: AsyncSession, *, trade_date: date) -> dict[str, Any]:
    """完整整理流程：转正 → 归档 → 合并 → 清理 → 链路检查，返回汇总（供 spider 记录）。

    整理各步互相独立、逐一容错（整理失败不阻塞链路检查结论）；
    链路检查失败由 spider 转 FAILED 上报。
    """
    summary: dict[str, Any] = {"trade_date": trade_date.isoformat()}
    for key, step in (
        # 转正必须排在归档之前：刚够格的候选不能在同一轮先被 14 天规则归档
        ("promoted", promote_evidenced_candidates),
        ("expired", expire_stale_candidates),
        ("merged", merge_duplicate_candidates),
        ("purged", purge_snapshots),
    ):
        try:
            summary[key] = await step(session)
        except Exception as exc:  # noqa: BLE001
            summary[key] = None
            summary[f"{key}_error"] = f"{type(exc).__name__}: {exc}"[:500]
            logger.warning("memory_consolidation_step_failed", step=key, error=summary[f"{key}_error"])
    try:
        missing = await check_post_close_chain(session, trade_date)
        summary["chain_missing"] = missing
    except Exception as exc:  # noqa: BLE001
        summary["chain_missing"] = [
            {"item": "链路检查", "detail": f"核对本身失败：{type(exc).__name__}: {exc}"[:300]}
        ]
    return summary
