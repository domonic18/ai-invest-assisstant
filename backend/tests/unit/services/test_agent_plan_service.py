"""交易 Agent 每日计划生成服务契约测试（批次 7：缓存/预检/校验/落库）。"""

from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.market.trade_calendar_service import NonTradingDayError
from app.services.review.market_review_service import ReviewInputDataNotReadyError
from app.services.trading import agent_plan_input, agent_plan_service
from app.services.trading.agent_plan_schemas import (
    AgentDailyPlanContent,
    PlanSelectionItem,
    PlanTradePlanItem,
    ThesisDraftItem,
)

_TRADE_DATE = date(2026, 7, 15)  # Wednesday


def _agent() -> SimpleNamespace:
    """注册行替身（generate_daily_plan 消费的字段，含人设两字段）。"""
    return SimpleNamespace(
        agent_key="short-line",
        llm_config_id=None,
        methodology_source_id=None,
        name="短线猎手",
        tagline="趋势短线：顺势而为，快进快出",
        plan_cadence="daily",
    )


def _content_dict() -> dict:
    return {
        "trade_date": _TRADE_DATE.isoformat(),
        "regime_check": {"stance": "maintain", "rationale": "量能维持，阶段仍成立"},
        "thesis_reviews": [],
        "theses": [],
        "selections": [{"stock_code": "600000", "reason": "复盘主线延续", "confidence": 0.8}],
        "plans": [
            {
                "stock_code": "600000",
                "plan_type": "buy",
                "strategy": "回踩买点区间接回",
                "buy_zone_low": 9.9,
                "buy_zone_high": 10.2,
                "target_price": 11.0,
                "stop_loss": 9.5,
                "position_pct": 10,
                "basis": "当日复盘解读 + 涨停归因",
                "thesis_ref": None,
                "max_wait_days": None,
            }
        ],
        "stand_aside_reason": None,
    }


def _content() -> AgentDailyPlanContent:
    return AgentDailyPlanContent.model_validate(_content_dict())


@asynccontextmanager
async def _locked_true(*args, **kwargs):
    """redis_lock 替身：恒获取成功。"""
    yield True


@pytest.mark.unit
class TestSchemaContract:
    def test_content_fields_all_required(self) -> None:
        """LLM 结构化输出契约铁律：字段禁默认值（默认值不进 required）。"""
        required = set(AgentDailyPlanContent.model_json_schema()["required"])
        assert {
            "trade_date",
            "regime_check",
            "thesis_reviews",
            "theses",
            "selections",
            "plans",
            "stand_aside_reason",
        } <= required

    def test_plan_item_fields_all_required(self) -> None:
        required = set(PlanTradePlanItem.model_json_schema()["required"])
        assert {
            "stock_code",
            "plan_type",
            "strategy",
            "buy_zone_low",
            "buy_zone_high",
            "target_price",
            "stop_loss",
            "position_pct",
            "basis",
            "thesis_ref",
            "max_wait_days",
        } <= required

    def test_theses_refs_unique(self) -> None:
        """新建 thesis 草稿 ref 不得重复（plans.thesis_ref 引用唯一性前提）。"""
        drafts = [
            {
                "ref": "new-1",
                "direction": "long",
                "scope": "market",
                "target": None,
                "thesis": "放量突破下降通道",
                "rationale": "量能连续 3 日 1.6 万亿",
                "invalidation_conditions": ["量能回落至 1.2 万亿以下"],
                "valid_until": None,
                "max_wait_days": 5,
            }
        ]
        with pytest.raises(ValueError, match="ref 存在重复"):
            AgentDailyPlanContent.model_validate(
                {
                    **_content_dict(),
                    "theses": drafts + [drafts[0]],
                }
            )

    def test_stand_aside_reason_required_when_both_empty(self) -> None:
        """空仓必答约束：双空且原因空白即违约（ValidationError 触发结构化输出重试）。"""
        base = {
            "trade_date": _TRADE_DATE.isoformat(),
            "regime_check": {"stance": "maintain", "rationale": "复核"},
            "thesis_reviews": [],
            "theses": [],
            "selections": [],
            "plans": [],
        }
        with pytest.raises(ValueError, match="stand_aside_reason"):
            AgentDailyPlanContent.model_validate(base)
        with pytest.raises(ValueError, match="stand_aside_reason"):
            AgentDailyPlanContent.model_validate({**base, "stand_aside_reason": "   "})
        content = AgentDailyPlanContent.model_validate(
            {**base, "stand_aside_reason": "大盘系统性风险，空仓观望"}
        )
        assert content.stand_aside_reason == "大盘系统性风险，空仓观望"

    def test_stand_aside_reason_null_allowed_with_selections(self) -> None:
        """有任一选股/计划时原因为 null 是合法输出（不强校验冗余文本）。"""
        content = AgentDailyPlanContent.model_validate(_content_dict())
        assert content.stand_aside_reason is None

    def test_normalizes_chinese_plan_type(self) -> None:
        item = PlanTradePlanItem(**{**_content_dict()["plans"][0], "plan_type": "买入"})
        assert item.plan_type == "buy"

    def test_rejects_unknown_plan_type(self) -> None:
        with pytest.raises(ValueError):
            PlanTradePlanItem(**{**_content_dict()["plans"][0], "plan_type": "观望"})


@pytest.mark.unit
class TestGenerateDailyPlan:
    @pytest.mark.asyncio
    async def test_requires_paper_trade_configured(self) -> None:
        with patch(
            "app.core.config.get_settings",
            return_value=MagicMock(paper_trade_url=""),
        ):
            from app.services.trading.errors import PaperTradeNotConfiguredError

            with pytest.raises(PaperTradeNotConfiguredError):
                await agent_plan_service.generate_daily_plan(AsyncMock(), _agent())

    @pytest.mark.asyncio
    async def test_rejects_non_trading_day(self) -> None:
        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=False),
            ),
            pytest.raises(NonTradingDayError),
        ):
            await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE
            )

    @pytest.mark.asyncio
    async def test_raises_not_ready_when_review_missing(self) -> None:
        """复盘解读未生成（18:35 前）→ 输入未就绪，交由 Celery 退避重试。"""
        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            pytest.raises(ReviewInputDataNotReadyError, match="尚未生成"),
        ):
            await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE, regenerate=True
            )

    @pytest.mark.asyncio
    async def test_returns_cached_without_llm(self) -> None:
        row = MagicMock()
        row.structured_output = _content_dict()
        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=row),
            ) as load_mock,
        ):
            result = await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE
            )

        assert result.cached is True
        assert result.dropped_codes == []
        assert result.content.selections[0].stock_code == "600000"
        kwargs = load_mock.await_args.kwargs
        assert kwargs["skill_id"] == "trading-short-line"
        assert "input_hash" in kwargs

    @pytest.mark.asyncio
    async def test_generates_validates_and_persists(self) -> None:
        """生成主链路：LLM → 校验剔除 → 缓存行 + 两表 upsert（source_result_id 回填）。"""

        @asynccontextmanager
        async def _locked(*args, **kwargs):
            yield True

        content = _content()
        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_plan_input.collect_plan_input",
                AsyncMock(return_value=({}, [])),
            ),
            patch.object(agent_plan_service, "redis_lock", _locked),
            patch(
                "app.services.trading.agent_plan_service._run_llm",
                AsyncMock(return_value=content),
            ) as llm_mock,
            patch(
                "app.services.trading.agent_plan_service._validate_codes",
                AsyncMock(return_value=(content, ["999999"])),
            ),
            patch(
                "app.services.trading.agent_plan_service._validate_prices",
                return_value=(content, {}),
            ),
            patch(
                "app.services.trading.agent_plan_service.agent_plan_gate.apply_plan_gate",
                AsyncMock(return_value=(content, {})),
            ) as gate_mock,
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                AsyncMock(return_value=42),
            ) as insert_mock,
            patch(
                "app.services.trading.agent_plan_persist.persist_plan",
                AsyncMock(),
            ) as persist_mock,
        ):
            result = await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE, regenerate=True
            )

        assert result.cached is False
        assert result.dropped_codes == ["999999"]
        llm_mock.assert_awaited_once()
        gate_mock.assert_awaited_once()
        insert_mock.assert_awaited_once()
        assert insert_mock.await_args.kwargs["skill_id"] == "trading-short-line"
        persist_mock.assert_awaited_once()
        assert persist_mock.await_args.kwargs["agent_key"] == "short-line"
        assert persist_mock.await_args.kwargs["source_result_id"] == 42
        assert persist_mock.await_args.kwargs["trade_date"] == _TRADE_DATE

    @pytest.mark.asyncio
    async def test_run_llm_loads_agent_skill_prompt(self) -> None:
        """计划 prompt 按 agent_key 装载专属技能包 + 头部注入注册表人设段（D27/D28）。"""

        class _Cfg:
            system_prompt = "你是短线猎手的选股与计划官"

        structured = AsyncMock(return_value=_content())
        with (
            patch(
                "app.services.trading.agent_plan_service.load_skill_prompt",
                return_value=_Cfg(),
            ) as load_mock,
            patch(
                "app.agent.runtime.structured.run_structured", structured
            ) as run_mock,
        ):
            await agent_plan_service._run_llm(
                AsyncMock(), _agent(), _TRADE_DATE, {"trade_date": "2026-07-15"}
            )

        load_mock.assert_called_once_with("trading-short-line")
        user_prompt = run_mock.await_args.kwargs["user_prompt"]
        assert "短线猎手的选股与计划官" in user_prompt
        assert "## 计划人设" in user_prompt
        assert "短线猎手" in user_prompt
        assert run_mock.await_args.kwargs["config_id"] is None

    @pytest.mark.asyncio
    async def test_run_llm_falls_back_to_shared_skill(self) -> None:
        """未建专属技能目录的 agent_key 回退共享 trading-default（D28 扩展性）。"""

        class _Cfg:
            system_prompt = "共享作业程序"

        agent = _agent()
        agent.agent_key = "test-agent"
        assert agent_plan_service.plan_skill_id("test-agent") == "trading-default"
        assert agent_plan_service.plan_skill_id("short-line") == "trading-short-line"

        # 装载路径同样命中 fallback
        with (
            patch(
                "app.services.trading.agent_plan_service.load_skill_prompt",
                return_value=_Cfg(),
            ) as load_mock,
            patch(
                "app.agent.runtime.structured.run_structured",
                AsyncMock(return_value=_content()),
            ),
        ):
            await agent_plan_service._run_llm(
                AsyncMock(), agent, _TRADE_DATE, {"trade_date": "2026-07-15"}
            )
        load_mock.assert_called_once_with("trading-default")

    @pytest.mark.asyncio
    async def test_raises_locked_when_lock_not_acquired(self) -> None:
        @asynccontextmanager
        async def _locked(*args, **kwargs):
            yield False

        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_plan_input.collect_plan_input",
                AsyncMock(return_value=({}, [])),
            ),
            patch.object(agent_plan_service, "redis_lock", _locked),
            pytest.raises(agent_plan_service.PlanGenerationLockedError, match="正在生成"),
        ):
            await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE, regenerate=True
            )


@pytest.mark.unit
class TestRecorderWiring:
    """D35 会话管理：generate_daily_plan 全程经 AgentRunRecorder 落执行轨迹。"""

    def _recorder(self) -> MagicMock:
        rec = MagicMock()
        rec.start = AsyncMock()
        rec.finish = AsyncMock()

        @asynccontextmanager
        async def _step(*args, **kwargs):
            yield

        rec.step = MagicMock(side_effect=_step)
        return rec

    @pytest.mark.asyncio
    async def test_cache_hit_finishes_skipped_without_steps(self) -> None:
        rec = self._recorder()
        row = MagicMock()
        row.structured_output = _content_dict()
        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=row),
            ),
            patch(
                "app.services.trading.agent_plan_service.AgentRunRecorder",
                return_value=rec,
            ),
        ):
            result = await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE
            )

        assert result.cached is True
        rec.start.assert_awaited_once()
        rec.finish.assert_awaited_once_with(
            "skipped", summary={"cache_hit": True, "stage": "pre_lock"}
        )
        rec.step.assert_not_called()

    @pytest.mark.asyncio
    async def test_lock_not_acquired_finishes_failed_then_raises(self) -> None:
        rec = self._recorder()

        @asynccontextmanager
        async def _locked(*args, **kwargs):
            yield False

        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_plan_input.collect_plan_input",
                AsyncMock(return_value=({}, [])),
            ),
            patch.object(agent_plan_service, "redis_lock", _locked),
            patch(
                "app.services.trading.agent_plan_service.AgentRunRecorder",
                return_value=rec,
            ),
            pytest.raises(agent_plan_service.PlanGenerationLockedError),
        ):
            await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE, regenerate=True
            )

        # 锁分支显式收口（友好文案）+ 外层异常兜底再收口（异常文本），均为 failed
        assert rec.finish.await_count == 2
        first_args, first_kwargs = rec.finish.await_args_list[0]
        assert first_args[0] == "failed"
        assert "其他实例正在生成" in first_kwargs["error_msg"]

    @pytest.mark.asyncio
    async def test_success_finishes_with_summary_and_step_sequence(self) -> None:
        rec = self._recorder()
        content = _content()
        collect_mock = AsyncMock(return_value=({}, []))
        with (
            patch(
                "app.core.config.get_settings",
                return_value=MagicMock(paper_trade_url="http://sidecar"),
            ),
            patch(
                "app.services.market.trade_calendar_service.is_trading_day",
                AsyncMock(return_value=True),
            ),
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.trading.agent_plan_input.collect_plan_input",
                collect_mock,
            ),
            patch.object(agent_plan_service, "redis_lock", _locked_true),
            patch(
                "app.services.trading.agent_plan_service._run_llm",
                AsyncMock(return_value=content),
            ),
            patch(
                "app.services.trading.agent_plan_service._validate_codes",
                AsyncMock(return_value=(content, ["999999"])),
            ),
            patch(
                "app.services.trading.agent_plan_service._validate_prices",
                return_value=(content, {}),
            ),
            patch(
                "app.services.trading.agent_plan_service.agent_plan_gate.apply_plan_gate",
                AsyncMock(
                    return_value=(content, {"tier": "normal", "reason": "r", "rejected": {}})
                ),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.insert_result",
                AsyncMock(return_value=42),
            ),
            patch(
                "app.services.trading.agent_plan_persist.persist_plan",
                AsyncMock(),
            ),
            patch(
                "app.services.trading.agent_plan_service.AgentRunRecorder",
                return_value=rec,
            ),
        ):
            result = await agent_plan_service.generate_daily_plan(
                AsyncMock(), _agent(), trade_date=_TRADE_DATE, regenerate=True
            )

        assert result.cached is False
        args, kwargs = rec.finish.await_args
        assert args[0] == "success"
        summary = kwargs["summary"]
        assert summary["cache_hit"] is False
        assert summary["dropped_codes"] == ["999999"]
        assert summary["price_violations"] == {}
        assert summary["selections"] == 1
        assert summary["plans"] == 1
        assert summary["plan_gate_tier"] == "normal"
        # input.* 步骤由 collect_plan_input 记录：recorder 透传
        assert collect_mock.await_args.kwargs["recorder"] is rec
        step_keys = [call.args[0] for call in rec.step.call_args_list]
        assert step_keys == ["precheck", "llm", "validate", "gate", "persist"]


@pytest.mark.unit
class TestActiveMemories:
    @pytest.mark.asyncio
    async def test_missing_table_degrades_to_empty(self) -> None:
        """批次 9 建 agent_memory 前（UndefinedTable → ProgrammingError）降级空集。"""
        from sqlalchemy.exc import ProgrammingError

        nested = MagicMock()
        nested.__aenter__ = AsyncMock(return_value=None)
        nested.__aexit__ = AsyncMock(return_value=None)
        session = MagicMock()
        session.begin_nested = MagicMock(return_value=nested)
        session.execute = AsyncMock(
            side_effect=ProgrammingError(
                "SELECT title, body, mem_type FROM agent_memory",
                {},
                RuntimeError('relation "agent_memory" does not exist'),
            )
        )

        assert await agent_plan_input._active_memories(session, "short-line") == []
        # SAVEPOINT 已退出（回滚），外层事务保持可用
        nested.__aexit__.assert_awaited_once()


@pytest.mark.unit
class TestCollectPlanInput:
    @pytest.mark.asyncio
    async def test_includes_methodology_and_memories(self) -> None:
        """输入组装含方法论基座（方案 A KB 直读）与经验记忆，检索 query 取自盘面输入。"""
        review_row = MagicMock()
        review_row.structured_output = {"sections": {"overall": "主线高位分歧"}}
        with (
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=review_row),
            ),
            patch(
                "app.services.review.limit_up_ai_service.get_cached_attribution",
                AsyncMock(return_value=None),
            ),
            patch.object(
                agent_plan_input, "_stock_anomalies", AsyncMock(return_value=[])
            ),
            patch.object(
                agent_plan_input,
                "_manual_removed_codes",
                AsyncMock(return_value=[]),
            ),
            patch.object(
                agent_plan_input, "_local_positions", AsyncMock(return_value=[])
            ),
            patch.object(
                agent_plan_input,
                "_active_memories",
                AsyncMock(return_value=[{"title": "禁追高"}]),
            ),
            patch(
                "app.services.trading.agent_plan_input.agent_methodology"
                ".build_methodology_input",
                AsyncMock(return_value={"disciplines": [{"id": 2086}]}),
            ) as build_mock,
            patch.object(
                agent_plan_input, "_pending_thesis_rows", AsyncMock(return_value=([], []))
            ),
            patch.object(agent_plan_input, "_regime_block", AsyncMock(return_value=None)),
            patch.object(agent_plan_input, "_auction_recent", AsyncMock(return_value=None)),
        ):
            plan_input, _ = await agent_plan_input.collect_plan_input(
                AsyncMock(), _agent(), 7, _TRADE_DATE
            )

        assert plan_input["methodology"] == {"disciplines": [{"id": 2086}]}
        assert plan_input["memories"] == [{"title": "禁追高"}]
        assert plan_input["pending_theses"] == []
        assert plan_input["market_regime"] is None
        assert "主线高位分歧" in build_mock.await_args.kwargs["query_text"]

    @pytest.mark.asyncio
    async def test_methodology_degrades_to_none(self) -> None:
        """未配置方法论知识源 → methodology 键为 None，其余输入不受影响。"""
        review_row = MagicMock()
        review_row.structured_output = {"sections": {"overall": "缩量整理"}}
        with (
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=review_row),
            ),
            patch(
                "app.services.review.limit_up_ai_service.get_cached_attribution",
                AsyncMock(return_value=None),
            ),
            patch.object(
                agent_plan_input, "_stock_anomalies", AsyncMock(return_value=[])
            ),
            patch.object(
                agent_plan_input,
                "_manual_removed_codes",
                AsyncMock(return_value=[]),
            ),
            patch.object(
                agent_plan_input, "_local_positions", AsyncMock(return_value=[])
            ),
            patch.object(
                agent_plan_input, "_active_memories", AsyncMock(return_value=[])
            ),
            patch(
                "app.services.trading.agent_plan_input.agent_methodology"
                ".build_methodology_input",
                AsyncMock(return_value=None),
            ),
            patch.object(
                agent_plan_input, "_pending_thesis_rows", AsyncMock(return_value=([], []))
            ),
            patch.object(agent_plan_input, "_regime_block", AsyncMock(return_value=None)),
            patch.object(agent_plan_input, "_auction_recent", AsyncMock(return_value=None)),
        ):
            plan_input, _ = await agent_plan_input.collect_plan_input(
                AsyncMock(), _agent(), 7, _TRADE_DATE
            )

        assert plan_input["methodology"] is None


@pytest.mark.unit
class TestValidateCodes:
    @pytest.mark.asyncio
    async def test_drops_hallucinated_and_manual_removed(self) -> None:
        content = _content().model_copy(
            update={
                "selections": _content().selections
                + [
                    PlanSelectionItem(
                        stock_code="999999", reason="幻觉代码", confidence=None
                    )
                ],
            }
        )
        session = AsyncMock()
        executed = MagicMock()
        executed.scalars.return_value.all.return_value = ["600000"]
        session.execute = AsyncMock(return_value=executed)

        validated, dropped = await agent_plan_service._validate_codes(
            session, content, manual_removed=["600519"]
        )
        # 幻觉代码 999999 被剔除（600519 不在清单中，不重复计）
        assert [s.stock_code for s in validated.selections] == ["600000"]
        assert dropped == ["999999"]

    @pytest.mark.asyncio
    async def test_drops_manual_removed_selection(self) -> None:
        """人工移出代码被 LLM 重复选入时兜底剔除（prompt 禁选 + 服务层双保险）。"""
        content = _content().model_copy(
            update={
                "selections": _content().selections
                + [
                    PlanSelectionItem(
                        stock_code="600519", reason="再次候选", confidence=0.7
                    )
                ],
            }
        )
        session = AsyncMock()
        executed = MagicMock()
        executed.scalars.return_value.all.return_value = ["600000", "600519"]
        session.execute = AsyncMock(return_value=executed)

        validated, dropped = await agent_plan_service._validate_codes(
            session, content, manual_removed=["600519"]
        )
        assert [s.stock_code for s in validated.selections] == ["600000"]
        assert dropped == ["600519"]

    @pytest.mark.asyncio
    async def test_backfills_stand_aside_reason_when_all_dropped(self) -> None:
        """剔除后转为双空时回填空仓原因（展示层区分「空仓观望」与「未生成」）。"""
        content = _content().model_copy(
            update={
                "selections": [
                    PlanSelectionItem(stock_code="999999", reason="幻觉代码", confidence=None)
                ],
                "plans": [],
            }
        )
        session = AsyncMock()
        executed = MagicMock()
        executed.scalars.return_value.all.return_value = []
        session.execute = AsyncMock(return_value=executed)

        validated, dropped = await agent_plan_service._validate_codes(
            session, content, manual_removed=[]
        )
        assert validated.selections == []
        assert validated.plans == []
        assert validated.stand_aside_reason is not None
        assert "999999" in validated.stand_aside_reason
        assert dropped == ["999999"]


@pytest.mark.unit
class TestValidatePrices:
    """价格体检（治幻觉价格兜底）：锚点脱锚剔除 + sell 轻校验。"""

    def _anchors(self, prev_close: float = 10.0) -> dict:
        return {
            "600000": {
                "close": prev_close,
                "prev_close": prev_close,
                "ma5": prev_close,
                "last_bar_date": _TRADE_DATE.isoformat(),
            }
        }

    def test_passes_grounded_buy_plan(self) -> None:
        validated, violations = agent_plan_service._validate_prices(
            _content(), self._anchors(prev_close=10.0)
        )
        assert violations == {}
        assert [p.stock_code for p in validated.plans] == ["600000"]
        assert [s.stock_code for s in validated.selections] == ["600000"]

    @pytest.mark.parametrize(
        ("update", "fragment"),
        [
            ({"stop_loss": 10.5}, "不低于昨收"),
            ({"buy_zone_low": 11.0, "buy_zone_high": 10.5}, "倒挂"),
            ({"buy_zone_low": 5.0, "buy_zone_high": 6.0}, "无交集"),
            ({"buy_zone_low": 11.2, "buy_zone_high": 11.5}, "无交集"),
            ({"stop_loss": 8.0, "buy_zone_low": 9.9}, "深于区间下沿"),
        ],
    )
    def test_buy_plan_violations(self, update: dict, fragment: str) -> None:
        plans = [
            item.model_copy(update=update)
            for item in _content().plans
        ]
        content = _content().model_copy(update={"plans": plans})
        validated, violations = agent_plan_service._validate_prices(
            content, self._anchors()
        )
        assert "600000" in violations
        assert fragment in violations["600000"]
        assert validated.plans == []
        assert validated.selections == []

    def test_missing_anchor_drops_buy_plan(self) -> None:
        validated, violations = agent_plan_service._validate_prices(
            _content(), {}
        )
        assert "缺价格锚点" in violations["600000"]
        assert validated.plans == []

    def test_sell_plan_without_anchor_passes(self) -> None:
        """sell 是防御动作：无锚点放行，不因数据缺口废掉保护性离场。"""
        plans = [
            _content().plans[0].model_copy(
                update={
                    "plan_type": "sell",
                    "buy_zone_low": None,
                    "buy_zone_high": None,
                    "target_price": 12.0,
                    "stop_loss": 9.0,
                }
            )
        ]
        content = _content().model_copy(update={"plans": plans})
        validated, violations = agent_plan_service._validate_prices(content, {})
        assert violations == {}
        assert [p.stock_code for p in validated.plans] == ["600000"]

    def test_sell_plan_inverted_target_dropped(self) -> None:
        plans = [
            _content().plans[0].model_copy(
                update={
                    "plan_type": "sell",
                    "buy_zone_low": None,
                    "buy_zone_high": None,
                    "target_price": 8.0,
                    "stop_loss": 9.0,
                }
            )
        ]
        content = _content().model_copy(update={"plans": plans})
        _, violations = agent_plan_service._validate_prices(content, self._anchors())
        assert "600000" in violations

    def test_backfills_stand_aside_when_all_dropped(self) -> None:
        validated, violations = agent_plan_service._validate_prices(
            _content(), {}
        )
        assert validated.stand_aside_reason is not None
        assert "600000" in validated.stand_aside_reason
        assert "价格体检" in validated.stand_aside_reason


@pytest.mark.unit
class TestPriceAnchors:
    """锚点供数：库内优先、缺失现拉 upsert、兜底失败按缺失。"""

    @pytest.mark.asyncio
    async def test_reads_db_bars_first(self) -> None:
        bars = [
            SimpleNamespace(close=10.0 + i, high=10.0 + i, low=9.5 + i, trade_date=_TRADE_DATE)
            for i in range(5)
        ]
        session = AsyncMock()
        with patch(
            "app.services.trading.agent_plan_input.fetch_daily_bars_multi",
            AsyncMock(return_value={"600000": bars}),
        ):
            anchors, missing = await agent_plan_input._price_anchors(
                session, ["600000"], _TRADE_DATE
            )
        assert missing == []
        assert anchors["600000"]["close"] == 14.0
        assert anchors["600000"]["prev_close"] == 13.0
        assert anchors["600000"]["ma5"] == 12.0
        assert anchors["600000"]["high_20"] == 14.0
        assert anchors["600000"]["low_20"] == 9.5

    @pytest.mark.asyncio
    async def test_missing_code_fetched_and_upserted(self) -> None:
        rows = [
            {"close": 10.0 + i, "trade_date": _TRADE_DATE, "volume": None}
            for i in range(5)
        ]
        session = AsyncMock()
        with (
            patch(
                "app.services.trading.agent_plan_input.fetch_daily_bars_multi",
                AsyncMock(return_value={}),
            ),
            patch(
                "app.services.trading.agent_plan_input._fetch_and_store_sina_daily",
                AsyncMock(return_value=rows),
            ) as fetch_mock,
        ):
            anchors, missing = await agent_plan_input._price_anchors(
                session, ["002913"], _TRADE_DATE
            )
        fetch_mock.assert_awaited_once()
        assert missing == []
        assert anchors["002913"]["close"] == 14.0
        assert anchors["002913"]["ma5"] == 12.0

    @pytest.mark.asyncio
    async def test_sina_fallback_stores_full_window_but_returns_anchor_rows(self) -> None:
        """锚点兜底现拉落库整段历史（个股页可读），返回值只给锚点所需末几根。"""
        import pandas as pd

        base = date(2025, 1, 1)
        rows = [
            {
                "date": date.fromordinal(base.toordinal() + i),
                "open": 10.0 + i,
                "high": 11.0 + i,
                "low": 9.0 + i,
                "close": 10.0 + i,
                "volume": 1000,
                "amount": 10000.0,
                "turnover": 0.01,
            }
            for i in range(300)
        ]
        session = AsyncMock()
        with (
            patch("akshare.stock_zh_a_daily", return_value=pd.DataFrame(rows)),
            patch(
                "app.services.trading.agent_plan_input.upsert_daily_bars",
                AsyncMock(),
            ) as upsert_mock,
        ):
            anchor_rows = await agent_plan_input._fetch_and_store_sina_daily(
                session, "002837"
            )

        stored = upsert_mock.await_args.args[1]
        assert len(stored) == 250
        assert stored[-1]["trade_date"] == date.fromordinal(base.toordinal() + 299)
        assert len(anchor_rows) == 20
        assert anchor_rows[-1]["close"] == 10.0 + 299

    @pytest.mark.asyncio
    async def test_fetch_failure_reports_missing(self) -> None:
        session = AsyncMock()
        with (
            patch(
                "app.services.trading.agent_plan_input.fetch_daily_bars_multi",
                AsyncMock(return_value={}),
            ),
            patch(
                "app.services.trading.agent_plan_input._fetch_and_store_sina_daily",
                AsyncMock(side_effect=RuntimeError("sina down")),
            ),
        ):
            anchors, missing = await agent_plan_input._price_anchors(
                session, ["002913"], _TRADE_DATE
            )
        assert anchors == {}
        assert missing == ["002913"]

    @pytest.mark.asyncio
    async def test_unanchored_anomalies_removed_from_input(self) -> None:
        """无锚点标的从异动清单剔除（无锚点禁止出计划的输入侧执行）。"""
        review_row = MagicMock()
        review_row.structured_output = {"sections": {"overall": "主线分歧"}}
        anomaly = {
            "stock_code": "002913",
            "stock_name": "ASR",
            "change_pct": 5.0,
            "anomaly_types": [],
            "attribution_category": None,
            "attribution_summary": None,
        }
        with (
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=review_row),
            ),
            patch(
                "app.services.review.limit_up_ai_service.get_cached_attribution",
                AsyncMock(return_value=None),
            ),
            patch.object(
                agent_plan_input,
                "_stock_anomalies",
                AsyncMock(return_value=[anomaly]),
            ),
            patch.object(
                agent_plan_input,
                "_manual_removed_codes",
                AsyncMock(return_value=[]),
            ),
            patch.object(
                agent_plan_input, "_local_positions", AsyncMock(return_value=[])
            ),
            patch.object(
                agent_plan_input, "_active_memories", AsyncMock(return_value=[])
            ),
            patch(
                "app.services.trading.agent_plan_input.agent_methodology"
                ".build_methodology_input",
                AsyncMock(return_value=None),
            ),
            patch.object(
                agent_plan_input,
                "_price_anchors",
                AsyncMock(return_value=({}, ["002913"])),
            ),
            patch.object(
                agent_plan_input, "_pending_thesis_rows", AsyncMock(return_value=([], []))
            ),
            patch.object(agent_plan_input, "_regime_block", AsyncMock(return_value=None)),
            patch.object(agent_plan_input, "_auction_recent", AsyncMock(return_value=None)),
        ):
            plan_input, _ = await agent_plan_input.collect_plan_input(
                AsyncMock(), _agent(), 7, _TRADE_DATE
            )
        assert plan_input["stock_anomalies"] == []
        assert plan_input["unanchored_codes"] == ["002913"]
        assert plan_input["price_anchors"] == {}


@pytest.mark.unit
class TestValidateThesisRefs:
    """thesis_ref 归一校验（fail-soft）：幻觉引用降级纯日内，不阻塞计划。"""

    def _pending(self) -> list[dict]:
        return [{"thesis_id": 12}, {"thesis_id": 13}]

    def _draft(self) -> ThesisDraftItem:
        return ThesisDraftItem(
            ref="new-1",
            direction="long",
            scope="stock",
            target="600000",
            thesis="缩量回踩后放量修复",
            rationale="主线板块资金净流入",
            invalidation_conditions=["跌破止损位"],
            valid_until=None,
            max_wait_days=3,
        )

    def test_existing_and_draft_refs_kept(self) -> None:
        content = _content().model_copy(
            update={
                "theses": [self._draft()],
                "plans": [
                    _content().plans[0].model_copy(update={"thesis_ref": "12"}),
                    _content().plans[0].model_copy(update={"thesis_ref": "new-1"}),
                ],
            }
        )
        validated, unmatched = agent_plan_service._validate_thesis_refs(
            content, self._pending()
        )
        assert [p.thesis_ref for p in validated.plans] == ["12", "new-1"]
        assert unmatched == []

    def test_unmatched_ref_degrades_to_intraday(self) -> None:
        content = _content().model_copy(
            update={"plans": [_content().plans[0].model_copy(update={"thesis_ref": "99"})]}
        )
        validated, unmatched = agent_plan_service._validate_thesis_refs(
            content, self._pending()
        )
        assert validated.plans[0].thesis_ref is None
        assert unmatched == ["99"]


@pytest.mark.unit
class TestPlanReadPaths:
    """计划缓存读路径：旧快照补键兼容 + 空仓日回查（展示层三态区分）。"""

    @pytest.mark.asyncio
    async def test_load_cached_backfills_legacy_key(self) -> None:
        """新增字段前的旧缓存快照（缺 stand_aside_reason 键）补 None 兼容加载。"""
        legacy = _content_dict()
        legacy.pop("stand_aside_reason")
        row = MagicMock()
        row.structured_output = legacy
        with patch(
            "app.repositories.review.ai_analysis_repository.load_latest_success",
            AsyncMock(return_value=row),
        ):
            content = await agent_plan_service._load_cached(
                AsyncMock(), "trading-short-line", "hash"
            )

        assert content is not None
        assert content.stand_aside_reason is None
        assert content.selections[0].stock_code == "600000"

    @pytest.mark.asyncio
    async def test_load_cached_backfills_evolution_keys(self) -> None:
        """三步契约上线前的旧快照（缺 regime_check/thesis_reviews/theses 与计划
        thesis_ref 键）补哨兵/空值兼容加载，计划按纯日内解读（兼容红线）。"""
        legacy = _content_dict()
        for key in ("regime_check", "thesis_reviews", "theses"):
            legacy.pop(key)
        legacy["plans"] = [
            {k: v for k, v in legacy["plans"][0].items() if k not in ("thesis_ref", "max_wait_days")}
        ]
        row = MagicMock()
        row.structured_output = legacy
        with patch(
            "app.repositories.review.ai_analysis_repository.load_latest_success",
            AsyncMock(return_value=row),
        ):
            content = await agent_plan_service._load_cached(
                AsyncMock(), "trading-short-line", "hash"
            )

        assert content is not None
        assert content.regime_check.stance == "maintain"
        assert content.thesis_reviews == []
        assert content.theses == []
        assert all(p.thesis_ref is None and p.max_wait_days is None for p in content.plans)

    @pytest.mark.asyncio
    async def test_load_plan_content_for_date_unbound_account_returns_none(self) -> None:
        from app.services.trading.errors import AgentAccountNotDesignatedError

        with patch(
            "app.services.trading.account_service.resolve_agent_account",
            AsyncMock(side_effect=AgentAccountNotDesignatedError("short-line")),
        ):
            content = await agent_plan_service.load_plan_content_for_date(
                AsyncMock(), "short-line", _TRADE_DATE
            )

        assert content is None

    @pytest.mark.asyncio
    async def test_load_plan_content_for_date_reads_cache(self) -> None:
        row = MagicMock()
        row.structured_output = _content_dict()
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch(
                "app.repositories.review.ai_analysis_repository.load_latest_success",
                AsyncMock(return_value=row),
            ) as load_mock,
        ):
            content = await agent_plan_service.load_plan_content_for_date(
                AsyncMock(), "short-line", _TRADE_DATE
            )

        assert content is not None
        assert content.selections[0].stock_code == "600000"
        assert load_mock.await_args.kwargs["skill_id"] == "trading-short-line"

    @pytest.mark.asyncio
    async def test_list_stand_aside_dates_shared_skill_returns_empty(self) -> None:
        """共享 trading-default 技能多 Agent 无法从哈希反解账户维度，直接返回空。"""
        assert await agent_plan_service.list_stand_aside_dates(AsyncMock(), "new-agent") == []

    @pytest.mark.asyncio
    async def test_list_stand_aside_dates_filters_empty_outputs(self) -> None:
        """按哈希回查缓存行，仅双空输出计入空仓日；绑定账户缺失行（哈希不符）排除。"""
        from app.repositories.review import ai_analysis_repository

        d_stand_aside = date(2026, 7, 14)
        d_with_plans = _TRADE_DATE
        d_rebound = date(2026, 7, 16)  # 账户重绑前的旧行，哈希不符应排除

        def _hash_for(agent_key: str, account_id: int, d: date) -> str:
            return agent_plan_service._input_hash(agent_key, account_id, d)

        rows = [
            MagicMock(
                input_hash=_hash_for("short-line", 7, d_stand_aside),
                structured_output={
                    "trade_date": d_stand_aside.isoformat(),
                    "selections": [],
                    "plans": [],
                    "stand_aside_reason": "空仓",
                },
            ),
            MagicMock(
                input_hash=_hash_for("short-line", 7, d_with_plans),
                structured_output=_content_dict(),
            ),
            MagicMock(
                input_hash=_hash_for("short-line", 8, d_rebound),
                structured_output={"trade_date": d_rebound.isoformat(), "selections": [], "plans": []},
            ),
        ]
        with (
            patch(
                "app.services.trading.account_service.resolve_agent_account",
                AsyncMock(return_value=MagicMock(id=7)),
            ),
            patch.object(
                ai_analysis_repository,
                "list_success_trade_dates",
                AsyncMock(return_value=[d_stand_aside, d_with_plans, d_rebound]),
            ),
            patch.object(
                ai_analysis_repository,
                "load_success_by_hashes",
                AsyncMock(return_value=rows),
            ) as load_mock,
        ):
            dates = await agent_plan_service.list_stand_aside_dates(
                AsyncMock(), "short-line"
            )

        assert dates == [d_stand_aside]
        assert load_mock.await_args.kwargs["skill_id"] == "trading-short-line"
        assert len(load_mock.await_args.kwargs["input_hashes"]) == 3
