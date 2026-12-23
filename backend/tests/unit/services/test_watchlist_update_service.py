"""WatchlistService.update_item_note / update_item_tags 与标签归一化契约测试（#225）。"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.exceptions import NotFoundError
from app.schemas.user import (
    MAX_WATCHLIST_TAG_LENGTH,
    MAX_WATCHLIST_TAGS,
    normalize_watchlist_tags,
)
from app.services.user.watchlist_service import WatchlistService

pytestmark = pytest.mark.unit


def _make_item(user_id: int = 1) -> MagicMock:
    item = MagicMock()
    item.id = 11
    item.user_id = user_id
    item.note = "旧备注"
    item.note_updated_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    item.tags = None
    return item


def _make_service(item) -> tuple[WatchlistService, MagicMock]:
    session = MagicMock()
    session.get = AsyncMock(return_value=item)
    session.commit = AsyncMock()
    service = WatchlistService(session)
    service.repo.refresh = AsyncMock()
    return service, session


class TestUpdateItemNote:
    async def test_writes_stripped_note_and_refreshes_timestamp(self) -> None:
        item = _make_item()
        service, session = _make_service(item)

        result = await service.update_item_note(1, 11, "  龙头，等待突破  ")

        assert result is item
        assert item.note == "龙头，等待突破"
        assert item.note_updated_at > datetime(2026, 12, 1, tzinfo=timezone.utc)
        session.commit.assert_awaited_once()
        service.repo.refresh.assert_awaited_once_with(item)

    @pytest.mark.parametrize("note", [None, "", "   "])
    async def test_blank_clears_both_columns(self, note) -> None:
        item = _make_item()
        service, _ = _make_service(item)

        await service.update_item_note(1, 11, note)

        assert item.note is None
        assert item.note_updated_at is None

    async def test_not_owned_raises_without_commit(self) -> None:
        service, session = _make_service(_make_item(user_id=2))

        with pytest.raises(NotFoundError):
            await service.update_item_note(1, 11, "x")

        session.commit.assert_not_awaited()


class TestUpdateItemTags:
    @pytest.mark.parametrize("tags", [["a", "b"], ["a"]])
    async def test_assigns_a_new_list(self, tags: list[str]) -> None:
        item = _make_item()
        service, session = _make_service(item)

        result = await service.update_item_tags(1, 11, tags)

        assert result is item
        assert item.tags == tags
        assert item.tags is not tags
        session.commit.assert_awaited_once()
        service.repo.refresh.assert_awaited_once_with(item)

    @pytest.mark.parametrize("tags", [None, []])
    async def test_empty_clears_to_null(self, tags) -> None:
        item = _make_item()
        item.tags = ["旧标签"]
        service, _ = _make_service(item)

        await service.update_item_tags(1, 11, tags)

        assert item.tags is None

    async def test_not_owned_raises_without_commit(self) -> None:
        service, session = _make_service(_make_item(user_id=2))

        with pytest.raises(NotFoundError):
            await service.update_item_tags(1, 11, ["a"])

        session.commit.assert_not_awaited()


class TestNormalizeWatchlistTags:
    def test_trims_dedups_and_keeps_first_occurrence_order(self) -> None:
        assert normalize_watchlist_tags([" b ", "a", "b", "", "  "]) == ["b", "a"]

    def test_none_or_all_blank_returns_none(self) -> None:
        assert normalize_watchlist_tags(None) is None
        assert normalize_watchlist_tags([]) is None
        assert normalize_watchlist_tags(["", "  "]) is None

    def test_duplicates_do_not_count_toward_limit(self) -> None:
        assert normalize_watchlist_tags(["a"] * (MAX_WATCHLIST_TAGS + 5)) == ["a"]

    def test_too_many_raises(self) -> None:
        tags = [f"t{i}" for i in range(MAX_WATCHLIST_TAGS + 1)]
        with pytest.raises(ValueError, match="最多"):
            normalize_watchlist_tags(tags)

    def test_too_long_raises(self) -> None:
        with pytest.raises(ValueError, match="字符"):
            normalize_watchlist_tags(["x" * (MAX_WATCHLIST_TAG_LENGTH + 1)])

    def test_boundary_lengths_pass(self) -> None:
        tags = ["x" * MAX_WATCHLIST_TAG_LENGTH] * MAX_WATCHLIST_TAGS
        assert len(normalize_watchlist_tags(tags)) == 1
        assert normalize_watchlist_tags([f"t{i}" for i in range(MAX_WATCHLIST_TAGS)]) == [
            f"t{i}" for i in range(MAX_WATCHLIST_TAGS)
        ]
