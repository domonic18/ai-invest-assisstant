"""盘中自主执行链编排（见 docs/arch/10-simulated-trading.md §7-§9、方案 #11 §6.2）。

四层栈：L0 确定性判定 → L1 判断模型（一次 ask_decision 批量提问全部触发
计划）→ L2 阈值抑制留痕 → L3 落 ``paper_trade_exec_observation`` 观测行。
判定核（L0→L2 纯决策）在 ``agent_intraday_decision``，broker 触达与未结
对账在 ``agent_intraday_exec``，本模块只做编排：拉 agent/计划集、聚合
行情、推进观测与计数。

跨日存续（方案 #11 §6.2）：带等待窗口的计划尾盘未触发 → pending（本模块
``run_tail_check`` 条件过期换算 valid_until），后续 tick 持续纳入触发直至
valid_until；超期与意图失效的收口在 ``agent_plan_preopen``（开盘前预检）。

``intraday_exec_mode`` 三态语义：``shadow`` 全链路判断留痕不下单（影子期
校准数据集）；``active`` 触发即真实下单并推进计划状态机；``off`` 不进入
本服务。判断模型异常为 advisory 降级：当次 tick 纯 L0，观测记
``model_degraded``，禁止用阈值近似替代判断。
"""

import asyncio
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from typing import Any

from sqlalchemy import and_, func, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import CN_TZ, utc_now
from app.core.decision_model.contracts import (
    DEFAULT_THRESHOLDS,
    JudgeAnswer,
)
from app.core.decision_model.errors import DecisionModelError
from app.models.agent_trading import AgentTradePlan
from app.models.kline import KlineMinute
from app.models.paper_trade import PaperTradeExecObservation, TradingAgent
from app.services.admin.decision_model_service import ask_decision
from app.services.admin.llm_config_service import LLMConfigNotConfiguredError
from app.services.market import trade_calendar_service
from app.services.trading import agent_registry, agent_thesis_service
from app.services.trading.agent_intraday_decision import (
    ACTION_EXECUTE,
    ACTION_SUPPRESS,
    L0_DEGRADED,
    L0_NO_ACTION,
    L0_TRIGGERED,
    REASON_STOP_LOSS,
    SUPPRESS_EX_DIV_RATIO_UNKNOWN,
    SUPPRESS_NO_ACCOUNT,
    SUPPRESS_PLAN_INVALID,
    SUPPRESS_QUOTE_UNAVAILABLE,
    EffectiveLevels,
    L0Result,
    _answers_payload,
    _choice_answer,
    _decide,
    _questions,
    _state,
    _thresholds_for,
    effective_levels,
    evaluate_l0,
    evaluate_plan_sanity,
)
from app.services.trading.agent_intraday_exec import (
    _account_or_none,
    _execute_candidate,
    _reconcile_pending_orders,
    execute_tail_stop,
)
from app.services.trading.agent_run_recorder import AgentRunRecorder
from app.services.trading.plan_price_adjust import adjust_ratio

#: 行情缺失留痕节流窗口：60s tick 下不节流会每标的每天 ~240 条重复留痕
QUOTE_UNAVAILABLE_TRACE_INTERVAL_S = 600


async def _plan_levels(
    plan: AgentTradePlan, *, trade_date: date, prev_close: float | None
) -> EffectiveLevels:
    """计划行 → 当日可比价位（按基准日折算除权因子）。

    基准日 = ``price_basis_date``（NULL 回退 plan_date）。折算系数不可知
    时标记 ``stop_comparable=False``：止损类比价一律跳过（宁缺毋假）。
    """
    basis_date = plan.price_basis_date or plan.plan_date
    ratio = await adjust_ratio(
        plan.stock_code, basis_date, trade_date, prev_close=prev_close
    )
    return effective_levels(
        plan, adjust_ratio=ratio, ratio_known=ratio is not None, basis_date=basis_date
    )


async def _levels_for_plans(
    plans: list[AgentTradePlan],
    *,
    trade_date: date,
    quotes: dict[str, dict[str, Any]],
) -> dict[int, EffectiveLevels]:
    """批量计划 → 当日可比价位（并行折算）。

    逐计划串行取数会让当日首拍按标的数线性变慢（每票两条日 K ≈ 2s），
    与 60s tick 节奏相冲；并行后并发闸（semaphore 5）统一限流。
    """
    prev_closes = {
        code: (float(q["prev_close"]) if q.get("prev_close") else None)
        for code, q in quotes.items()
    }
    levels_list = await asyncio.gather(
        *(
            _plan_levels(
                plan,
                trade_date=trade_date,
                prev_close=prev_closes.get(plan.stock_code),
            )
            for plan in plans
        )
    )
    return {plan.id: levels for plan, levels in zip(plans, levels_list)}


async def _ratios_for_codes(
    stop_map: dict[str, tuple[float, date, int]],
    *,
    trade_date: date,
    quotes: dict[str, dict[str, Any]],
) -> dict[str, float | None]:
    """批量按代码取折算系数（并行，缺行情的代码不取数）。"""
    prev_closes = {
        code: (float(q["prev_close"]) if q.get("prev_close") else None)
        for code, q in quotes.items()
    }
    codes = [code for code in stop_map if code in quotes]
    values = await asyncio.gather(
        *(
            adjust_ratio(
                code,
                stop_map[code][1],
                trade_date,
                prev_close=prev_closes.get(code),
            )
            for code in codes
        )
    )
    return dict(zip(codes, values))


async def _trace_quote_unavailable(
    session: AsyncSession,
    *,
    agent_key: str,
    plan_id: int | None,
    stock_code: str,
    trade_date: date,
    now: datetime,
    quote: dict[str, Any] | None,
    detail: str,
    is_shadow: bool,
    throttle_seconds: int | None = None,
) -> None:
    """行情缺失/停牌留痕（沉默治理）：写 ``quote_unavailable`` 抑制观测行。

    run_tick / run_tail_check 对缺行情标的的跳过原本完全静默（12-09 行情源
    故障整天零观测无任何痕迹的教训）——本助手把跳过显式落观测，显示层据此
    提示「行情缺失」。``throttle_seconds`` 非 None 时按 agent+plan 查窗口内
    已有留痕则跳过（60s tick 防重复刷屏）；尾盘止损强检每日一次不节流。
    """
    if throttle_seconds is not None:
        recent = await session.scalar(
            select(func.count())
            .select_from(PaperTradeExecObservation)
            .where(
                PaperTradeExecObservation.agent_key == agent_key,
                PaperTradeExecObservation.plan_id == plan_id,
                PaperTradeExecObservation.suppression_reason
                == SUPPRESS_QUOTE_UNAVAILABLE,
                PaperTradeExecObservation.tick_time
                >= now - timedelta(seconds=throttle_seconds),
            )
        )
        if recent:
            return
    session.add(
        PaperTradeExecObservation(
            tick_time=now,
            trade_date=trade_date,
            agent_key=agent_key,
            plan_id=plan_id,
            stock_code=stock_code,
            market_snapshot={
                "price": quote.get("price") if quote else None,
                "prev_close": quote.get("prev_close") if quote else None,
                "change_pct": quote.get("change_pct") if quote else None,
                "window": "quote_unavailable",
                "l0_detail": detail,
            },
            l0_verdict=L0_NO_ACTION,
            trigger_reason=None,
            decision_answers=None,
            action=ACTION_SUPPRESS,
            suppression_reason=SUPPRESS_QUOTE_UNAVAILABLE,
            is_shadow=is_shadow,
        )
    )


async def run_tick(
    session: AsyncSession,
    *,
    trade_date: date,
    now: datetime,
    quotes: dict[str, dict[str, Any]],
    index_snapshot: dict[str, Any] | None = None,
    minute_bars: dict[str, list[list[Any]]] | None = None,
    recorders: dict[str, AgentRunRecorder] | None = None,
) -> dict[str, int]:
    """执行一次盘中 tick：active Agent 生效计划集（最近一份 ≤ 当日）过 L0→L1→L2→观测。

    消费集经 ``get_intraday_agents``（``intraday_paused`` 冻结的 Agent 本 tick
    完全短路：不评判、不下单、不写观测）。触发范围 = 生效计划集的
    active/pending 行 ∪ 更早日期仍未超 valid_until 的 pending 行（跨日存续，
    方案 #11 §6.2），且一律不超 valid_until。判断模型对全部触发计划只发起一次
    批量 ``ask_decision``；shadow 模式不下单，active 模式经 ``execute_agent_order``
    下单并推进计划状态机。返回计数器
    （evaluated/candidates/executed/suppressed/degraded/quote_unavailable）。
    ``minute_bars`` 为当日分钟线序列（``load_minute_bars`` 产出），供分时形态题作答。
    """
    counters = {
        "evaluated": 0,
        "candidates": 0,
        "executed": 0,
        "shadow_executed": 0,
        "suppressed": 0,
        "degraded": 0,
        "invalidated": 0,
        "quote_unavailable": 0,
        "ex_div_adjusted": 0,
        "ex_div_ratio_unknown": 0,
    }
    agents = await agent_registry.get_intraday_agents(session)
    plan_dates = await _effective_plan_dates(session, trade_date)
    for agent in agents:
        recorder = (recorders or {}).get(agent.agent_key)
        effective_date = plan_dates.get(agent.agent_key)
        if effective_date is None:
            continue
        is_shadow = agent.intraday_exec_mode != "active"
        plans = list(
            await session.scalars(
                select(AgentTradePlan).where(
                    AgentTradePlan.agent_key == agent.agent_key,
                    # 生效计划集（最近一份 ≤ 当日）∪ 更早日期仍未超期的跨日 pending
                    or_(
                        AgentTradePlan.plan_date == effective_date,
                        and_(
                            AgentTradePlan.status == "pending",
                            AgentTradePlan.valid_until.isnot(None),
                            AgentTradePlan.valid_until >= trade_date,
                        ),
                    ),
                    AgentTradePlan.status.in_(["active", "pending"]),
                    or_(
                        AgentTradePlan.valid_until.is_(None),
                        AgentTradePlan.valid_until >= trade_date,
                    ),
                )
            )
        )
        evaluated: list[tuple[AgentTradePlan, dict[str, Any], L0Result]] = []
        # 价位折算批量并行（当日首拍要现取两条日 K，串行会按标的数线性变慢）
        priced_plans = [
            p
            for p in plans
            if quotes.get(p.stock_code)
            and float(quotes[p.stock_code].get("price") or 0) > 0
        ]
        levels_by_plan_id = await _levels_for_plans(
            priced_plans, trade_date=trade_date, quotes=quotes
        )
        for plan in plans:
            quote = quotes.get(plan.stock_code)
            price = float(quote["price"]) if quote and quote.get("price") else 0.0
            if quote is None or price <= 0:
                # 停牌/快照缺失：本 tick 不评判，但必须留痕（沉默治理，
                # 2026-12-09 行情源故障整天零观测无任何痕迹的教训）
                counters["quote_unavailable"] += 1
                await _trace_quote_unavailable(
                    session,
                    agent_key=agent.agent_key,
                    plan_id=plan.id,
                    stock_code=plan.stock_code,
                    trade_date=trade_date,
                    now=now,
                    quote=quote,
                    detail="实时行情快照缺失" if quote is None else "停牌或价格无效",
                    is_shadow=is_shadow,
                    throttle_seconds=QUOTE_UNAVAILABLE_TRACE_INTERVAL_S,
                )
                continue
            prev_close = float(quote["prev_close"]) if quote.get("prev_close") else None
            stock_name = str(quote["name"]) if quote.get("name") else None
            # 价位折算到当日基准（跨除权：计划价位在旧 raw 基准上，实时价在新基准）
            levels = levels_by_plan_id[plan.id]
            if levels.adjust_ratio is None:
                counters["ex_div_ratio_unknown"] += 1
            elif levels.ex_div_detected:
                counters["ex_div_adjusted"] += 1
            # 死单体检（治生成端幻觉价格的执行侧兜底）：结构性脱锚即置 invalid
            # 终态 + 观测留痕，后续 tick 不再进入评判集（status 条件自然排除）
            sanity_reason = evaluate_plan_sanity(plan, price=price, levels=levels)
            if sanity_reason is not None:
                await session.execute(
                    update(AgentTradePlan)
                    .where(
                        AgentTradePlan.id == plan.id,
                        AgentTradePlan.status.in_(["active", "pending"]),
                    )
                    .values(
                        status="invalid",
                        invalid_reason=sanity_reason,
                        updated_at=utc_now(),
                    )
                )
                counters["invalidated"] += 1
                session.add(
                    PaperTradeExecObservation(
                        tick_time=now,
                        trade_date=trade_date,
                        agent_key=agent.agent_key,
                        plan_id=plan.id,
                        stock_code=plan.stock_code,
                        market_snapshot={
                            "price": quote.get("price"),
                            "prev_close": quote.get("prev_close"),
                            "change_pct": quote.get("change_pct"),
                            "l0_detail": sanity_reason,
                            "window": "plan_sanity",
                            **levels.as_dict(),
                        },
                        l0_verdict=L0_NO_ACTION,
                        trigger_reason=None,
                        decision_answers=None,
                        action=ACTION_SUPPRESS,
                        suppression_reason=SUPPRESS_PLAN_INVALID,
                        is_shadow=is_shadow,
                    )
                )
                if recorder is not None:
                    async with recorder.step(
                        "plan_invalid", f"计划 {plan.id} 死单体检失效 {plan.stock_code}"
                    ):
                        pass
                continue
            evaluated.append(
                (
                    plan,
                    quote,
                    evaluate_l0(
                        plan,
                        price=price,
                        prev_close=prev_close,
                        stock_name=stock_name,
                        levels=levels,
                    ),
                )
            )

        candidates = [row for row in evaluated if row[2].verdict == L0_TRIGGERED]
        counters["evaluated"] += len(evaluated)
        counters["candidates"] += len(candidates)
        # 空评判集（静默日）也要对账：委托成交终态回填计划状态机不依赖本拍评判
        await _reconcile_pending_orders(session, agent)
        if not evaluated:
            continue

        answers: dict[str, JudgeAnswer] | None = None
        served_model: str | None = None
        thresholds = DEFAULT_THRESHOLDS
        if candidates:
            try:
                response = await ask_decision(
                    session,
                    state=_state(
                        trade_date=trade_date,
                        quotes=quotes,
                        index_snapshot=index_snapshot,
                        minute_bars=minute_bars,
                        candidates=candidates,
                        levels_by_plan_id=levels_by_plan_id,
                    ),
                    questions=_questions(candidates),
                )
                answers = response.answers
                served_model = response.model
                thresholds = await _thresholds_for(session, response.config_id)
            except (DecisionModelError, LLMConfigNotConfiguredError) as exc:
                counters["degraded"] += len(candidates)
                # 降级改写 evaluated（观测循环遍历的是它）：触发计划本 tick 记 degraded
                degraded_ids = {plan.id for plan, _q, _l in candidates}
                evaluated = [
                    (
                        plan,
                        quote,
                        L0Result(L0_DEGRADED, l0.trigger_reason, detail=str(exc)),
                    )
                    if plan.id in degraded_ids
                    else (plan, quote, l0)
                    for plan, quote, l0 in evaluated
                ]
                if recorder is not None:
                    async with recorder.step("model_degraded", "判断模型不可用，本 tick 降级纯 L0"):
                        pass

        account = await _account_or_none(session, agent.agent_key) if candidates else None
        for plan, quote, l0 in evaluated:
            choice = _choice_answer(answers, plan.id)
            action, suppression = _decide(l0, choice, thresholds, plan_type=plan.plan_type)
            extra: dict[str, Any] = {}
            if action == ACTION_EXECUTE:
                if account is None:
                    action, suppression = ACTION_SUPPRESS, SUPPRESS_NO_ACCOUNT
                else:
                    step_cm = (
                        recorder.step("order_place", f"计划 {plan.id} 触发下单 {plan.stock_code}")
                        if recorder
                        else nullcontext()
                    )
                    async with step_cm:
                        action, suppression, extra = await _execute_candidate(
                            session, agent, account, plan, price=float(quote["price"]), now=now
                        )
            if action == ACTION_EXECUTE and suppression is None:
                counters["executed"] += 1
            elif action == ACTION_EXECUTE:
                counters["shadow_executed"] += 1
            elif action == ACTION_SUPPRESS:
                counters["suppressed"] += 1
            session.add(
                PaperTradeExecObservation(
                    tick_time=now,
                    trade_date=trade_date,
                    agent_key=agent.agent_key,
                    plan_id=plan.id,
                    stock_code=plan.stock_code,
                    market_snapshot={
                        "price": quote.get("price"),
                        "prev_close": quote.get("prev_close"),
                        "change_pct": quote.get("change_pct"),
                        "l0_detail": l0.detail,
                        **levels_by_plan_id[plan.id].as_dict(),
                        **extra,
                    },
                    l0_verdict=l0.verdict,
                    trigger_reason=l0.trigger_reason,
                    decision_answers=_answers_payload(
                        answers,
                        served_model=served_model,
                        thresholds=thresholds,
                        plan_id=plan.id,
                    ),
                    action=action,
                    suppression_reason=suppression,
                    is_shadow=is_shadow,
                )
            )
        await session.commit()
    return counters


async def run_tail_check(
    session: AsyncSession,
    *,
    trade_date: date,
    now: datetime,
    quotes: dict[str, dict[str, Any]],
    recorders: dict[str, AgentRunRecorder] | None = None,
) -> dict[str, int]:
    """尾盘强检（14:50-15:00，纯 L0）：生效计划集按「条件过期」收口 + 持仓对止损。

    消费对象与 run_tick 同源（``get_intraday_agents``，``intraday_paused`` 冻结
    的 Agent 跳过——其计划集不推进状态、持仓不做止损强检）。收口规则（方案
    #11 §6.2）：带等待窗口（valid_until / max_wait_days / thesis.valid_until）
    且意图仍存活的计划未触发 → ``pending``（等待后续 tick 触发）；纯日内计划
    → ``expired``（与历史行为完全一致）；关联 thesis 已失效的计划 →
    ``expired``（意图消失，不进等待）。状态短路幂等（仅 active 行参与收口，
    保证一份计划集只喂一个会话）；持仓止损强检覆盖该计划集内有计划的持仓
    标的（stop_loss 取计划值），shadow 只落观测。
    """
    counters = {
        "expired": 0,
        "pending": 0,
        "checked": 0,
        "triggered": 0,
        "executed": 0,
        "ex_div_adjusted": 0,
        "ex_div_ratio_unknown": 0,
    }
    agents = await agent_registry.get_intraday_agents(session)
    plan_dates = await _effective_plan_dates(session, trade_date)
    for agent in agents:
        recorder = (recorders or {}).get(agent.agent_key)
        effective_date = plan_dates.get(agent.agent_key)
        if effective_date is None:
            continue
        active_rows = list(
            await session.scalars(
                select(AgentTradePlan).where(
                    AgentTradePlan.agent_key == agent.agent_key,
                    AgentTradePlan.plan_date == effective_date,
                    AgentTradePlan.status == "active",
                )
            )
        )
        thesis_map = await agent_thesis_service.theses_by_ids(
            session, {p.thesis_id for p in active_rows if p.thesis_id is not None}
        )
        for plan in active_rows:
            thesis = thesis_map.get(plan.thesis_id) if plan.thesis_id is not None else None
            if thesis is not None and thesis.status != "active":
                plan.status = "expired"
                plan.invalid_reason = (
                    f"关联交易主张已失效（thesis#{thesis.id} status={thesis.status}）："
                    f"{(thesis.invalidated_reason or '未说明理由')[:160]}"
                )
                counters["expired"] += 1
                continue
            valid_until = plan.valid_until
            if valid_until is None and plan.max_wait_days:
                valid_until = await _advance_trading_days(
                    session, plan.plan_date, plan.max_wait_days
                )
            if valid_until is None and thesis is not None:
                valid_until = thesis.valid_until
            if valid_until is None:
                plan.status = "expired"
                counters["expired"] += 1
            else:
                plan.valid_until = valid_until
                plan.status = "pending"
                counters["pending"] += 1

        account = await _account_or_none(session, agent.agent_key)
        if account is None:
            await session.commit()
            continue
        plan_rows = list(
            await session.scalars(
                select(AgentTradePlan).where(
                    AgentTradePlan.agent_key == agent.agent_key,
                    AgentTradePlan.plan_date == effective_date,
                )
            )
        )
        stop_map: dict[str, tuple[float, date, int]] = {}
        for plan in sorted(plan_rows, key=lambda r: r.id):
            stop_map[plan.stock_code] = (
                float(plan.stop_loss),
                plan.price_basis_date or plan.plan_date,
                plan.id,
            )

        is_shadow = agent.intraday_exec_mode != "active"
        # 止损位折算系数批量并行（尾盘一次，但标的多时串行会拖长窗口）
        ratios = await _ratios_for_codes(
            stop_map, trade_date=trade_date, quotes=quotes
        )
        for code, (stop_loss, basis_date, plan_id) in stop_map.items():
            quote = quotes.get(code)
            price = float(quote["price"]) if quote and quote.get("price") else 0.0
            if quote is None or price <= 0:
                # 止损强检被跳过必须留痕（每日一次，不节流）
                await _trace_quote_unavailable(
                    session,
                    agent_key=agent.agent_key,
                    plan_id=None,
                    stock_code=code,
                    trade_date=trade_date,
                    now=now,
                    quote=quote,
                    detail=(
                        "实时行情快照缺失，止损强检跳过"
                        if quote is None
                        else "停牌或价格无效，止损强检跳过"
                    ),
                    is_shadow=is_shadow,
                    throttle_seconds=None,
                )
                continue
            # 止损位折算到当日 raw 基准（跨除权：未折算会假止损直卖，最危险）
            prev_close = float(quote["prev_close"]) if quote.get("prev_close") else None
            ratio = ratios.get(code)
            if ratio is None:
                # 折算系数不可知 → 止损比价不可信：不触发（宁缺毋假，宁可漏
                # 一次止损也不误卖），写抑制观测留痕
                counters["ex_div_ratio_unknown"] += 1
                session.add(
                    PaperTradeExecObservation(
                        tick_time=now,
                        trade_date=trade_date,
                        agent_key=agent.agent_key,
                        plan_id=None,
                        stock_code=code,
                        market_snapshot={
                            "price": price,
                            "prev_close": prev_close,
                            "stop_loss": stop_loss,
                            "adjust_ratio": None,
                            "price_basis_date": basis_date.isoformat(),
                            "plan_id": plan_id,
                            "window": "tail_check",
                            "l0_detail": "除权折算系数不可知，止损强检跳过（宁缺毋假）",
                        },
                        l0_verdict=L0_NO_ACTION,
                        trigger_reason=None,
                        decision_answers=None,
                        action=ACTION_SUPPRESS,
                        suppression_reason=SUPPRESS_EX_DIV_RATIO_UNKNOWN,
                        is_shadow=is_shadow,
                    )
                )
                continue
            adjusted_stop = stop_loss * ratio
            counters["checked"] += 1
            if ratio != 1.0:
                counters["ex_div_adjusted"] += 1
            if price > adjusted_stop:
                continue
            counters["triggered"] += 1
            step_cm = (
                recorder.step("tail_stop", f"尾盘止损强检 {code}")
                if recorder and not is_shadow
                else nullcontext()
            )
            async with step_cm:
                action, suppression, extra = await execute_tail_stop(
                    session, agent, account, stock_code=code, price=price
                )
            if action == ACTION_EXECUTE and suppression is None:
                counters["executed"] += 1
            session.add(
                PaperTradeExecObservation(
                    tick_time=now,
                    trade_date=trade_date,
                    agent_key=agent.agent_key,
                    plan_id=None,
                    stock_code=code,
                    market_snapshot={
                        "price": price,
                        "stop_loss": adjusted_stop,
                        "adjust_ratio": ratio,
                        "price_basis_date": basis_date.isoformat(),
                        "window": "tail_check",
                        **extra,
                    },
                    l0_verdict=L0_TRIGGERED,
                    trigger_reason=REASON_STOP_LOSS,
                    decision_answers=None,
                    action=action,
                    suppression_reason=suppression,
                    is_shadow=is_shadow,
                )
            )
        await session.commit()
        await _reconcile_pending_orders(session, agent)
    return counters


async def _advance_trading_days(
    session: AsyncSession, start: date, days: int
) -> date | None:
    """自 start 推进 days 个交易日（max_wait_days → valid_until 换算，统一口径）。"""
    return await trade_calendar_service.advance_trading_days(session, start, days)


async def _effective_plan_dates(
    session: AsyncSession, trade_date: date
) -> dict[str, date]:
    """各 active Agent「≤ trade_date 的最新一份」计划日期。

    计划于 T 日盘后生成（plan_date=T），实际供 T+1 起的盘中会话消费，
    故消费按各 Agent 最近一份而非精确当日匹配；当日尾盘强检会把消费过
    的计划收口（纯日内 expired / 跨日 pending），跨日 pending 行由 tick
    的第二分支持续纳入触发范围直至 valid_until。
    """
    rows = await session.execute(
        select(AgentTradePlan.agent_key, func.max(AgentTradePlan.plan_date))
        .join(TradingAgent, TradingAgent.agent_key == AgentTradePlan.agent_key)
        .where(TradingAgent.status == "active", AgentTradePlan.plan_date <= trade_date)
        .group_by(AgentTradePlan.agent_key)
    )
    return {str(agent_key): plan_date for agent_key, plan_date in rows.all()}


async def plan_stock_codes(session: AsyncSession, *, trade_date: date) -> set[str]:
    """active Agent 生效计划集（各 agent 最近一份 ≤ 当日）标的集合。

    驻留壳按 tick 拉行情的取数范围；不含 status 过滤（与尾盘强检的
    持仓止损口径一致，已触发/已过期行仍在取数范围内）。
    """
    dates = await _effective_plan_dates(session, trade_date)
    if not dates:
        return set()
    rows = await session.scalars(
        select(AgentTradePlan.stock_code).where(
            tuple_(AgentTradePlan.agent_key, AgentTradePlan.plan_date).in_(
                list(dates.items())
            )
        )
    )
    return {str(code) for code in rows}


async def load_minute_bars(
    session: AsyncSession,
    *,
    codes: set[str],
    trade_date: date,
) -> dict[str, list[list[Any]]]:
    """读当日分钟线序列（``quote_kline_stock_minute``，tencent 盘中采集供给）。

    返回 ``{stock_code: [[HH:MM, 收盘, 成交量], ...]}``（按时间升序），
    供 tick 行情状态注入分时形态输入；无数据标的不出现在结果中。
    """
    if not codes:
        return {}
    day_start = datetime.combine(trade_date, dt_time.min, tzinfo=CN_TZ)
    day_end = day_start + timedelta(days=1)
    rows = await session.execute(
        select(
            KlineMinute.stock_code,
            KlineMinute.trade_time,
            KlineMinute.close,
            KlineMinute.volume,
        )
        .where(
            KlineMinute.stock_code.in_(codes),
            KlineMinute.trade_time >= day_start,
            KlineMinute.trade_time < day_end,
        )
        .order_by(KlineMinute.stock_code, KlineMinute.trade_time)
    )
    bars: dict[str, list[list[Any]]] = {}
    for code, trade_time, close, volume in rows.all():
        bars.setdefault(str(code), []).append(
            [
                trade_time.astimezone(CN_TZ).strftime("%H:%M"),
                float(close),
                int(volume or 0),
            ]
        )
    return bars
