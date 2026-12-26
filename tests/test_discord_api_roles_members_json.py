"""Tests for JSON/payload guards in DiscordApiAdapter role and member endpoints."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.discord.api import DiscordApiAdapter


def _make_response(status_code: int, payload: object = None, json_exc: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = payload
    return resp


@pytest.mark.parametrize("json_exc", [ValueError("bad json"), TypeError("bad type")])
def test_list_roles_handles_invalid_json(json_exc: Exception) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]
    roles, ok = adapter._list_roles()
    assert roles == []
    assert ok is False
    adapter.close()


@pytest.mark.parametrize("payload", [{}, None, "roles", 42])
def test_list_roles_rejects_non_list_payload(payload: object) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    roles, ok = adapter._list_roles()
    assert roles == []
    assert ok is False
    adapter.close()


def test_list_roles_rejects_malformed_entries() -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    payload = [
        "not-a-dict",
        {"id": 123, "name": "BadId"},
        {"id": "2", "name": "Maintainer"},
    ]
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    roles, ok = adapter._list_roles()
    assert roles == []
    assert ok is False
    adapter.close()


def test_list_roles_accepts_empty_and_sorts_valid_entries_safely() -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._request = MagicMock(return_value=_make_response(200, payload=[]))  # type: ignore[method-assign]
    roles, ok = adapter._list_roles()
    assert roles == []
    assert ok is True

    payload = [
        {"id": "2", "name": "Maintainer", "position": True},
        {"id": "1", "name": "Contributor", "position": 2},
    ]
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    roles, ok = adapter._list_roles()
    assert ok is True
    assert [r["id"] for r in roles] == ["2", "1"]
    adapter.close()


@pytest.mark.parametrize("json_exc", [ValueError("bad json"), TypeError("bad type")])
def test_list_members_handles_invalid_json(json_exc: Exception) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]
    members, ok = adapter._list_members()
    assert members == []
    assert ok is False
    adapter.close()


@pytest.mark.parametrize(
    "payload",
    [{}, None, "members", ["bad-item"], [{"user": None}], [{"user": {"id": 999}}]],
)
def test_list_members_rejects_malformed_payload(payload: object) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    members, ok = adapter._list_members()
    assert members == []
    assert ok is False
    adapter.close()


def test_list_roles_for_member_handles_invalid_json_and_non_dict() -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._list_roles = MagicMock(return_value=([{"id": "r1", "name": "Reviewer"}], True))  # type: ignore[method-assign]

    adapter._request = MagicMock(return_value=_make_response(200, json_exc=ValueError("bad")))  # type: ignore[method-assign]
    assert adapter.list_roles_for_member("u1") == []

    adapter._request = MagicMock(return_value=_make_response(200, payload=["not-dict"]))  # type: ignore[method-assign]
    assert adapter.list_roles_for_member("u1") == []

    adapter._request = MagicMock(return_value=_make_response(200, payload={"roles": "not-list"}))  # type: ignore[method-assign]
    assert adapter.list_roles_for_member("u1") == []

    adapter._request = MagicMock(
        return_value=_make_response(200, payload={"roles": ["r1", 123, None]})
    )  # type: ignore[method-assign]
    assert adapter.list_roles_for_member("u1") == ["Reviewer"]
    adapter.close()


def test_list_member_roles_returns_none_on_non_list_roles() -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="123")
    adapter._list_roles = MagicMock(return_value=([{"id": "r1", "name": "Reviewer"}], True))  # type: ignore[method-assign]

    adapter._list_members = MagicMock(
        return_value=([{"user": {"id": "u1"}, "roles": "corrupt"}, {"user": {"id": "u2"}, "roles": ["r1"]}], True)
    )  # type: ignore[method-assign]
    assert adapter.list_member_roles() is None

    adapter._list_members = MagicMock(
        return_value=([{"user": {"id": "u1"}}], True)
    )  # type: ignore[method-assign]
    assert adapter.list_member_roles() is None

    adapter._list_members = MagicMock(
        return_value=([{"user": {"id": "u1"}, "roles": []}, {"user": {"id": "u2"}, "roles": ["r1", 99]}], True)
    )  # type: ignore[method-assign]
    result = adapter.list_member_roles()
    assert result == {"u1": [], "u2": ["Reviewer"]}
    adapter.close()
