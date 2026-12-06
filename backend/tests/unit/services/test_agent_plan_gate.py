"""PlanGate 策略层单测：档位机械推导 + 执法纯函数 + 拒绝回流。"""

from datetime import date
from typing import Any

import pytest

from app.services.trading.agent_plan_gate import (
    MarketPolicySnapshot,
    derive_policy_snapshot,
    gate_plans,
)
from app.services.trading.agent_plan_schemas import (
    AgentDailyPlanContent,
    PlanSelectionItem,
    PlanTradePlanItem,
    RegimeCheckReview,
)


def _plan(**kw: Any) -> PlanTradePlanItem:
    base: dict[str, Any] = {
        "stock_code": "300001",
        "plan_type": "buy",
        "strategy": "s",
        "buy_zone_low": 10.0,
        "buy_zone_high": 10.5,
        "target_price": None,
        "stop_loss": 9.5,
        "position_pct": 10.0,
        "basis": "b",
        "thesis_ref": None,
        "max_wait_days": None,
    }
    base.update(kw)
    return PlanTradePlanItem(**base)


def _content(
    plans: list[PlanTradePlanItem],
    selections: list[PlanSelectionItem] | None = None,
    stand_aside: str | None = None,
) -> AgentDailyPlanContent:
    return AgentDailyPlanContent(
        trade_date="2026-10-15",
        regime_check=RegimeCheckReview(stance="maintain", rationale="r"),
        thesis_reviews=[],
        theses=[],
        selections=selections or [],
        plans=plans,
        stand_aside_reason=stand_aside,
    )


@pytest.mark.unit
class TestDerivePolicySnapshot:
    def test_banned_crash_with_turnover_surge(self) -> None:
        """10-15 实测口径：5108 家下跌 + 环比 15.5% → banned。"""
        snap = derive_policy_snapshot(down_count=5108, volume_ratio=0.99, turnover_change_pct=15.46)
        assert snap.tier == "banned"

    def test_banned_crash_with_volume_ratio(self) -> None:
        snap = derive_policy_snapshot(down_count=5200, volume_ratio=1.2, turnover_change_pct=2.0)
        assert snap.tier == "banned"

    def test_crash_without_amplification_is_not_banned(self) -> None:
        """缩量大跌未杀恐慌盘 → 不进 banned（同抗跌池口径双条件）。"""
        snap = derive_policy_snapshot(down_count=5108, volume_ratio=0.9, turnover_change_pct=-5.0)
        assert snap.tier == "normal"

    def test_crash_with_missing_amplification_fail_closed(self) -> None:
        """大杀日已确认而量能/环比双缺 → fail-closed 取严按 banned。"""
        snap = derive_policy_snapshot(down_count=5108, volume_ratio=None, turnover_change_pct=None)
        assert snap.tier == "banned"

    def test_missing_breadth_not_banned(self) -> None:
        """breadth 无当日行 → 无大杀日信号，不触发 banned。"""
        snap = derive_policy_snapshot(down_count=None, volume_ratio=None, turnover_change_pct=None)
        assert snap.tier == "normal"

    def test_boundary_5000_not_banned(self) -> None:
        snap = derive_policy_snapshot(down_count=5000, volume_ratio=1.5, turnover_change_pct=12.0)
        assert snap.tier == "normal"

    def test_restricted_decline_phase_with_warn(self) -> None:
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=1.0,
            turnover_change_pct=1.0,
            regime_phase="下降趋势",
            daily_stance="warn",
        )
        assert snap.tier == "restricted"

    def test_restricted_ebb_phase_substring_match(self) -> None:
        """phase 是 LLM 自由文本，子串匹配覆盖「情绪退潮期」等表述。"""
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=None,
            turnover_change_pct=None,
            regime_phase="情绪退潮期",
            daily_stance="suggest_transfer",
        )
        assert snap.tier == "restricted"

    def test_decline_phase_with_maintain_is_normal(self) -> None:
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=None,
            turnover_change_pct=None,
            regime_phase="下降趋势",
            daily_stance="maintain",
        )
        assert snap.tier == "normal"

    def test_warn_without_decline_phase_is_normal(self) -> None:
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=None,
            turnover_change_pct=None,
            regime_phase="修复反弹期",
            daily_stance="warn",
        )
        assert snap.tier == "normal"

    def test_banned_beats_restricted(self) -> None:
        snap = derive_policy_snapshot(
            down_count=5108,
            volume_ratio=1.3,
            turnover_change_pct=None,
            regime_phase="退潮期",
            daily_stance="warn",
        )
        assert snap.tier == "banned"

    def test_aggressive_precursor_in_decline_phase(self) -> None:
        """拐点前兆：下降/退潮阶段 + suggest_entry → aggressive（解除 restricted 压制）。"""
        snap = derive_policy_snapshot(
            down_count=1500,
            volume_ratio=0.75,
            turnover_change_pct=-8.0,
            regime_phase="下降通道风险释放期",
            daily_stance="suggest_entry",
        )
        assert snap.tier == "aggressive"
        assert snap.daily_stance == "suggest_entry"

    def test_aggressive_beats_restricted(self) -> None:
        """同阶段下 suggest_entry 优先于 warn/suggest_transfer 的谨慎档。"""
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=None,
            turnover_change_pct=None,
            regime_phase="情绪退潮期",
            daily_stance="suggest_entry",
        )
        assert snap.tier == "aggressive"

    def test_banned_beats_aggressive(self) -> None:
        """放量大杀日压倒一切：前兆信号当日撞上大杀日仍 banned。"""
        snap = derive_policy_snapshot(
            down_count=5108,
            volume_ratio=1.3,
            turnover_change_pct=None,
            regime_phase="退潮期",
            daily_stance="suggest_entry",
        )
        assert snap.tier == "banned"

    def test_precursor_without_decline_phase_is_normal(self) -> None:
        """非下降/退潮阶段的前兆信号不设限——normal 档本就允许正常建仓。"""
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=None,
            turnover_change_pct=None,
            regime_phase="修复反弹期",
            daily_stance="suggest_entry",
        )
        assert snap.tier == "normal"

    def test_decline_phase_without_precursor_stance_not_aggressive(self) -> None:
        snap = derive_policy_snapshot(
            down_count=1000,
            volume_ratio=None,
            turnover_change_pct=None,
            regime_phase="下降趋势",
            daily_stance="maintain",
        )
        assert snap.tier == "normal"


@pytest.mark.unit
class TestGatePlans:
    def test_normal_passthrough(self) -> None:
        content = _content([_plan()])
        snap = MarketPolicySnapshot(tier="normal", reason="r")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.scaled == {}
        assert out.content.plans[0].position_pct == 10.0

    def test_banned_rejects_all_buys_keeps_sells(self) -> None:
        content = _content([_plan(), _plan(stock_code="600001", plan_type="sell")])
        snap = MarketPolicySnapshot(tier="banned", reason="放量大杀日")
        out = gate_plans(content, snap)
        assert out.rejected == {"300001": "放量大杀日，禁新开仓"}
        assert len(out.content.plans) == 1
        assert out.content.plans[0].plan_type == "sell"

    def test_banned_all_rejected_fills_stand_aside(self) -> None:
        """buy 全拒且 selections 为空 → 回填空仓原因（保持 schema 双空不变式）。"""
        content = _content([_plan()])
        snap = MarketPolicySnapshot(tier="banned", reason="放量大杀日")
        out = gate_plans(content, snap)
        assert out.content.plans == []
        assert "PlanGate(banned)" in (out.content.stand_aside_reason or "")

    def test_restricted_scales_position_by_factor(self) -> None:
        content = _content([_plan(position_pct=10.0)])
        snap = MarketPolicySnapshot(tier="restricted", reason="regime=下降趋势")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.scaled == {"300001": 3.0}
        assert out.content.plans[0].position_pct == 3.0

    def test_restricted_rejects_low_confidence_buy(self) -> None:
        content = _content(
            [_plan()],
            selections=[PlanSelectionItem(stock_code="300001", reason="r", confidence=0.55)],
        )
        snap = MarketPolicySnapshot(tier="restricted", reason="regime=退潮")
        out = gate_plans(content, snap)
        assert "300001" in out.rejected
        assert out.content.plans == []

    def test_restricted_keeps_conf_at_threshold(self) -> None:
        content = _content(
            [_plan()],
            selections=[PlanSelectionItem(stock_code="300001", reason="r", confidence=0.6)],
        )
        snap = MarketPolicySnapshot(tier="restricted", reason="regime=退潮")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.content.plans[0].position_pct == 3.0

    def test_restricted_unknown_confidence_scales_only(self) -> None:
        """继承类计划无当日选股置信度 → 仅缩仓不拒单。"""
        content = _content([_plan()])
        snap = MarketPolicySnapshot(tier="restricted", reason="regime=退潮")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.content.plans[0].position_pct == 3.0

    def test_aggressive_caps_position_at_trial_limit(self) -> None:
        """拐点前兆：超 3% 截断至试探上限，不按 0.3 系数缩。"""
        content = _content([_plan(position_pct=5.0)])
        snap = MarketPolicySnapshot(tier="aggressive", reason="拐点前兆")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.scaled == {"300001": 3.0}
        assert out.content.plans[0].position_pct == 3.0

    def test_aggressive_keeps_small_position_untouched(self) -> None:
        content = _content([_plan(position_pct=2.0)])
        snap = MarketPolicySnapshot(tier="aggressive", reason="拐点前兆")
        out = gate_plans(content, snap)
        assert out.scaled == {}
        assert out.content.plans[0].position_pct == 2.0

    def test_aggressive_does_not_reject_low_confidence(self) -> None:
        """解除压制核心：低置信 buy 不拒单（restricted 会拒），仅截断仓位。"""
        content = _content(
            [_plan(position_pct=8.0)],
            selections=[PlanSelectionItem(stock_code="300001", reason="r", confidence=0.4)],
        )
        snap = MarketPolicySnapshot(tier="aggressive", reason="拐点前兆")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.content.plans[0].position_pct == 3.0

    def test_aggressive_keeps_sells_untouched(self) -> None:
        content = _content([_plan(position_pct=10.0), _plan(stock_code="600001", plan_type="sell", position_pct=100.0)])
        snap = MarketPolicySnapshot(tier="aggressive", reason="拐点前兆")
        out = gate_plans(content, snap)
        assert out.rejected == {}
        assert out.scaled == {"300001": 3.0}
        assert out.content.plans[1].position_pct == 100.0


@pytest.mark.unit
class TestEntryPermissionNote:
    """拐点前兆许可注入：suggest_entry + 下降/退潮阶段才给许可段。"""

    def _plan_input(self, phase_label: str, stance: str | None) -> dict[str, Any]:
        regime: dict[str, Any] = {"phase_label": phase_label}
        if stance is not None:
            regime["daily_check"] = {"stance": stance, "rationale": "地量 1.32 万亿缩量止跌"}
        return {"market_regime": regime}

    def test_note_injected_on_precursor_in_decline(self) -> None:
        from app.services.trading.agent_plan_gate import entry_permission_note

        note = entry_permission_note(self._plan_input("下降通道风险释放期", "suggest_entry"))
        assert note is not None
        assert "suggest_entry" in note
        assert "3%" in note
        assert "地量 1.32 万亿" in note

    def test_no_note_on_warn(self) -> None:
        from app.services.trading.agent_plan_gate import entry_permission_note

        assert entry_permission_note(self._plan_input("下降趋势", "warn")) is None

    def test_no_note_on_precursor_outside_decline(self) -> None:
        from app.services.trading.agent_plan_gate import entry_permission_note

        assert entry_permission_note(self._plan_input("修复反弹期", "suggest_entry")) is None

    def test_no_note_on_missing_regime(self) -> None:
        from app.services.trading.agent_plan_gate import entry_permission_note

        assert entry_permission_note({}) is None


@pytest.mark.unit
class TestApplyPlanGateOrchestration:
    """编排入口：仅在发生拒绝/缩仓时才写拒绝沉淀。"""

    async def _run(self, tier: str) -> tuple[dict, Any, Any]:
        from unittest.mock import AsyncMock, patch

        from app.services.trading import agent_plan_gate

        snap = MarketPolicySnapshot(tier=tier, reason="r")  # type: ignore[arg-type]
        content = _content([_plan()])
        session = AsyncMock()
        with (
            patch.object(agent_plan_gate, "collect_policy_snapshot", AsyncMock(return_value=snap)),
            patch.object(agent_plan_gate, "sediment_gate_rejection", AsyncMock()) as mock_sediment,
        ):
            _, summary = await agent_plan_gate.apply_plan_gate(
                session,
                agent_key="short-line",
                trade_date=date(2026, 10, 15),
                content=content,
                plan_input={},
            )
        return summary, session, mock_sediment

    @pytest.mark.asyncio
    async def test_banned_rejects_and_sediments(self) -> None:
        summary, _session, mock_sediment = await self._run("banned")
        assert summary["tier"] == "banned"
        assert summary["rejected"] == {"300001": "r，禁新开仓"}
        mock_sediment.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_normal_skips_sediment(self) -> None:
        summary, _session, mock_sediment = await self._run("normal")
        assert summary["tier"] == "normal"
        assert summary["rejected"] == {}
        mock_sediment.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_restricted_scale_triggers_sediment(self) -> None:
        summary, _session, mock_sediment = await self._run("restricted")
        assert summary["scaled"] == {"300001": 3.0}
        mock_sediment.assert_awaited_once()


class TestCollectPolicySnapshot:
    """采集层：restricted 匹配源必须是 phase_label（中文），phase 英文枚举不参与。"""

    def _market_regime(self, **kw: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "phase": "downtrend_rebound",
            "phase_label": "政策驱动型下降通道反弹期（右侧确认前）",
            "daily_check": {"stance": "warn", "rationale": "缩量反弹"},
        }
        base.update(kw)
        return {"market_regime": base}

    async def _collect(self, plan_input: dict[str, Any]) -> MarketPolicySnapshot:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from app.services.trading import agent_plan_gate

        breadth = SimpleNamespace(down_count=1866)
        amounts = [
            SimpleNamespace(trade_date=date(2026, 12, 3), amount=16306.0),
            SimpleNamespace(trade_date=date(2026, 12, 2), amount=18203.0),
            SimpleNamespace(trade_date=date(2026, 12, 1), amount=18000.0),
            SimpleNamespace(trade_date=date(2026, 11, 30), amount=18000.0),
            SimpleNamespace(trade_date=date(2026, 11, 27), amount=18000.0),
            SimpleNamespace(trade_date=date(2026, 11, 26), amount=18000.0),
        ]
        session = AsyncMock()
        with (
            patch.object(
                agent_plan_gate.market_stats_repository,
                "get_breadth_by_date",
                AsyncMock(return_value=breadth),
            ),
            patch.object(
                agent_plan_gate.market_stats_repository,
                "list_recent_amounts",
                AsyncMock(return_value=amounts),
            ),
        ):
            return await agent_plan_gate.collect_policy_snapshot(
                session, date(2026, 12, 3), plan_input
            )

    @pytest.mark.asyncio
    async def test_phase_label_chinese_hits_restricted(self) -> None:
        # 2026-12-03 生产场景：phase 英文枚举不含中文，phase_label 才是中文表述
        snap = await self._collect(self._market_regime())
        assert snap.tier == "restricted"
        assert snap.regime_phase == "政策驱动型下降通道反弹期（右侧确认前）"
        assert snap.daily_stance == "warn"

    @pytest.mark.asyncio
    async def test_maintain_stance_stays_normal(self) -> None:
        regime = self._market_regime(daily_check={"stance": "maintain", "rationale": "r"})
        snap = await self._collect(regime)
        assert snap.tier == "normal"

    @pytest.mark.asyncio
    async def test_missing_regime_block_stays_normal(self) -> None:
        snap = await self._collect({})
        assert snap.tier == "normal"
