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
                "promote_evidenced_candidates",
                AsyncMock(return_value=0),
            ),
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


def _evidenced_candidate(row_id: int, evidence_ref) -> SimpleNamespace:
    return SimpleNamespace(
        id=row_id,
        title=f"候选 {row_id}",
        source="auto",
        status="candidate",
        archived_reason=None,
        updated_at=datetime.now(timezone.utc),
        evidence_ref=evidence_ref,
    )


def _promotion_session(candidates, ledger_rows) -> AsyncMock:
    """转正链路会话替身：第 1 次 execute = 候选，第 2 次 = 台账行。"""
    session = AsyncMock()
    first = MagicMock()
    first.scalars.return_value.all.return_value = candidates
    second = MagicMock()
    second.all.return_value = ledger_rows
    session.execute = AsyncMock(side_effect=[first, second])
    return session


@pytest.mark.unit
class TestPromoteEvidencedCandidates:
    @pytest.mark.asyncio
    async def test_all_hit_promotes_with_marker(self) -> None:
        original = {"review_ref": 7, "prediction_ids": [5, 6]}
        row = _evidenced_candidate(1, original)
        session = _promotion_session(
            [row], [(5, "settled", "hit"), (6, "settled", "hit")]
        )

        promoted = await memory_consolidation.promote_evidenced_candidates(session)

        assert promoted == 1
        assert row.status == "active"
        assert row.evidence_ref["promoted_by"] == "prediction_evidence"
        assert row.evidence_ref["promoted_at"]
        assert row.evidence_ref["prediction_ids"] == [5, 6]
        assert original == {"review_ref": 7, "prediction_ids": [5, 6]}  # 未原地 mutate
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad",
        [
            ("settled", "miss"),
            ("settled", "partial"),
            ("open", None),
            ("unverifiable", None),
        ],
    )
    async def test_non_hit_blocks_promotion(self, bad) -> None:
        row = _evidenced_candidate(1, {"review_ref": 7, "prediction_ids": [5, 6]})
        session = _promotion_session([row], [(5, "settled", "hit"), (6, *bad)])

        assert await memory_consolidation.promote_evidenced_candidates(session) == 0
        assert row.status == "candidate"
        session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dangling_id_blocks_promotion(self) -> None:
        row = _evidenced_candidate(1, {"review_ref": 7, "prediction_ids": [5, 99]})
        session = _promotion_session([row], [(5, "settled", "hit")])

        assert await memory_consolidation.promote_evidenced_candidates(session) == 0
        assert row.status == "candidate"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "evidence",
        [
            None,
            {},
            {"review_ref": 7},
            {"prediction_ids": []},
            {"prediction_ids": "5"},
            {"prediction_ids": [None, "x"]},
        ],
    )
    async def test_no_valid_citation_skips_ledger_lookup(self, evidence) -> None:
        row = _evidenced_candidate(1, evidence)
        session = _promotion_session([row], [])

        assert await memory_consolidation.promote_evidenced_candidates(session) == 0
        assert row.status == "candidate"
        assert session.execute.await_count == 1
        session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_candidates_returns_zero(self) -> None:
        session = _promotion_session([], [])
        assert await memory_consolidation.promote_evidenced_candidates(session) == 0
        assert session.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_only_eligible_candidate_promoted(self) -> None:
        good = _evidenced_candidate(1, {"prediction_ids": [5]})
        bad = _evidenced_candidate(2, {"prediction_ids": [6]})
        plain = _evidenced_candidate(3, {"review_ref": 7})
        session = _promotion_session(
            [good, bad, plain], [(5, "settled", "hit"), (6, "settled", "miss")]
        )

        assert await memory_consolidation.promote_evidenced_candidates(session) == 1
        assert good.status == "active"
        assert bad.status == "candidate"
        assert plain.status == "candidate"


@pytest.mark.unit
class TestRunConsolidationPromotion:
    @staticmethod
    def _step(name: str, value: int, order: list[str]):
        async def _run(session):
            order.append(name)
            return value

        return _run

    @pytest.mark.asyncio
    async def test_promotion_precedes_expiry(self) -> None:
        order: list[str] = []
        with (
            patch.object(
                memory_consolidation,
                "promote_evidenced_candidates",
                self._step("promoted", 2, order),
            ),
            patch.object(
                memory_consolidation,
                "expire_stale_candidates",
                self._step("expired", 1, order),
            ),
            patch.object(
                memory_consolidation,
                "merge_duplicate_candidates",
                self._step("merged", 0, order),
            ),
            patch.object(
                memory_consolidation, "purge_snapshots", self._step("purged", 5, order)
            ),
            patch.object(
                memory_consolidation,
                "check_post_close_chain",
                AsyncMock(return_value=[]),
            ),
        ):
            summary = await run_consolidation(AsyncMock(), trade_date=_ON_DATE)

        assert order == ["promoted", "expired", "merged", "purged"]
        assert summary["promoted"] == 2
        assert summary["chain_missing"] == []

    @pytest.mark.asyncio
    async def test_promotion_failure_does_not_block_other_steps(self) -> None:
        with (
            patch.object(
                memory_consolidation,
                "promote_evidenced_candidates",
                AsyncMock(side_effect=RuntimeError("台账表缺失")),
            ),
            patch.object(
                memory_consolidation,
                "expire_stale_candidates",
                AsyncMock(return_value=1),
            ),
            patch.object(
                memory_consolidation,
                "merge_duplicate_candidates",
                AsyncMock(return_value=0),
            ),
            patch.object(
                memory_consolidation, "purge_snapshots", AsyncMock(return_value=0)
            ),
            patch.object(
                memory_consolidation,
                "check_post_close_chain",
                AsyncMock(return_value=[]),
            ),
        ):
            summary = await run_consolidation(AsyncMock(), trade_date=_ON_DATE)

        assert summary["promoted"] is None
        assert "RuntimeError: 台账表缺失" in summary["promoted_error"]
        assert summary["expired"] == 1
