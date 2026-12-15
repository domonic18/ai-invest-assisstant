"""盘中自主执行链服务测试（批次 8 PR-1）。

覆盖：L0 比价边界（买点区间/涨跌停触板/止损纪律否决/卖出止盈止损）、
L2 阈值分档与抑制原因、run_tick shadow 全链路留痕绝不下单、
判断模型异常 advisory 降级、active 真实下单推进状态机、
run_tail_check 状态短路幂等与持仓止损强检、plan_stock_codes。
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.decision_model.contracts import (
    DEFAULT_THRESHOLDS,
    JudgeChoiceAnswer,
    JudgeResponse,
    JudgeUsage,
)
from app.core.decision_model.errors import DecisionModelError
from app.services.trading import agent_intraday_decision as dec
from app.services.trading import agent_intraday_exec as exe
from app.services.trading import agent_intraday_service as svc
from app.services.trading.agent_intraday_questions import (
    CHOICE_ACTION_ABANDON,
    CHOICE_ACTION_EXECUTE,
    CHOICE_ACTION_WAIT,
    CHOICE_INTRADAY_ACTION_BUY,
    CHOICE_INTRADAY_ACTION_SELL,
    NOUL_BUY_TIMING,
    NOUL_EXIT_TIMING,
    SCORE_MARKET_SUPPORT,
)
from app.services.trading.agent_trade_service import RiskRejectedError
from app.services.trading.errors import AgentAccountNotDesignatedError

_DATE = date(2026, 9, 29)
_NOW = datetime(2026, 9, 29, 2, 0, tzinfo=timezone.utc)
THRESHOLDS = DEFAULT_THRESHOLDS


def _plan(**overrides: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": 1,
        "agent_key": "short-line",
        "plan_date": _DATE,
        "stock_code": "600000",
        "plan_type": "buy",
        "strategy": "s",
        "buy_zone_low": Decimal("9.80"),
        "buy_zone_high": Decimal("10.20"),
        "target_price": Decimal("11.00"),
        "stop_loss": Decimal("9.50"),
        "position_pct": Decimal("20.00"),
        "status": "active",
        "selection_id": None,
        "basis": "b",
        "triggered_cl_ord_id": None,
        "triggered_at": None,
        "thesis_id": None,
        "valid_until": None,
        "max_wait_days": None,
        "price_basis_date": None,
        "raw": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _quote(price: float, prev_close: float = 10.0, name: str = "浦发银行") -> dict:
    return {
        "price": price,
        "prev_close": prev_close,
        "change_pct": round((price - prev_close) / prev_close * 100, 2),
        "name": name,
    }


def _agent(mode: str = "shadow") -> SimpleNamespace:
    return SimpleNamespace(agent_key="short-line", intraday_exec_mode=mode)


def _choice(plan_id: int, picked: str, confidence: float) -> JudgeChoiceAnswer:
    return JudgeChoiceAnswer(
        type="choice", choice=picked, probabilities={picked: confidence}, confidence=confidence
    )


def _response(answers: dict) -> JudgeResponse:
    return JudgeResponse(
        model="jev-test",
        answers=answers,
        usage=JudgeUsage(input_tokens=10, output_tokens=5, cost=None),
        request_id=None,
        latency_ms=1,
        config_id=None,
    )


def _session(
    scalars_result: list | None = None,
    rowcount: int = 1,
    plan_dates: list[tuple[str, date]] | None = None,
) -> MagicMock:
    """Mock 会话：execute 兼顾两种消费——生效计划日期查询（rows.all()）
    与计划状态推进 UPDATE（rowcount）。"""
    session = MagicMock()
    session.scalars = AsyncMock(return_value=scalars_result or [])
    exec_result = MagicMock(rowcount=rowcount)
    exec_result.all.return_value = (
        plan_dates if plan_dates is not None else [("short-line", _DATE)]
    )
    session.execute = AsyncMock(return_value=exec_result)
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def _observations(session: MagicMock) -> list:
    return [call.args[0] for call in session.add.call_args_list]


@pytest.mark.unit
class TestEvaluateL0:
    def test_buy_in_zone_triggered(self) -> None:
        result = svc.evaluate_l0(_plan(), price=10.0, prev_close=10.0)
        assert result.verdict == dec.L0_TRIGGERED
        assert result.trigger_reason == dec.REASON_BUY_ZONE

    def test_buy_zone_boundaries_inclusive(self) -> None:
        assert svc.evaluate_l0(_plan(), price=9.80, prev_close=10.0).verdict == dec.L0_TRIGGERED
        assert svc.evaluate_l0(_plan(), price=10.20, prev_close=10.0).verdict == dec.L0_TRIGGERED

    def test_buy_below_zone_near_trigger(self) -> None:
        result = svc.evaluate_l0(_plan(), price=9.60, prev_close=10.0)
        assert result.verdict == dec.L0_NEAR_TRIGGER

    def test_buy_above_zone_no_chase(self) -> None:
        result = svc.evaluate_l0(_plan(), price=10.50, prev_close=10.0)
        assert result.verdict == dec.L0_NO_ACTION
        assert not result.reject

    def test_buy_below_stop_discipline_reject(self) -> None:
        result = svc.evaluate_l0(_plan(), price=9.40, prev_close=10.0)
        assert result.verdict == dec.L0_NO_ACTION
        assert result.reject

    def test_buy_missing_zone_reject(self) -> None:
        result = svc.evaluate_l0(_plan(buy_zone_low=None, buy_zone_high=None), price=10.0, prev_close=10.0)
        assert result.verdict == dec.L0_NO_ACTION
        assert result.reject

    def test_buy_at_limit_up_not_chased(self) -> None:
        """买点区间内触板涨停按不可成交处理（昨收 9.25 → 10% 板 10.175）。"""
        result = svc.evaluate_l0(_plan(), price=10.20, prev_close=9.25)
        assert result.verdict == dec.L0_NO_ACTION
        assert not result.reject

    def test_buy_below_limit_up_triggered(self) -> None:
        """区间内但未触板（昨收 9.30 → 板价 10.23）正常触发。"""
        assert svc.evaluate_l0(_plan(), price=10.20, prev_close=9.30).verdict == dec.L0_TRIGGERED

    def test_st_limit_band_uses_5pct(self) -> None:
        """ST 5% 板：昨收 9.6 → 板价 10.08，10.10 触板不追；非 ST 同价正常触发。"""
        result = svc.evaluate_l0(_plan(), price=10.10, prev_close=9.60, stock_name="ST 星源")
        assert result.verdict == dec.L0_NO_ACTION
        assert svc.evaluate_l0(_plan(), price=10.10, prev_close=9.60).verdict == dec.L0_TRIGGERED

    def test_buy_without_prev_close_skips_limit_check(self) -> None:
        assert svc.evaluate_l0(_plan(), price=10.0, prev_close=None).verdict == dec.L0_TRIGGERED

    def test_sell_target_triggered(self) -> None:
        plan = _plan(plan_type="sell")
        result = svc.evaluate_l0(plan, price=11.0, prev_close=10.0)
        assert result.verdict == dec.L0_TRIGGERED
        assert result.trigger_reason == dec.REASON_TARGET

    def test_sell_stop_loss_triggered(self) -> None:
        plan = _plan(plan_type="sell")
        result = svc.evaluate_l0(plan, price=9.50, prev_close=10.0)
        assert result.verdict == dec.L0_TRIGGERED
        assert result.trigger_reason == dec.REASON_STOP_LOSS

    def test_sell_between_no_action(self) -> None:
        plan = _plan(plan_type="sell")
        assert svc.evaluate_l0(plan, price=10.0, prev_close=10.0).verdict == dec.L0_NO_ACTION


@pytest.mark.unit
class TestEvaluatePlanSanity:
    """buy 计划死单体检：结构性脱锚即终结（治生成端幻觉价格的执行侧兜底）。"""

    def test_far_above_zone_invalid(self) -> None:
        reason = svc.evaluate_plan_sanity(_plan(), price=14.0)
        assert reason is not None
        assert "追高无意义" in reason

    def test_zone_high_boundary_not_invalid(self) -> None:
        # 10.2 × 1.3 = 13.26：恰在阈值不判死单（留给 L0 不追高逻辑）
        assert svc.evaluate_plan_sanity(_plan(), price=13.26) is None

    def test_deep_below_stop_invalid(self) -> None:
        reason = svc.evaluate_plan_sanity(_plan(), price=7.0)
        assert reason is not None
        assert "深度破位" in reason

    def test_stop_boundary_not_invalid(self) -> None:
        # 9.5 × 0.8 = 7.6：恰在阈值不判死单（止损上下是 L0 纪律否决的领地）
        assert svc.evaluate_plan_sanity(_plan(), price=7.6) is None

    def test_in_zone_passes(self) -> None:
        assert svc.evaluate_plan_sanity(_plan(), price=10.0) is None

    def test_zone_missing_stop_rule_still_applies(self) -> None:
        plan = _plan(buy_zone_low=None, buy_zone_high=None)
        assert svc.evaluate_plan_sanity(plan, price=7.0) is not None

    def test_sell_plan_never_invalid(self) -> None:
        """sell 是保护性离场，不设死单语义。"""
        plan = _plan(plan_type="sell", buy_zone_low=None, buy_zone_high=None)
        assert svc.evaluate_plan_sanity(plan, price=50.0) is None
        assert svc.evaluate_plan_sanity(plan, price=1.0) is None


@pytest.mark.unit
class TestDecide:
    def test_execute_at_fund_action(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        assert svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, THRESHOLDS.fund_action), THRESHOLDS, plan_type="buy"
        ) == (
            dec.ACTION_EXECUTE,
            None,
        )

    def test_execute_below_fund_action_waits(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        assert svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, 0.70), THRESHOLDS, plan_type="buy"
        ) == (dec.ACTION_WAIT, None)

    def test_execute_below_observe_suppressed(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        action, suppression = svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, 0.50), THRESHOLDS, plan_type="buy"
        )
        assert (action, suppression) == (dec.ACTION_SUPPRESS, dec.SUPPRESS_BELOW_THRESHOLD)

    def test_wait_choice(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        assert svc._decide(l0, (CHOICE_ACTION_WAIT, 0.90), THRESHOLDS, plan_type="buy") == (
            dec.ACTION_WAIT,
            None,
        )

    def test_wait_choice_low_confidence_suppressed(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        action, suppression = svc._decide(
            l0, (CHOICE_ACTION_WAIT, 0.30), THRESHOLDS, plan_type="buy"
        )
        assert (action, suppression) == (dec.ACTION_SUPPRESS, dec.SUPPRESS_BELOW_THRESHOLD)

    def test_abandon_choice(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        assert svc._decide(
            l0, (CHOICE_ACTION_ABANDON, 0.90), THRESHOLDS, plan_type="buy"
        ) == (
            dec.ACTION_ABANDON,
            None,
        )

    def test_missing_choice_is_model_degraded(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        action, suppression = svc._decide(l0, None, THRESHOLDS, plan_type="buy")
        assert (action, suppression) == (dec.ACTION_SUPPRESS, dec.SUPPRESS_MODEL_DEGRADED)

    def test_near_trigger_waits_regardless_of_choice(self) -> None:
        l0 = svc.L0Result(dec.L0_NEAR_TRIGGER)
        assert svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, 0.99), THRESHOLDS, plan_type="buy"
        ) == (
            dec.ACTION_WAIT,
            None,
        )

    def test_l0_reject_suppressed(self) -> None:
        l0 = svc.L0Result(dec.L0_NO_ACTION, reject=True)
        assert svc._decide(l0, None, THRESHOLDS, plan_type="buy") == (
            dec.ACTION_SUPPRESS,
            dec.SUPPRESS_L0_REJECT,
        )

    def test_plain_no_action_has_no_decision(self) -> None:
        assert svc._decide(svc.L0Result(dec.L0_NO_ACTION), None, THRESHOLDS, plan_type="buy") == (
            None,
            None,
        )

    def test_sell_execute_at_exit_action_gate(self) -> None:
        """卖出离场 execute 闸门降档：0.6-0.85 区间即执行（开仓仍要求 fund_action）。"""
        for reason in (dec.REASON_STOP_LOSS, dec.REASON_TARGET):
            l0 = svc.L0Result(dec.L0_TRIGGERED, reason)
            assert svc._decide(
                l0, (CHOICE_ACTION_EXECUTE, 0.70), THRESHOLDS, plan_type="sell"
            ) == (dec.ACTION_EXECUTE, None)

    def test_sell_execute_boundary_inclusive(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_STOP_LOSS)
        assert svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, THRESHOLDS.exit_action), THRESHOLDS, plan_type="sell"
        ) == (dec.ACTION_EXECUTE, None)

    def test_sell_execute_below_exit_gate_suppressed(self) -> None:
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_STOP_LOSS)
        action, suppression = svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, 0.59), THRESHOLDS, plan_type="sell"
        )
        assert (action, suppression) == (dec.ACTION_SUPPRESS, dec.SUPPRESS_BELOW_THRESHOLD)

    def test_buy_in_exit_band_still_waits(self) -> None:
        """0.6-0.85 区间对买入仍是 wait（分档只放宽离场）。"""
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        assert svc._decide(
            l0, (CHOICE_ACTION_EXECUTE, 0.70), THRESHOLDS, plan_type="buy"
        ) == (dec.ACTION_WAIT, None)


@pytest.mark.unit
class TestQuestionAssembly:
    """state 计划上下文与动作题面方向分变体（判断模型不再盲答）。"""

    def test_state_sell_plan_context(self) -> None:
        plan = _plan(id=7, plan_type="sell")
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_STOP_LOSS)
        state = svc._state(
            trade_date=_DATE,
            quotes={"600000": _quote(9.40)},
            index_snapshot={"code": "000001"},
            candidates=[(plan, _quote(9.40), l0)],
        )
        entry = state["plans"]["7"]
        assert entry["stock_code"] == "600000"
        assert entry["direction"] == "卖出"
        assert entry["trigger"] == "击穿止损线"
        assert entry["levels"] == {"stop_loss": 9.5, "target_price": 11.0}
        assert entry["price"] == 9.40
        assert state["index"] == {"code": "000001"}

    def test_state_buy_plan_context(self) -> None:
        plan = _plan(id=1)
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        state = svc._state(
            trade_date=_DATE,
            quotes={"600000": _quote(10.0)},
            index_snapshot=None,
            candidates=[(plan, _quote(10.0), l0)],
        )
        entry = state["plans"]["1"]
        assert entry["direction"] == "买入"
        assert entry["trigger"] == "进入买点区间"
        assert entry["levels"] == {
            "stop_loss": 9.5,
            "buy_zone_low": 9.8,
            "buy_zone_high": 10.2,
        }

    def test_state_injects_minute_bars(self) -> None:
        """分时形态题的数据供给：当日分钟线序列随计划上下文注入 state。"""
        plan = _plan(id=1)
        l0 = svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)
        bars = {"600000": [["09:30", 9.67, 307000], ["09:31", 9.66, 2748800]]}
        state = svc._state(
            trade_date=_DATE,
            quotes={"600000": _quote(10.0)},
            index_snapshot=None,
            candidates=[(plan, _quote(10.0), l0)],
            minute_bars=bars,
        )
        assert state["plans"]["1"]["minute_bars"] == bars["600000"]

        # 无分时数据（采集未就绪）置 None，不阻塞判断
        state_none = svc._state(
            trade_date=_DATE,
            quotes={"600000": _quote(10.0)},
            index_snapshot=None,
            candidates=[(plan, _quote(10.0), l0)],
        )
        assert state_none["plans"]["1"]["minute_bars"] is None

    async def test_run_tick_passes_minute_bars_to_model(self) -> None:
        """run_tick 透传分钟序列到判断模型 state（接线防回归）。"""
        plans = [_plan(id=1, plan_type="sell")]
        session = _session(scalars_result=plans)
        bars = {"600000": [["09:30", 9.67, 307000]]}
        with (
            patch.object(
                svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])
            ),
            patch.object(svc, "ask_decision", AsyncMock(return_value=_response({}))) as ask_mock,
            patch.object(
                exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())
            ),
            patch.object(exe, "execute_agent_order", AsyncMock()),
        ):
            await svc.run_tick(
                session,
                trade_date=_DATE,
                now=_NOW,
                quotes={"600000": _quote(9.40)},
                minute_bars=bars,
            )
        state = ask_mock.await_args.kwargs["state"]
        assert state["plans"]["1"]["minute_bars"] == bars["600000"]

    async def test_load_minute_bars_groups_by_code(self) -> None:
        """按标的分组升序；UTC 时间戳转北京 HH:MM；空量归 0。"""
        rows = [
            ("600000", datetime(2026, 9, 29, 1, 30, tzinfo=timezone.utc), Decimal("9.67"), 307000),
            ("600000", datetime(2026, 9, 29, 1, 31, tzinfo=timezone.utc), Decimal("9.66"), 2748800),
            ("000001", datetime(2026, 9, 29, 1, 31, tzinfo=timezone.utc), Decimal("11.76"), None),
        ]
        session = MagicMock()
        session.execute = AsyncMock(
            return_value=MagicMock(all=MagicMock(return_value=rows))
        )
        bars = await svc.load_minute_bars(
            session, codes={"600000", "000001"}, trade_date=_DATE
        )
        assert bars["600000"] == [["09:30", 9.67, 307000], ["09:31", 9.66, 2748800]]
        assert bars["000001"] == [["09:31", 11.76, 0]]

    async def test_load_minute_bars_empty_codes_short_circuit(self) -> None:
        session = MagicMock()
        session.execute = AsyncMock()
        assert await svc.load_minute_bars(session, codes=set(), trade_date=_DATE) == {}
        session.execute.assert_not_awaited()

    def test_action_question_split_by_direction(self) -> None:
        buy = _plan(id=1, plan_type="buy")
        sell = _plan(id=2, plan_type="sell")
        questions = svc._questions(
            [
                (buy, _quote(10.0), svc.L0Result(dec.L0_TRIGGERED, dec.REASON_BUY_ZONE)),
                (sell, _quote(9.40), svc.L0Result(dec.L0_TRIGGERED, dec.REASON_STOP_LOSS)),
            ]
        )
        assert questions["1:action"] is CHOICE_INTRADAY_ACTION_BUY
        assert questions["2:action"] is CHOICE_INTRADAY_ACTION_SELL
        # sell 放弃选项收敛为"非有效跌破"语义，不再泛化"破位即放弃"
        assert "保留仓位" in questions["2:action"].criteria[CHOICE_ACTION_ABANDON]
        assert "卖出离场" in questions["2:action"].criteria[CHOICE_ACTION_EXECUTE]
        # 分时题沿用既有方向拆分，大盘题共用
        assert questions["1:noul"] is NOUL_BUY_TIMING
        assert questions["2:noul"] is NOUL_EXIT_TIMING
        assert questions["1:score"] is questions["2:score"] is SCORE_MARKET_SUPPORT

    async def test_run_tick_passes_plan_state_to_model(self) -> None:
        """run_tick 组装的 state 含触发计划上下文（接线防回归）。"""
        plans = [_plan(id=1, plan_type="sell")]
        session = _session(scalars_result=plans)
        with (
            patch.object(
                svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])
            ),
            patch.object(svc, "ask_decision", AsyncMock(return_value=_response({}))) as ask_mock,
            patch.object(
                exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())
            ),
            patch.object(exe, "execute_agent_order", AsyncMock()),
        ):
            await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(9.40)}
            )
        state = ask_mock.await_args.kwargs["state"]
        assert state["plans"]["1"]["direction"] == "卖出"
        assert state["plans"]["1"]["trigger"] == "击穿止损线"


@pytest.mark.unit
class TestRunTick:
    async def _run(
        self,
        session: MagicMock,
        agent: SimpleNamespace,
        plans: list,
        quotes: dict,
        answers: dict | None = None,
        ask_error: Exception | None = None,
    ) -> tuple[dict[str, int], AsyncMock]:
        """shadow 语义 run_tick：判断/账户/下单/对账全部 mock，返回 (counters, order_mock)。"""
        with (
            patch.object(
                svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[agent])
            ),
            patch.object(
                svc,
                "ask_decision",
                AsyncMock(side_effect=ask_error, return_value=_response(answers or {})),
            ),
            patch.object(
                exe.account_service,
                "resolve_agent_account",
                AsyncMock(return_value=SimpleNamespace()),
            ),
            patch.object(svc, "_reconcile_pending_orders", AsyncMock()),
            patch.object(exe, "execute_agent_order", AsyncMock()) as order_mock,
        ):
            counters = await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes=quotes, recorders={}
            )
        return counters, order_mock

    async def test_shadow_full_chain_no_order(self) -> None:
        """shadow 触发计划只落观测，绝不下单（execute_agent_order 未调用）。"""
        plans = [
            _plan(id=1, stock_code="600000"),
            _plan(id=2, stock_code="000001"),
            _plan(id=3, stock_code="300001"),
        ]
        quotes = {
            "600000": _quote(10.0),
            "000001": _quote(9.60),
            "300001": _quote(10.50),
        }
        answers = {"1:action": _choice(1, CHOICE_ACTION_EXECUTE, 0.90)}
        session = _session(scalars_result=plans)
        counters, order_mock = await self._run(session, _agent("shadow"), plans, quotes, answers)
        order_mock.assert_not_called()
        assert counters["evaluated"] == 3
        assert counters["candidates"] == 1
        assert counters["shadow_executed"] == 1
        assert counters["executed"] == 0

        rows = {row.stock_code: row for row in _observations(session)}
        assert rows["600000"].action == dec.ACTION_EXECUTE
        assert rows["600000"].suppression_reason == dec.SUPPRESS_SHADOW
        assert rows["600000"].is_shadow is True
        assert rows["600000"].l0_verdict == dec.L0_TRIGGERED
        assert rows["600000"].trigger_reason == dec.REASON_BUY_ZONE
        assert rows["000001"].action == dec.ACTION_WAIT
        assert rows["000001"].l0_verdict == dec.L0_NEAR_TRIGGER
        assert rows["300001"].action is None
        assert rows["300001"].l0_verdict == dec.L0_NO_ACTION
        session.commit.assert_awaited_once()

    async def test_model_error_degrades_to_pure_l0(self) -> None:
        """判断模型异常 advisory 降级：触发计划记 model_degraded，不用阈值近似。"""
        plans = [_plan(id=1)]
        session = _session(scalars_result=plans)
        counters, order_mock = await self._run(
            session,
            _agent("shadow"),
            plans,
            {"600000": _quote(10.0)},
            ask_error=DecisionModelError("boom"),
        )
        order_mock.assert_not_called()
        assert counters["degraded"] == 1
        row = _observations(session)[0]
        assert row.l0_verdict == dec.L0_DEGRADED
        assert row.action == dec.ACTION_SUPPRESS
        assert row.suppression_reason == dec.SUPPRESS_MODEL_DEGRADED

    async def test_active_orders_and_advances_plan(self) -> None:
        """active 模式触发即真实下单（context=scheduled）并推进计划状态机。"""
        plans = [_plan(id=1)]
        session = _session(scalars_result=plans)
        account = SimpleNamespace()
        order_result = {"cl_ord_id": "CL1"}
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("active")])),
            patch.object(svc, "_effective_plan_dates", AsyncMock(return_value={"short-line": _DATE})),
            patch.object(svc, "_reconcile_pending_orders", AsyncMock()),
            patch.object(svc, "ask_decision", AsyncMock(return_value=_response({"1:action": _choice(1, CHOICE_ACTION_EXECUTE, 0.90)}))),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=account)),
            patch.object(exe, "_buy_volume", AsyncMock(return_value=100)),
            patch.object(exe, "execute_agent_order", AsyncMock(return_value=order_result)) as order_mock,
        ):
            counters = await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(10.0)}
            )
        assert counters["executed"] == 1
        order_mock.assert_awaited_once()
        kwargs = order_mock.await_args.kwargs
        assert kwargs["symbol"] == "600000"
        assert kwargs["side"] == "buy"
        assert kwargs["volume"] == 100
        assert kwargs["context"] == "scheduled"
        assert kwargs["plan_id"] == 1
        assert kwargs["account"] is account
        session.execute.assert_awaited_once()  # 计划状态 UPDATE
        row = _observations(session)[0]
        assert row.is_shadow is False
        assert row.action == dec.ACTION_EXECUTE
        assert row.suppression_reason is None
        assert row.market_snapshot["cl_ord_id"] == "CL1"

    async def test_active_risk_rejected_suppressed(self) -> None:
        plans = [_plan(id=1)]
        session = _session(scalars_result=plans)
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("active")])),
            patch.object(svc, "_reconcile_pending_orders", AsyncMock()),
            patch.object(svc, "ask_decision", AsyncMock(return_value=_response({"1:action": _choice(1, CHOICE_ACTION_EXECUTE, 0.90)}))),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(exe, "_buy_volume", AsyncMock(return_value=100)),
            patch.object(exe, "execute_agent_order", AsyncMock(side_effect=RiskRejectedError("仓位超限"))),
        ):
            counters = await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(10.0)}
            )
        assert counters["suppressed"] == 1
        row = _observations(session)[0]
        assert row.action == dec.ACTION_SUPPRESS
        assert row.suppression_reason == dec.SUPPRESS_RISK_REJECTED

    async def test_missing_quote_writes_throttled_trace(self) -> None:
        """行情缺失：本拍不评判但写 quote_unavailable 留痕观测（沉默治理）。"""
        plan = _plan(id=1)
        session = _session(scalars_result=[plan])
        session.scalar = AsyncMock(return_value=0)  # 节流窗口内无已有留痕
        counters, order_mock = await self._run(session, _agent("shadow"), [plan], {})
        order_mock.assert_not_called()
        assert counters["evaluated"] == 0
        assert counters["quote_unavailable"] == 1
        row = _observations(session)[0]
        assert row.plan_id == 1
        assert row.stock_code == "600000"
        assert row.l0_verdict == dec.L0_NO_ACTION
        assert row.trigger_reason is None
        assert row.action == dec.ACTION_SUPPRESS
        assert row.suppression_reason == dec.SUPPRESS_QUOTE_UNAVAILABLE
        assert row.market_snapshot["window"] == "quote_unavailable"
        assert row.market_snapshot["l0_detail"] == "实时行情快照缺失"

    async def test_suspended_price_zero_traced_as_suspended(self) -> None:
        """价格无效（停牌/脏数据）：留痕 detail 区分「停牌或价格无效」。"""
        plan = _plan(id=1)
        session = _session(scalars_result=[plan])
        session.scalar = AsyncMock(return_value=0)
        counters, _ = await self._run(
            session, _agent("shadow"), [plan], {"600000": {"price": 0.0, "prev_close": 10.0}}
        )
        assert counters["evaluated"] == 0
        assert counters["quote_unavailable"] == 1
        row = _observations(session)[0]
        assert row.market_snapshot["l0_detail"] == "停牌或价格无效"
        assert row.market_snapshot["price"] == 0.0

    async def test_missing_quote_trace_throttled(self) -> None:
        """节流窗口内已有留痕：不重复写观测，计数器仍递增。"""
        plan = _plan(id=1)
        session = _session(scalars_result=[plan])
        session.scalar = AsyncMock(return_value=1)  # 窗口内已有留痕
        counters, _ = await self._run(session, _agent("shadow"), [plan], {})
        assert counters["quote_unavailable"] == 1
        assert _observations(session) == []

    async def test_reconcile_runs_on_quiet_tick(self) -> None:
        """评判集为空（无行情）也要对账：成交终态回填不依赖本拍评判。"""
        session = _session(scalars_result=[])
        reconcile_mock = AsyncMock()
        with (
            patch.object(
                svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("active")])
            ),
            patch.object(svc, "_reconcile_pending_orders", reconcile_mock),
        ):
            counters = await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes={}
            )
        reconcile_mock.assert_awaited_once()
        assert counters["evaluated"] == 0

    async def test_structurally_detached_plan_invalidated(self) -> None:
        """死单体检命中：置 invalid 终态 + plan_invalid 观测留痕，不进评判不下单。"""
        plans = [_plan(id=1)]
        session = _session(scalars_result=plans)
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(svc, "_effective_plan_dates", AsyncMock(return_value={"short-line": _DATE})),
            patch.object(svc, "_reconcile_pending_orders", AsyncMock()),
            patch.object(svc, "ask_decision", AsyncMock(return_value=_response({}))) as ask_mock,
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(exe, "execute_agent_order", AsyncMock()) as order_mock,
        ):
            # 14.0 > 区间上沿 10.2 × 1.3 = 13.26 → 结构性脱锚
            counters = await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(14.0)}
            )
        order_mock.assert_not_called()
        ask_mock.assert_not_awaited()  # 死单不进判断模型
        assert counters["invalidated"] == 1
        assert counters["evaluated"] == 0
        session.execute.assert_awaited_once()  # 计划置 invalid UPDATE
        row = _observations(session)[0]
        assert row.plan_id == 1
        assert row.l0_verdict == dec.L0_NO_ACTION
        assert row.trigger_reason is None
        assert row.action == dec.ACTION_SUPPRESS
        assert row.suppression_reason == dec.SUPPRESS_PLAN_INVALID
        assert row.is_shadow is True
        assert row.market_snapshot["window"] == "plan_sanity"
        assert "追高无意义" in row.market_snapshot["l0_detail"]


@pytest.mark.unit
class TestRunTickExDiv:
    """跨除权比价（计划价位在旧 raw 基准、实时价在新基准）。"""

    async def _run(
        self,
        ratio: float | None,
        *,
        plan: SimpleNamespace,
        answers: dict | None = None,
    ) -> tuple[dict[str, int], list]:
        session = _session(scalars_result=[plan])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(svc, "_effective_plan_dates", AsyncMock(return_value={"short-line": _DATE})),
            patch.object(svc, "_reconcile_pending_orders", AsyncMock()),
            patch.object(svc, "adjust_ratio", AsyncMock(return_value=ratio)),
            patch.object(svc, "ask_decision", AsyncMock(return_value=_response(answers or {}))),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(exe, "execute_agent_order", AsyncMock()),
        ):
            counters = await svc.run_tick(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(10.68)}
            )
        return counters, _observations(session)

    def _plan(self, **overrides: object) -> SimpleNamespace:
        base: dict[str, object] = {
            "id": 1,
            "buy_zone_low": Decimal("10.60"),
            "buy_zone_high": Decimal("10.90"),
            "stop_loss": Decimal("10.70"),
            "price_basis_date": date(2026, 9, 28),
        }
        base.update(overrides)
        return _plan(**base)

    async def test_unadjusted_ratio_triggers_false_stop_reject(self) -> None:
        """未折算：现价 10.68 ≤ 存量止损 10.70 → 纪律否决（假止损路径）。"""
        counters, rows = await self._run(1.0, plan=self._plan())
        assert counters["evaluated"] == 1
        assert counters["candidates"] == 0
        assert rows[0].suppression_reason == dec.SUPPRESS_L0_REJECT
        assert "跌破止损位" in rows[0].market_snapshot["l0_detail"]

    async def test_adjusted_ratio_avoids_false_reject(self) -> None:
        """折算后止损 10.27：现价 10.68 不再被否决，买点区间按折算后判定。

        计划买区 11.12~11.40（04-20 基准）→ 折算后 10.67~10.94，现价 10.68 落在区内。
        """
        counters, rows = await self._run(
            0.959928,
            plan=self._plan(
                buy_zone_low=Decimal("11.12"), buy_zone_high=Decimal("11.40")
            ),
            answers={"1:action": _choice(1, CHOICE_ACTION_EXECUTE, 0.90)},
        )
        assert counters["ex_div_adjusted"] == 1
        assert counters["candidates"] == 1
        assert rows[0].trigger_reason == dec.REASON_BUY_ZONE
        assert rows[0].action == dec.ACTION_EXECUTE
        assert rows[0].market_snapshot["adjust_ratio"] == 0.959928
        assert rows[0].market_snapshot["price_basis_date"] == "2026-09-28"
        assert rows[0].market_snapshot["stop_loss"] == pytest.approx(10.70 * 0.959928)

    async def test_unknown_ratio_skips_stop_reject(self) -> None:
        """折算系数不可知：止损不参与比价（不再因未折算价位否决买入）。"""
        counters, rows = await self._run(None, plan=self._plan())
        assert counters["ex_div_ratio_unknown"] == 1
        assert counters["ex_div_adjusted"] == 0
        assert rows[0].trigger_reason == dec.REASON_BUY_ZONE
        assert rows[0].suppression_reason != dec.SUPPRESS_L0_REJECT
        assert rows[0].market_snapshot["adjust_ratio"] is None
        assert rows[0].market_snapshot["stop_comparable"] is False


@pytest.mark.unit
class TestRunTailCheck:
    async def test_shadow_tail_stop_observation(self) -> None:
        """尾盘强检跌破止损：shadow 落观测不下单；纯日内计划条件过期置 expired。"""
        session = _session(scalars_result=[_plan(id=1, stop_loss=Decimal("9.50"))])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(exe, "execute_agent_order", AsyncMock()) as order_mock,
        ):
            counters = await svc.run_tail_check(
                session,
                trade_date=_DATE,
                now=_NOW,
                quotes={"600000": _quote(9.40)},
                recorders={},
            )
            order_mock.assert_not_called()
        assert counters == {
            "expired": 1, "pending": 0, "checked": 1, "triggered": 1, "executed": 0,
            "ex_div_adjusted": 0, "ex_div_ratio_unknown": 0,
        }
        row = _observations(session)[0]
        assert row.plan_id is None
        assert row.l0_verdict == dec.L0_TRIGGERED
        assert row.trigger_reason == dec.REASON_STOP_LOSS
        assert row.action == dec.ACTION_EXECUTE
        assert row.suppression_reason == dec.SUPPRESS_SHADOW
        assert row.market_snapshot["window"] == "tail_check"

    async def test_tail_check_missing_quote_trace(self) -> None:
        """尾盘强检遇行情缺失：止损强检跳过并留痕（每日一次，不节流）。"""
        session = _session(scalars_result=[_plan(id=1, stop_loss=Decimal("9.50"))])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(exe, "execute_agent_order", AsyncMock()) as order_mock,
        ):
            counters = await svc.run_tail_check(
                session,
                trade_date=_DATE,
                now=_NOW,
                quotes={},
                recorders={},
            )
        order_mock.assert_not_called()
        assert counters["checked"] == 0
        row = _observations(session)[0]
        assert row.plan_id is None
        assert row.stock_code == "600000"
        assert row.suppression_reason == dec.SUPPRESS_QUOTE_UNAVAILABLE
        assert "止损强检跳过" in row.market_snapshot["l0_detail"]

    async def test_waiting_plan_goes_pending_with_max_wait_days(self) -> None:
        """带 max_wait_days 的计划尾盘未触发 → pending，valid_until 按交易日推进。"""
        plan = _plan(id=2, max_wait_days=3)
        session = _session(scalars_result=[plan])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(
                svc.trade_calendar_service,
                "advance_trading_days",
                AsyncMock(return_value=_DATE + timedelta(days=3)),
            ),
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={}
            )
        assert counters == {
            "expired": 0, "pending": 1, "checked": 0, "triggered": 0, "executed": 0,
            "ex_div_adjusted": 0, "ex_div_ratio_unknown": 0,
        }
        assert plan.status == "pending"
        assert plan.valid_until == _DATE + timedelta(days=3)

    async def test_dead_thesis_plan_expires_not_pending(self) -> None:
        """关联 thesis 已失效的计划尾盘直接 expired（意图消失，不进等待）。"""
        plan = _plan(id=3, thesis_id=7, max_wait_days=1)
        thesis = SimpleNamespace(id=7, status="invalidated", invalidated_reason="跌破关键位")
        session = _session(scalars_result=[plan])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(svc.agent_thesis_service, "theses_by_ids", AsyncMock(return_value={7: thesis})),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={}
            )
        assert counters["expired"] == 1
        assert counters["pending"] == 0
        assert plan.status == "expired"
        assert "thesis#7" in plan.invalid_reason
        assert "跌破关键位" in plan.invalid_reason

    async def test_state_short_circuit_idempotent(self) -> None:
        """二次尾盘跑批已无 active 行：expired 计数归零（状态短路幂等）。"""
        first_set = [_plan(id=1), _plan(id=2)]

        session = MagicMock()
        session.scalars = AsyncMock(side_effect=[first_set, first_set, [], first_set])
        dates_result = MagicMock()
        dates_result.all.return_value = [("short-line", _DATE)]
        session.execute = AsyncMock(return_value=dates_result)
        session.add = MagicMock()
        session.commit = AsyncMock()
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
        ):
            first = await svc.run_tail_check(session, trade_date=_DATE, now=_NOW, quotes={})
            second = await svc.run_tail_check(session, trade_date=_DATE, now=_NOW, quotes={})
        assert first["expired"] == 2
        assert second["expired"] == 0

    async def test_active_tail_stop_sells_holding(self) -> None:
        session = _session(scalars_result=[_plan(id=1, stop_loss=Decimal("9.50"))], rowcount=1)
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("active")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(exe, "_held_volume", AsyncMock(return_value=100)),
            patch.object(exe, "execute_agent_order", AsyncMock(return_value={"cl_ord_id": "CL9"})) as order_mock,
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(9.40)}
            )
        assert counters["executed"] == 1
        kwargs = order_mock.await_args.kwargs
        assert kwargs["side"] == "sell"
        assert kwargs["context"] == "scheduled"
        row = _observations(session)[0]
        assert row.is_shadow is False
        assert row.action == dec.ACTION_EXECUTE

    async def test_price_above_stop_skipped(self) -> None:
        session = _session(scalars_result=[_plan(id=1, stop_loss=Decimal("9.50"))], rowcount=1)
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(10.0)}
            )
        assert counters["checked"] == 1
        assert counters["triggered"] == 0
        assert _observations(session) == []

    async def test_missing_account_skips_holdings_check(self) -> None:
        session = _session(scalars_result=[])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(
                exe.account_service,
                "resolve_agent_account",
                AsyncMock(side_effect=AgentAccountNotDesignatedError("no account")),
            ),
        ):
            counters = await svc.run_tail_check(session, trade_date=_DATE, now=_NOW, quotes={})
        assert counters == {
            "expired": 0, "pending": 0, "checked": 0, "triggered": 0, "executed": 0,
            "ex_div_adjusted": 0, "ex_div_ratio_unknown": 0,
        }

    async def test_adjusted_stop_avoids_false_tail_sell(self) -> None:
        """除权日假止损直卖（不经 L1，最危险）：折算后不触发尾盘强检。"""
        plan = _plan(id=1, stop_loss=Decimal("10.70"), price_basis_date=date(2026, 9, 28))
        session = _session(scalars_result=[plan])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(svc, "adjust_ratio", AsyncMock(return_value=0.959928)),
            patch.object(exe, "execute_agent_order", AsyncMock()) as order_mock,
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(10.68)}
            )
        order_mock.assert_not_called()
        assert counters["ex_div_adjusted"] == 1
        assert counters["checked"] == 1
        assert counters["triggered"] == 0
        assert _observations(session) == []

    async def test_real_break_after_adjust_still_triggers(self) -> None:
        """折算后真实破位仍触发尾盘强检（不漏真止损）。"""
        plan = _plan(id=1, stop_loss=Decimal("10.70"), price_basis_date=date(2026, 9, 28))
        session = _session(scalars_result=[plan])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(svc, "adjust_ratio", AsyncMock(return_value=0.959928)),
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(10.20)}
            )
        assert counters["triggered"] == 1
        row = _observations(session)[0]
        assert row.trigger_reason == dec.REASON_STOP_LOSS
        assert row.market_snapshot["stop_loss"] == pytest.approx(10.70 * 0.959928)
        assert row.market_snapshot["adjust_ratio"] == 0.959928

    async def test_unknown_ratio_suppresses_tail_stop_with_trace(self) -> None:
        """折算系数不可知：止损强检跳过并写抑制观测（宁缺毋假，不静默）。"""
        plan = _plan(id=1, stop_loss=Decimal("10.70"), price_basis_date=date(2026, 9, 28))
        session = _session(scalars_result=[plan])
        with (
            patch.object(svc.agent_registry, "get_intraday_agents", new=AsyncMock(return_value=[_agent("shadow")])),
            patch.object(exe.account_service, "resolve_agent_account", AsyncMock(return_value=SimpleNamespace())),
            patch.object(svc, "adjust_ratio", AsyncMock(return_value=None)),
            patch.object(exe, "execute_agent_order", AsyncMock()) as order_mock,
        ):
            counters = await svc.run_tail_check(
                session, trade_date=_DATE, now=_NOW, quotes={"600000": _quote(9.40)}
            )
        order_mock.assert_not_called()
        assert counters["ex_div_ratio_unknown"] == 1
        assert counters["checked"] == 0
        assert counters["triggered"] == 0
        row = _observations(session)[0]
        assert row.suppression_reason == dec.SUPPRESS_EX_DIV_RATIO_UNKNOWN
        assert row.action == dec.ACTION_SUPPRESS
        assert row.market_snapshot["adjust_ratio"] is None
        assert row.market_snapshot["window"] == "tail_check"


@pytest.mark.unit
class TestPlanStockCodes:
    async def test_dedupes_active_agents_plans(self) -> None:
        session = _session(scalars_result=["600000", "000001", "600000"])
        codes = await svc.plan_stock_codes(session, trade_date=_DATE)
        assert codes == {"600000", "000001"}

    async def test_no_effective_plan_set_returns_empty(self) -> None:
        session = _session(plan_dates=[])
        codes = await svc.plan_stock_codes(session, trade_date=_DATE)
        assert codes == set()
        session.scalars.assert_not_awaited()


@pytest.mark.unit
class TestHeldVolume:
    async def test_matches_counter_symbol_key(self) -> None:
        """柜台持仓行键为掘金 symbol（SZSE.000504），按裸代码匹配命中。"""
        client = SimpleNamespace(
            get_positions=AsyncMock(
                return_value=[
                    {"symbol": "SZSE.301311", "volume": 100},
                    {"symbol": "SZSE.000504", "volume": 100},
                    {"symbol": "SHSE.600815", "volume": 100},
                ]
            )
        )
        with (
            patch("app.services.trading.client.get_client", return_value=client),
            patch.object(exe.account_service, "credentials_for", return_value=object()),
        ):
            assert await exe._held_volume(MagicMock(), "000504") == 100
            assert await exe._held_volume(MagicMock(), "600815") == 100
            assert await exe._held_volume(MagicMock(), "002238") == 0

    async def test_empty_positions_return_zero(self) -> None:
        """柜台空持仓（{} 或 []）返回 0。"""
        client = SimpleNamespace(get_positions=AsyncMock(return_value={}))
        with (
            patch("app.services.trading.client.get_client", return_value=client),
            patch.object(exe.account_service, "credentials_for", return_value=object()),
        ):
            assert await exe._held_volume(MagicMock(), "000504") == 0


@pytest.mark.unit
class TestReconcilePendingOrders:
    async def test_triggers_sync_when_pending(self) -> None:
        """当日有未结 agent 委托 → 触发单账户即时同步回填成交终态。"""
        agent = SimpleNamespace(agent_key="short-line")
        account = SimpleNamespace(id=4)
        session = _session()
        session.scalar = AsyncMock(return_value=1)
        with (
            patch.object(exe, "_account_or_none", AsyncMock(return_value=account)),
            patch(
                "app.services.trading.paper_trade_sync.sync_account_now",
                new_callable=AsyncMock,
            ) as sync_mock,
        ):
            await exe._reconcile_pending_orders(session, agent)
        sync_mock.assert_awaited_once_with(session, account)

    async def test_skips_sync_without_pending_but_backfills(self) -> None:
        """全部委托已终态 → 不触发同步（省锁与柜台往返），但仍回填计划状态。"""
        session = _session()
        session.scalar = AsyncMock(return_value=0)
        with (
            patch.object(exe, "_account_or_none", AsyncMock(return_value=SimpleNamespace(id=4))),
            patch(
                "app.services.trading.paper_trade_sync.sync_account_now",
                new_callable=AsyncMock,
            ) as sync_mock,
        ):
            await exe._reconcile_pending_orders(session, SimpleNamespace(agent_key="short-line"))
        sync_mock.assert_not_awaited()
        # 两条回填 UPDATE：已成/部撤 → executed、已撤/已拒 → failed
        assert session.execute.await_count == 2
        session.commit.assert_awaited_once()

    def _compiled_sqls(self, session: MagicMock) -> list[str]:
        from sqlalchemy.dialects import postgresql

        return [
            str(
                call.args[0].compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
                )
            )
            for call in session.execute.await_args_list
        ]

    async def test_backfill_updates_executed_and_failed_from_order_terminals(
        self,
    ) -> None:
        """回填 SQL：已成/部撤（3/4）→ executed；已撤/已拒（5/8）→ failed。"""
        session = _session()
        session.scalar = AsyncMock(return_value=0)
        with patch.object(
            exe, "_account_or_none", AsyncMock(return_value=SimpleNamespace(id=4))
        ):
            await exe._reconcile_pending_orders(
                session, SimpleNamespace(agent_key="short-line")
            )
        executed_sql, failed_sql = self._compiled_sqls(session)
        for sql in (executed_sql, failed_sql):
            assert "UPDATE agent_trade_plan" in sql
            assert "paper_trade_order" in sql
            assert "'triggered'" in sql
        assert "'executed'" in executed_sql
        assert "(3, 4)" in executed_sql
        assert "'failed'" in failed_sql
        assert "(5, 8)" in failed_sql

    async def test_backfill_no_op_does_not_commit(self) -> None:
        """无 triggered 计划可迁移 → 不空提交。"""
        session = _session(rowcount=0)
        session.scalar = AsyncMock(return_value=0)
        with patch.object(
            exe, "_account_or_none", AsyncMock(return_value=SimpleNamespace(id=4))
        ):
            await exe._reconcile_pending_orders(
                session, SimpleNamespace(agent_key="short-line")
            )
        assert session.execute.await_count == 2
        session.commit.assert_not_awaited()

    async def test_skips_without_account(self) -> None:
        """未绑定账户 → 不查询不触发。"""
        session = _session()
        session.scalar = AsyncMock()
        with (
            patch.object(exe, "_account_or_none", AsyncMock(return_value=None)),
            patch(
                "app.services.trading.paper_trade_sync.sync_account_now",
                new_callable=AsyncMock,
            ) as sync_mock,
        ):
            await exe._reconcile_pending_orders(session, SimpleNamespace(agent_key="short-line"))
        sync_mock.assert_not_awaited()
        session.scalar.assert_not_awaited()

    async def test_sync_error_swallowed(self) -> None:
        """同步异常（含 16:00 批量同步锁冲突）不冒泡，下一拍重试。"""
        from app.core.exceptions import ConflictError

        session = _session()
        session.scalar = AsyncMock(return_value=1)
        with (
            patch.object(exe, "_account_or_none", AsyncMock(return_value=SimpleNamespace(id=4))),
            patch(
                "app.services.trading.paper_trade_sync.sync_account_now",
                new_callable=AsyncMock,
                side_effect=ConflictError("模拟盘同步正在执行，请稍后重试"),
            ),
        ):
            await exe._reconcile_pending_orders(session, SimpleNamespace(agent_key="short-line"))
