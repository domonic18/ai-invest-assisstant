"""开盘前计划预检采集器契约测试（交易日门 / SUCCESS 映射 / 异常 FAILED）。"""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from collector.core.base import CollectStatus
from collector.spiders.agent_plan_preopen import AgentPlanPreopenCollector

_TRADE_DATE = date(2026, 12, 3)

_OK_DETAIL = {
    "theses_expired": 1,
    "plans_expired_dead_thesis": 0,
    "plans_expired_overdue": 2,
}


def _collector() -> AgentPlanPreopenCollector:
    return AgentPlanPreopenCollector(
        {"source": "internal", "data_type": "agent-plan-preopen"}
    )


def _patches(preopen: AsyncMock):
    return (
        patch(
            "collector.spiders.agent_plan_preopen.is_trading_day",
            return_value=True,
        ),
        patch(
            "collector.spiders.agent_plan_preopen.latest_trading_day",
            return_value=_TRADE_DATE,
        ),
        patch(
            "collector.spiders.agent_plan_preopen.AsyncSessionLocal",
            MagicMock(return_value=AsyncMock()),
        ),
        patch(
            "collector.spiders.agent_plan_preopen.run_preopen_check",
            preopen,
        ),
    )


@pytest.mark.unit
class TestAgentPlanPreopenCollector:
    @pytest.mark.asyncio
    async def test_skips_non_trading_day(self) -> None:
        with patch(
            "collector.spiders.agent_plan_preopen.is_trading_day",
            return_value=False,
        ):
            result = await _collector().run()
        assert result.status == CollectStatus.SKIPPED
        assert "不是交易日" in (result.message or "")

    @pytest.mark.asyncio
    async def test_success_maps_detail(self) -> None:
        preopen = AsyncMock(return_value=_OK_DETAIL)
        trading_day, latest, db, check = _patches(preopen)
        with trading_day, latest, db, check:
            result = await _collector().run()
        assert result.status == CollectStatus.SUCCESS
        assert result.items_collected == 3
        assert result.metadata["detail"] == _OK_DETAIL
        assert result.metadata["trade_date"] == _TRADE_DATE.isoformat()
        preopen.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_preopen_error_maps_to_failed(self) -> None:
        preopen = AsyncMock(side_effect=RuntimeError("预检库断连"))
        trading_day, latest, db, check = _patches(preopen)
        with trading_day, latest, db, check:
            result = await _collector().run()
        assert result.status == CollectStatus.FAILED
        assert "RuntimeError: 预检库断连" in result.errors[0]
