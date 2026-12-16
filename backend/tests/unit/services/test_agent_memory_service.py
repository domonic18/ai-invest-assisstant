"""agent_memory_service 单元测试：手动沉淀 + 复盘经验自动沉淀（批次 9）。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects.postgresql import insert as real_pg_insert

from app.core.exceptions import NotFoundError
from app.services.trading import agent_memory_service
from app.services.trading.agent_review_content import ReviewExperience

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_create_memory_builds_manual_active_row() -> None:
    session = AsyncMock()
    with patch(
        "app.services.trading.agent_registry.get_agent",
        AsyncMock(return_value=MagicMock()),
    ):
        row = await agent_memory_service.create_memory(
            session, "short-line", title="不追高", body="偏离买点不追", mem_type="lesson"
        )

    assert row.agent_key == "short-line"
    assert row.source == "manual"
    assert row.status == "active"
    assert row.source_result_id is None
    session.add.assert_called_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_memory_unknown_agent_raises() -> None:
    session = AsyncMock()
    with patch(
        "app.services.trading.agent_registry.get_agent",
        AsyncMock(side_effect=NotFoundError("交易 Agent nope 不存在")),
    ):
        with pytest.raises(NotFoundError):
            await agent_memory_service.create_memory(
                session, "nope", title="t", body="b", mem_type="method"
            )
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_delete_memory_removes_row() -> None:
    session = AsyncMock()
    session.get = AsyncMock(return_value=MagicMock(agent_key="short-line"))

    await agent_memory_service.delete_memory(session, "short-line", memory_id=3)

    session.delete.assert_awaited_once()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_memory_missing_or_wrong_agent_raises() -> None:
    session = AsyncMock()
    session.get = AsyncMock(return_value=None)
    with pytest.raises(NotFoundError):
        await agent_memory_service.delete_memory(session, "short-line", memory_id=99)
    session.delete.assert_not_awaited()

    session.get = AsyncMock(return_value=MagicMock(agent_key="other"))
    with pytest.raises(NotFoundError):
        await agent_memory_service.delete_memory(session, "short-line", memory_id=3)
    session.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_sediment_empty_returns_zero() -> None:
    session = AsyncMock()
    assert (
        await agent_memory_service.sediment_experiences(
            session, "short-line", experiences=[], source_result_id=42
        )
        == 0
    )
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_sediment_filters_blank_and_returns_rowcount() -> None:
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.rowcount = 1
    session.execute = AsyncMock(return_value=execute_result)
    experiences = [
        ReviewExperience(title="禁止追高", body="偏离买点不追", mem_type="lesson"),
        ReviewExperience(title="", body="无标题", mem_type="method"),
        ReviewExperience(title="空正文", body="   ", mem_type="method"),
    ]

    count = await agent_memory_service.sediment_experiences(
        session, "short-line", experiences=experiences, source_result_id=42
    )

    assert count == 1
    session.execute.assert_awaited_once()
    stmt = session.execute.await_args.args[0]
    assert "on conflict" in str(stmt).lower()


class _SpyInsert:
    """捕获待插入行与冲突分支参数，便于断言 evidence_ref 形状。"""

    def __init__(self, table) -> None:
        self._stmt = real_pg_insert(table)
        self._valued = None
        self.rows: list[dict] = []
        self.conflict_kwargs: dict = {}

    def values(self, rows):
        self.rows = rows
        self._valued = self._stmt.values(rows)
        return self  # 链式调用留在替身上，on_conflict_do_update 的参数才捕获得到

    def __getattr__(self, name):
        # excluded 等语句属性透传给真实 Insert（仅在 values 之后被访问）
        return getattr(self._valued, name)

    def on_conflict_do_update(self, **kwargs):
        self.conflict_kwargs = kwargs
        return self._valued.on_conflict_do_update(**kwargs)


async def _sediment_insights(session, insights, source_result_id: int = 42):
    spy = _SpyInsert(agent_memory_service.AgentMemory)
    with patch.object(agent_memory_service, "pg_insert", lambda table: spy):
        count = await agent_memory_service.sediment_market_insights(
            session, insights=insights, source_result_id=source_result_id
        )
    return count, spy


@pytest.mark.asyncio
async def test_sediment_insights_writes_prediction_ids() -> None:
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.rowcount = 1
    session.execute = AsyncMock(return_value=execute_result)

    count, spy = await _sediment_insights(
        session,
        [{"title": "t", "body": "b", "prediction_ids": [7, "x", True, 9]}],
    )

    assert count == 1
    row = spy.rows[0]
    assert row["evidence_ref"] == {"review_ref": 42, "prediction_ids": [7, 9]}
    assert row["source_result_id"] == 42
    assert row["status"] == "candidate"
    assert row["domain"] == "market_insight"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "insight",
    [
        {"title": "t", "body": "b"},
        {"title": "t", "body": "b", "prediction_ids": []},
        {"title": "t", "body": "b", "prediction_ids": "7"},
        {"title": "t", "body": "b", "prediction_ids": [None, "x"]},
    ],
)
async def test_sediment_insights_omits_empty_prediction_ids(insight) -> None:
    """不写空数组：冲突更新走浅合并，空数组会抹掉此前的证据。"""
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.rowcount = 1
    session.execute = AsyncMock(return_value=execute_result)

    _, spy = await _sediment_insights(session, [insight])

    assert spy.rows[0]["evidence_ref"] == {"review_ref": 42}


@pytest.mark.asyncio
async def test_sediment_insights_merges_evidence_and_freezes_active() -> None:
    session = AsyncMock()
    execute_result = MagicMock()
    execute_result.rowcount = 1
    session.execute = AsyncMock(return_value=execute_result)

    _, spy = await _sediment_insights(session, [{"title": "t", "body": "b"}])

    # 已转正（active）的行不再被后续同标题沉淀覆盖
    assert spy.conflict_kwargs["where"] is not None
    sql = str(session.execute.await_args.args[0]).lower()
    assert "do update" in sql
    assert "coalesce" in sql  # evidence_ref 浅合并而非整体覆盖


@pytest.mark.asyncio
async def test_sediment_insights_blank_returns_zero() -> None:
    session = AsyncMock()
    count, _ = await _sediment_insights(session, [{"title": "  ", "body": "b"}])
    assert count == 0
    session.execute.assert_not_awaited()
