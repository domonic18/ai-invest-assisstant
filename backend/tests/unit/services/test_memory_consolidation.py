"""盘后记忆整理服务测试（sleep-time，方案 #11 §4.3）：归档 / 合并 / 清理 / 链路核对。"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.trading import memory_consolidation
from app.services.trading.memory_consolidation import (
    CANDIDATE_MAX_AGE_DAYS,
    run_consolidation,
)

_ON_DATE = date(2026, 12, 1)

#: 链路核对用的固定检查时刻（UTC）：13:00 = 北京 21:00（已过 19:35 护栏，全项核对）
_NOW_EVENING = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)
#: 北京 19:20 —— 每日计划尚未到点（19:35 护栏前）
_NOW_BEFORE_PLAN = datetime(2026, 12, 1, 11, 20, tzinfo=timezone.utc)
#: 北京 19:35:00 —— 护栏边界（含边界即核对）
_NOW_AT_GUARD = datetime(2026, 12, 1, 11, 35, tzinfo=timezone.utc)


def _session_with_rows(rows) -> AsyncMock:
    session = AsyncMock()
    executed = MagicMock()
    executed.scalars.return_value.all.return_value = rows
    session.execute = AsyncMock(return_value=executed)
    return session


def _candidate(row_id: int, title: str, age_days: int, source: str = "auto"):
    return SimpleNamespace(
        id=row_id,
        title=title,
        source=source,
        status="candidate",
        archived_reason=None,
        updated_at=datetime.now(timezone.utc) - timedelta(days=age_days),
    )


@pytest.mark.unit
class TestExpireStaleCandidates:
    @pytest.mark.asyncio
    async def test_archives_overaged_with_reason(self) -> None:
        # updated_at < cutoff 的过滤由 SQL 完成，mock 会话只会返回命中行
        stale = _candidate(1, "放量反弹次日分化", CANDIDATE_MAX_AGE_DAYS + 1)
        session = _session_with_rows([stale])
        archived = await memory_consolidation.expire_stale_candidates(session)
        assert archived == 1
        assert stale.status == "archived"
        assert f"{CANDIDATE_MAX_AGE_DAYS} 天" in stale.archived_reason
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_rows_no_commit(self) -> None:
        session = _session_with_rows([])
        assert await memory_consolidation.expire_stale_candidates(session) == 0
        session.commit.assert_not_awaited()


@pytest.mark.unit
class TestMergeDuplicateCandidates:
    @pytest.mark.asyncio
    async def test_merges_normalized_same_title(self) -> None:
        latest = _candidate(11, "政策驱动 放量反弹次日分化", 1)
        older = _candidate(12, "政策驱动  放量反弹次日分化 ", 2)
        other = _candidate(13, "缩量回踩 MA30 支撑", 1)
        session = _session_with_rows([latest, older, other])
        archived = await memory_consolidation.merge_duplicate_candidates(session)
        assert archived == 1
        assert latest.status == "candidate"
        assert older.status == "archived"
        assert "#11" in older.archived_reason
        assert other.status == "candidate"
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_manual_source_not_merged(self) -> None:
        manual = _candidate(21, "政策驱动放量反弹次日分化", 2, source="manual")
        session = _session_with_rows([manual])
        assert await memory_consolidation.merge_duplicate_candidates(session) == 0
        assert manual.status == "candidate"
        session.commit.assert_not_awaited()


@pytest.mark.unit
class TestRunConsolidation:
    @pytest.mark.asyncio
    async def test_steps_fail_soft_and_chain_checked(self) -> None:
        with (
            patch.object(
                memory_consolidation,
                "expire_stale_candidates",
                AsyncMock(side_effect=RuntimeError("库断连")),
            ),
            patch.object(
                memory_consolidation,
                "merge_duplicate_candidates",
                AsyncMock(return_value=3),
            ),
            patch.object(
                memory_consolidation, "purge_snapshots", AsyncMock(return_value=10)
            ),
            patch.object(
                memory_consolidation,
                "check_post_close_chain",
                AsyncMock(
                    return_value=[{"item": "大盘复盘", "detail": "无成功产出"}]
                ),
            ),
        ):
            summary = await run_consolidation(AsyncMock(), trade_date=_ON_DATE)
        assert summary["expired"] is None
        assert "RuntimeError: 库断连" in summary["expired_error"]
        assert summary["merged"] == 3
        assert summary["purged"] == 10
        assert summary["chain_missing"] == [
            {"item": "大盘复盘", "detail": "无成功产出"}
        ]


@pytest.mark.unit
class TestCheckPostCloseChain:
    @staticmethod
    def _chain_session(count_value: int) -> AsyncMock:
        session = AsyncMock()
        agents_result = MagicMock()
        agents_result.scalars.return_value.all.return_value = [
            SimpleNamespace(agent_key="alpha"),
            SimpleNamespace(agent_key="beta"),
        ]
        count_result = MagicMock()
        count_result.scalar_one.return_value = count_value
        session.execute = AsyncMock(side_effect=[agents_result, count_result])
        return session

    @staticmethod
    def _chain_patches(*, market_ok: bool, snapshot_ok: bool, plan_ok: bool):
        from app.repositories.review import ai_analysis_repository

        async def _load(session, *, skill_id, trade_date):
            if skill_id == "market-daily-review":
                return object() if market_ok else None
            return object() if plan_ok else None

        return (
            patch.object(ai_analysis_repository, "load_latest_success", _load),
            patch(
                "app.services.trading.agent_llm_snapshot.has_snapshot",
                AsyncMock(return_value=snapshot_ok),
            ),
            patch(
                "app.services.trading.agent_plan_service.plan_skill_id",
                lambda agent_key: f"plan-{agent_key}",
            ),
        )

    @pytest.mark.asyncio
    async def test_all_ready_returns_empty(self) -> None:
        session = self._chain_session(count_value=2)
        repo, snap, plan = self._chain_patches(
            market_ok=True, snapshot_ok=True, plan_ok=True
        )
        with repo, snap, plan:
            missing = await memory_consolidation.check_post_close_chain(
                session, _ON_DATE, now=_NOW_EVENING
            )
        assert missing == []

    @pytest.mark.asyncio
    async def test_all_missing_reported(self) -> None:
        session = self._chain_session(count_value=1)
        repo, snap, plan = self._chain_patches(
            market_ok=False, snapshot_ok=False, plan_ok=False
        )
        with repo, snap, plan:
            missing = await memory_consolidation.check_post_close_chain(
                session, _ON_DATE, now=_NOW_EVENING
            )
        items = {m["item"] for m in missing}
        assert items == {"大盘复盘", "预测登记", "交易复盘", "每日计划"}
        assert any("alpha" in m["detail"] for m in missing)
        assert any("beta" in m["detail"] for m in missing)

    @pytest.mark.asyncio
    async def test_plan_skipped_before_guard(self) -> None:
        """19:35 前每日计划未到点：即使无计划产出也不报缺项（19:15 整理轮场景）。"""
        session = self._chain_session(count_value=2)
        repo, snap, plan = self._chain_patches(
            market_ok=True, snapshot_ok=True, plan_ok=False
        )
        with repo, snap, plan:
            missing = await memory_consolidation.check_post_close_chain(
                session, _ON_DATE, now=_NOW_BEFORE_PLAN
            )
        assert missing == []

    @pytest.mark.asyncio
    async def test_plan_checked_at_guard_boundary(self) -> None:
        """19:35:00 起每日计划纳入核对（20:35 全项轮场景）。"""
        session = self._chain_session(count_value=2)
        repo, snap, plan = self._chain_patches(
            market_ok=True, snapshot_ok=True, plan_ok=False
        )
        with repo, snap, plan:
            missing = await memory_consolidation.check_post_close_chain(
                session, _ON_DATE, now=_NOW_AT_GUARD
            )
        assert {m["item"] for m in missing} == {"每日计划"}
