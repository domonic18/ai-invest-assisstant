"""Thesis 生命周期与计划开盘前预检测试（方案 #11 §6.2，W4）。

覆盖：active_theses / theses_by_ids（空集不触库）/ expire_overdue（超期
SQL 收口）/ invalidate（理由必填）；预检三步收口（主张超期 / 死主张计划 /
超 valid_until 计划）与计数聚合。
"""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.trading import agent_plan_preopen as pre
from app.services.trading import agent_thesis_service as svc

_DATE = date(2026, 12, 3)


def _session() -> MagicMock:
    session = MagicMock()
    session.execute = AsyncMock()
    session.scalars = AsyncMock(return_value=[])
    session.flush = AsyncMock()
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def _exec_result(rowcount: int = 0, rows: list | None = None) -> MagicMock:
    result = MagicMock()
    result.rowcount = rowcount
    result.all.return_value = rows or []
    return result


@pytest.mark.unit
class TestThesisService:
    async def test_active_theses_returns_rows(self) -> None:
        thesis = SimpleNamespace(id=1, status="active")
        session = _session()
        session.scalars = AsyncMock(return_value=[thesis])
        assert await svc.active_theses(session, agent_key="short-line") == [thesis]

    async def test_theses_by_ids_empty_set_skips_db(self) -> None:
        session = _session()
        assert await svc.theses_by_ids(session, set()) == {}
        session.scalars.assert_not_awaited()

    async def test_theses_by_ids_maps_by_id(self) -> None:
        thesis_a = SimpleNamespace(id=3, status="active")
        thesis_b = SimpleNamespace(id=4, status="invalidated")
        session = _session()
        session.scalars = AsyncMock(return_value=[thesis_a, thesis_b])
        assert await svc.theses_by_ids(session, {3, 4}) == {3: thesis_a, 4: thesis_b}

    async def test_expire_overdue_updates_rows(self) -> None:
        session = _session()
        session.execute = AsyncMock(return_value=_exec_result(rowcount=2))
        assert await svc.expire_overdue(session, trade_date=_DATE) == 2
        session.execute.assert_awaited_once()

    async def test_invalidate_requires_reason(self) -> None:
        thesis = SimpleNamespace(id=1, status="active", invalidated_reason=None)
        with pytest.raises(ValueError, match="理由"):
            await svc.invalidate(_session(), thesis, reason="   ")
        assert thesis.status == "active"

    async def test_invalidate_writes_reason_and_status(self) -> None:
        thesis = SimpleNamespace(id=1, status="active", invalidated_reason=None)
        await svc.invalidate(_session(), thesis, reason="  跌破下降通道下沿  ")
        assert thesis.status == "invalidated"
        assert thesis.invalidated_reason == "跌破下降通道下沿"


@pytest.mark.unit
class TestPlanPreopen:
    async def test_dead_thesis_plans_expire_with_thesis_reason(self) -> None:
        plan = SimpleNamespace(
            id=9, status="pending", invalid_reason=None, updated_at=None
        )
        thesis = SimpleNamespace(
            id=7, status="invalidated", invalidated_reason="跌破关键位"
        )
        session = _session()
        # 三次 execute：主张超期 UPDATE（0 行）→ 死主张 select（命中 1 行）→ 超期 UPDATE（0 行）
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(rowcount=0),
                _exec_result(rows=[(plan, thesis)]),
                _exec_result(rowcount=0),
            ]
        )
        detail = await pre.run_preopen_check(session, trade_date=_DATE)
        assert detail == {
            "theses_expired": 0,
            "plans_expired_dead_thesis": 1,
            "plans_expired_overdue": 0,
        }
        assert plan.status == "expired"
        assert "thesis#7" in plan.invalid_reason
        assert "跌破关键位" in plan.invalid_reason

    async def test_overdue_pending_plans_expire(self) -> None:
        session = _session()
        # 三次 execute：主张超期 UPDATE（0 行）→ 死主张 select（空）→ 超期 UPDATE（3 行）
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(rowcount=0),
                _exec_result(rows=[]),
                _exec_result(rowcount=3),
            ]
        )
        detail = await pre.run_preopen_check(session, trade_date=_DATE)
        assert detail["plans_expired_overdue"] == 3
        assert detail["plans_expired_dead_thesis"] == 0

    async def test_overdue_theses_expired_first(self) -> None:
        session = _session()
        # 第 1 次 execute：主张超期 UPDATE；后两次：计划收口
        session.execute = AsyncMock(
            side_effect=[
                _exec_result(rowcount=1),
                _exec_result(rows=[]),
                _exec_result(rowcount=0),
            ]
        )
        detail = await pre.run_preopen_check(session, trade_date=_DATE)
        assert detail["theses_expired"] == 1
        assert session.execute.await_count == 3
