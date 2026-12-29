"""Tests for invalid JSON and malformed payload guards in DiscordApiAdapter.list_roles_for_member and create_message."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.discord.api import DiscordApiAdapter


def _make_response(status_code: int, *, payload: object = None, json_exc: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = payload
    return resp


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("missing json")],
)
def test_list_roles_for_member_returns_empty_on_invalid_json(json_exc: Exception) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._list_roles = MagicMock(return_value=([{"id": "r1", "name": "Maintainer"}], True))  # type: ignore[method-assign]
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]

    assert adapter.list_roles_for_member("user1") == []


@pytest.mark.parametrize("payload", [[], None, "oops", 42, {"roles": None}, {"roles": "r1"}])
def test_list_roles_for_member_returns_empty_on_malformed_payload(payload: object) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._list_roles = MagicMock(return_value=([{"id": "r1", "name": "Maintainer"}], True))  # type: ignore[method-assign]
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]

    assert adapter.list_roles_for_member("user1") == []


@pytest.mark.parametrize(
    "bad_roles",
    [["r1", 123], ["r1", None], ["r1", {"id": "r1"}], ["r1", ""], ["r1", "   "]],
)
def test_list_roles_for_member_fails_closed_on_non_string_or_blank_role_id(
    bad_roles: list[object],
) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._list_roles = MagicMock(return_value=([{"id": "r1", "name": "Maintainer"}], True))  # type: ignore[method-assign]
    adapter._request = MagicMock(  # type: ignore[method-assign]
        return_value=_make_response(200, payload={"roles": bad_roles})
    )

    assert adapter.list_roles_for_member("user1") == []


def test_list_roles_for_member_returns_sorted_valid_role_names() -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._list_roles = MagicMock(  # type: ignore[method-assign]
        return_value=([{"id": "r1", "name": "Maintainer"}, {"id": "r2", "name": "Contributor"}], True)
    )
    adapter._request = MagicMock(  # type: ignore[method-assign]
        return_value=_make_response(200, payload={"roles": ["r1", "r2"]})
    )

    assert adapter.list_roles_for_member("user1") == ["Contributor", "Maintainer"]


@pytest.mark.parametrize(
    "roles_resp",
    [
        _make_response(200, json_exc=ValueError("bad json")),
        _make_response(200, json_exc=TypeError("bad type")),
        _make_response(200, json_exc=AttributeError("missing json")),
        _make_response(200, payload={"not": "a list"}),
        _make_response(200, payload=["not-a-dict"]),
        _make_response(200, payload=[{"name": "MissingId"}]),
        _make_response(200, payload=[{"id": "", "name": "BlankId"}]),
    ],
)
def test_list_roles_for_member_with_real_list_roles_handles_invalid_bodies(
    roles_resp: MagicMock,
) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._request = MagicMock(return_value=roles_resp)  # type: ignore[method-assign]

    assert adapter.list_roles_for_member("user1") == []


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("missing json")],
)
def test_create_message_returns_none_on_invalid_json(json_exc: Exception) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._client = MagicMock()
    adapter._client.request.return_value = _make_response(200, json_exc=json_exc)

    assert adapter.create_message("chan1", "hello") is None


@pytest.mark.parametrize("payload", [[], None, "oops", 123, {"id": ""}, {"id": "   "}, {"id": ["123"]}, {"id": 123}])
def test_create_message_returns_none_on_non_dict_or_missing_id(payload: object) -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._client = MagicMock()
    adapter._client.request.return_value = _make_response(201, payload=payload)

    assert adapter.create_message("chan1", "hello") is None


def test_create_message_returns_message_id_on_valid_dict() -> None:
    adapter = DiscordApiAdapter(token="tok", guild_id="guild1")
    adapter._client = MagicMock()
    adapter._client.request.return_value = _make_response(201, payload={"id": "999"})

    assert adapter.create_message("chan1", "hello") == "999"
