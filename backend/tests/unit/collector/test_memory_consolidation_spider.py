"""盘后记忆整理采集器契约测试（交易日门 / 链路缺项 FAILED / SUCCESS 映射）。"""

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.trading import memory_consolidation as mc_service
from collector.core.base import CollectStatus
from collector.spiders.memory_consolidation import MemoryConsolidationCollector

_TRADE_DATE = date(2026, 12, 1)


def _collector() -> MemoryConsolidationCollector:
    return MemoryConsolidationCollector(
        {"source": "internal", "data_type": "memory-consolidation"}
    )


def _patches(consolidation: AsyncMock):
    return (
        patch(
            "collector.spiders.memory_consolidation.is_trading_day",
            return_value=True,
        ),
        patch(
            "collector.spiders.memory_consolidation.latest_trading_day",
            return_value=_TRADE_DATE,
        ),
        patch(
            "collector.spiders.memory_consolidation.AsyncSessionLocal",
            MagicMock(return_value=AsyncMock()),
        ),
        patch.object(mc_service, "run_consolidation", consolidation),
    )


_MISSING = [{"item": "大盘复盘", "detail": "当日 market-daily-review 无成功产出（18:35 链路）"}]

_OK_SUMMARY = {
    "trade_date": _TRADE_DATE.isoformat(),
    "expired": 1,
    "merged": 2,
    "purged": 30,
    "chain_missing": [],
}


@pytest.mark.unit
class TestMemoryConsolidationCollector:
    @pytest.mark.asyncio
    async def test_skips_non_trading_day(self) -> None:
        with patch(
            "collector.spiders.memory_consolidation.is_trading_day",
            return_value=False,
        ):
            result = await _collector().run()
        assert result.status == CollectStatus.SKIPPED
        assert "不是交易日" in (result.message or "")

    @pytest.mark.asyncio
    async def test_chain_missing_maps_to_failed(self) -> None:
        consolidation = AsyncMock(return_value=_OK_SUMMARY | {"chain_missing": _MISSING})
        trading_day, latest, db, consolidate = _patches(consolidation)
        with trading_day, latest, db, consolidate:
            result = await _collector().run()
        assert result.status == CollectStatus.FAILED
        assert any("大盘复盘" in err for err in result.errors)
        assert result.metadata["chain_missing"] == _MISSING

    @pytest.mark.asyncio
    async def test_success_maps_summary(self) -> None:
        consolidation = AsyncMock(return_value=_OK_SUMMARY)
        trading_day, latest, db, consolidate = _patches(consolidation)
        with trading_day, latest, db, consolidate:
            result = await _collector().run()
        assert result.status == CollectStatus.SUCCESS
        assert result.items_collected == 1
        assert result.metadata["expired"] == 1
        assert result.metadata["purged"] == 30

    @pytest.mark.asyncio
    async def test_consolidation_error_maps_to_failed(self) -> None:
        consolidation = AsyncMock(side_effect=RuntimeError("整理库断连"))
        trading_day, latest, db, consolidate = _patches(consolidation)
        with trading_day, latest, db, consolidate:
            result = await _collector().run()
        assert result.status == CollectStatus.FAILED
        assert "RuntimeError: 整理库断连" in result.errors[0]
