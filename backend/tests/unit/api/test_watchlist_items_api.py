"""自选股条目部分更新端点契约测试（#225：PATCH note / tags / groupId）。"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.dependencies import get_current_user
from app.main import app
from app.schemas.user import MAX_WATCHLIST_NOTE_LENGTH

pytestmark = pytest.mark.unit

ITEM_URL = "/api/v1/users/watchlist/items/11"


@pytest.fixture
def user():
    return type(
        "User",
        (object,),
        {"id": 1, "username": "user", "role": "user", "is_active": True},
    )()


@pytest.fixture
def auth_client(client, user):
    app.dependency_overrides[get_current_user] = lambda: user
    yield client
    app.dependency_overrides.clear()


def _item(**overrides):
    base = dict(
        id=11,
        stock_code="600519",
        market="sh",
        tags=None,
        note=None,
        note_updated_at=None,
        group_id=7,
        created_at=datetime(2026, 9, 2, tzinfo=timezone.utc),
    )
    base.update(overrides)
    return type("Item", (object,), base)()


class TestUpdateWatchlistItemApi:
    def test_note_only_returns_note_fields_without_moving(self, auth_client) -> None:
        updated = _item(note="龙头", note_updated_at=datetime(2026, 12, 16, tzinfo=timezone.utc))
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.update_item_note = AsyncMock(return_value=updated)
            service_cls.return_value.move_watchlist_item = AsyncMock()
            resp = auth_client.patch(ITEM_URL, json={"note": "  龙头  "})

        assert resp.status_code == 200
        service_cls.return_value.update_item_note.assert_awaited_once_with(1, 11, "龙头")
        service_cls.return_value.move_watchlist_item.assert_not_awaited()
        body = resp.json()
        assert body["note"] == "龙头"
        assert body["noteUpdatedAt"].startswith("2026-12-16T00:00:00")
        assert body["groupId"] == 7

    @pytest.mark.parametrize("payload", [{"note": None}, {"note": ""}, {"note": "   "}])
    def test_null_or_blank_note_clears(self, auth_client, payload) -> None:
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.update_item_note = AsyncMock(return_value=_item())
            resp = auth_client.patch(ITEM_URL, json=payload)

        assert resp.status_code == 200
        service_cls.return_value.update_item_note.assert_awaited_once_with(1, 11, None)
        assert resp.json()["note"] is None

    def test_group_id_still_moves(self, auth_client) -> None:
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.move_watchlist_item = AsyncMock(
                return_value=_item(group_id=8)
            )
            service_cls.return_value.update_item_note = AsyncMock()
            resp = auth_client.patch(ITEM_URL, json={"groupId": 8})

        assert resp.status_code == 200
        service_cls.return_value.move_watchlist_item.assert_awaited_once_with(1, 11, 8)
        service_cls.return_value.update_item_note.assert_not_awaited()
        assert resp.json()["groupId"] == 8

    def test_empty_body_400(self, auth_client) -> None:
        resp = auth_client.patch(ITEM_URL, json={})
        assert resp.status_code == 400

    def test_group_id_null_400_without_writes(self, auth_client) -> None:
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.update_item_note = AsyncMock()
            service_cls.return_value.move_watchlist_item = AsyncMock()
            resp = auth_client.patch(ITEM_URL, json={"groupId": None, "note": "x"})

        assert resp.status_code == 400
        service_cls.return_value.update_item_note.assert_not_awaited()
        service_cls.return_value.move_watchlist_item.assert_not_awaited()

    def test_tags_are_normalized(self, auth_client) -> None:
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.update_item_tags = AsyncMock(
                return_value=_item(tags=["a"])
            )
            resp = auth_client.patch(ITEM_URL, json={"tags": ["a", "a", "  "]})

        assert resp.status_code == 200
        service_cls.return_value.update_item_tags.assert_awaited_once_with(1, 11, ["a"])
        assert resp.json()["tags"] == ["a"]

    @pytest.mark.parametrize("payload", [{"tags": []}, {"tags": None}])
    def test_empty_tags_clear(self, auth_client, payload) -> None:
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.update_item_tags = AsyncMock(return_value=_item())
            resp = auth_client.patch(ITEM_URL, json=payload)

        assert resp.status_code == 200
        service_cls.return_value.update_item_tags.assert_awaited_once_with(1, 11, None)

    def test_too_many_tags_422(self, auth_client) -> None:
        resp = auth_client.patch(ITEM_URL, json={"tags": [f"t{i}" for i in range(11)]})
        assert resp.status_code == 422

    def test_too_long_tag_422(self, auth_client) -> None:
        resp = auth_client.patch(ITEM_URL, json={"tags": ["x" * 51]})
        assert resp.status_code == 422

    def test_too_long_note_422(self, auth_client) -> None:
        resp = auth_client.patch(ITEM_URL, json={"note": "x" * (MAX_WATCHLIST_NOTE_LENGTH + 1)})
        assert resp.status_code == 422

    def test_combined_fields_apply_all_and_return_last(self, auth_client) -> None:
        moved = _item(group_id=8, note="n", tags=["a"])
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.update_item_note = AsyncMock(return_value=_item(note="n"))
            service_cls.return_value.update_item_tags = AsyncMock(
                return_value=_item(note="n", tags=["a"])
            )
            service_cls.return_value.move_watchlist_item = AsyncMock(return_value=moved)
            resp = auth_client.patch(ITEM_URL, json={"groupId": 8, "note": "n", "tags": ["a"]})

        assert resp.status_code == 200
        service_cls.return_value.update_item_note.assert_awaited_once()
        service_cls.return_value.update_item_tags.assert_awaited_once()
        service_cls.return_value.move_watchlist_item.assert_awaited_once()
        body = resp.json()
        assert body["groupId"] == 8
        assert body["note"] == "n"
        assert body["tags"] == ["a"]


class TestLegacyRowsSerializeNoteDefaults:
    def test_get_groups_item_without_note_attributes_returns_nulls(self, auth_client) -> None:
        legacy = type(
            "Item",
            (object,),
            {
                "id": 11,
                "stock_code": "600519",
                "tags": None,
                "group_id": 7,
                "created_at": datetime(2026, 9, 2, tzinfo=timezone.utc),
            },
        )()
        group = type(
            "Group",
            (object,),
            {
                "id": 7,
                "name": "默认分组",
                "sort_order": 0,
                "is_default": True,
                "ai_review_enabled": False,
                "created_at": datetime(2026, 9, 2, tzinfo=timezone.utc),
                "items": [legacy],
            },
        )()
        with patch("app.api.v1.users.WatchlistService") as service_cls:
            service_cls.return_value.list_groups_with_items = AsyncMock(return_value=[group])
            resp = auth_client.get("/api/v1/users/watchlist/groups")

        assert resp.status_code == 200
        item = resp.json()[0]["items"][0]
        assert item["note"] is None
        assert item["noteUpdatedAt"] is None
