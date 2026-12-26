"""Tests for DiscordApiAdapter._request retrying on HTTP 429."""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx

from ghdcbot.adapters.discord import api as discord_api
from ghdcbot.adapters.discord.api import DiscordApiAdapter


def _response(
    status: int, json: object | None = None, headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        status,
        json=json,
        headers=headers,
        request=httpx.Request("GET", "https://discord.com/api/v10/x"),
    )


def _adapter(monkeypatch, responses: list[httpx.Response]) -> tuple[DiscordApiAdapter, list[float]]:
    sleeps: list[float] = []
    monkeypatch.setattr(discord_api.time, "sleep", sleeps.append)
    adapter = DiscordApiAdapter(token="test-token", guild_id="guild-1")
    client = MagicMock()
    client.request.side_effect = responses
    adapter._client = client
    return adapter, sleeps


def test_request_retries_after_429_then_succeeds(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch, [_response(429, {"retry_after": 0.5}), _response(200, [])]
    )

    response = adapter._request("GET", "/guilds/guild-1/members")

    assert response is not None
    assert response.status_code == 200
    assert sleeps == [0.5]
    assert adapter._client.request.call_count == 2


def test_request_gives_up_after_bounded_retries(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch, [_response(429, {"retry_after": 1.5}) for _ in range(4)]
    )

    assert adapter._request("GET", "/guilds/guild-1/roles") is None
    assert sleeps == [1.5, 1.5, 1.5]
    assert adapter._client.request.call_count == 4


def test_request_uses_default_wait_when_retry_after_missing(monkeypatch) -> None:
    adapter, sleeps = _adapter(monkeypatch, [_response(429), _response(200, [])])

    assert adapter._request("GET", "/x") is not None
    assert sleeps == [1.0]


def test_request_gives_up_when_retry_after_exceeds_the_cap(monkeypatch) -> None:
    # Discord asks for 900s. Sleeping less and retrying anyway would burn the retry budget and
    # can make the limit worse, so the adapter stops and reports the path as unavailable.
    adapter, sleeps = _adapter(
        monkeypatch, [_response(429, {"retry_after": 900}), _response(200, [])]
    )

    assert adapter._request("GET", "/x") is None
    assert sleeps == []
    assert adapter._client.request.call_count == 1


def test_request_uses_retry_after_header_when_body_has_none(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch,
        [_response(429, {"message": "rate limited"}, {"Retry-After": "2.5"}), _response(200, [])],
    )

    assert adapter._request("GET", "/x") is not None
    assert sleeps == [2.5]


def test_request_prefers_body_retry_after_over_the_header(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch,
        [_response(429, {"retry_after": 0.5}, {"Retry-After": "9"}), _response(200, [])],
    )

    assert adapter._request("GET", "/x") is not None
    assert sleeps == [0.5]


def test_request_ignores_a_non_numeric_retry_after_header(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch, [_response(429, None, {"Retry-After": "soon"}), _response(200, [])]
    )

    assert adapter._request("GET", "/x") is not None
    assert sleeps == [1.0]


def test_list_members_keeps_pages_when_a_429_is_retried(monkeypatch) -> None:
    page1 = [{"user": {"id": "1"}}]
    adapter, sleeps = _adapter(
        monkeypatch,
        [_response(200, page1), _response(429, {"retry_after": 0.2}), _response(200, []), ],
    )

    members, ok = adapter._list_members()

    assert ok is True
    assert members == page1
    assert sleeps == [0.2]


def test_request_uses_default_wait_when_retry_after_is_nan(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch, [_response(429, {"retry_after": "NaN"}), _response(200, [])]
    )

    response = adapter._request("GET", "/x")

    assert response is not None and response.status_code == 200
    assert sleeps == [1.0]


def test_request_retries_a_5xx_then_succeeds(monkeypatch) -> None:
    adapter, sleeps = _adapter(monkeypatch, [_response(503), _response(200, [])])

    response = adapter._request("GET", "/x")

    assert response is not None and response.status_code == 200
    assert sleeps == [1.0]


def test_request_backs_off_on_repeated_5xx_and_returns_the_last_response(monkeypatch) -> None:
    adapter, sleeps = _adapter(monkeypatch, [_response(502) for _ in range(4)])

    response = adapter._request("GET", "/x")

    assert response is not None and response.status_code == 502
    assert sleeps == [1.0, 2.0, 4.0]


def test_request_stops_cleanly_when_429_body_is_not_a_dict(monkeypatch) -> None:
    limit = discord_api._MAX_RATE_LIMIT_RETRIES
    adapter, sleeps = _adapter(monkeypatch, [_response(429, ["slow down"])] * (limit + 1))

    assert adapter._request("GET", "/guilds/guild-1/members") is None
    assert len(sleeps) == limit


def test_create_message_retries_429_and_5xx(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch,
        [
            _response(429, {"retry_after": 0.2}),
            _response(503),
            _response(201, {"id": "msg-42"}),
        ],
    )

    msg_id = adapter.create_message("chan-1", "hello")

    assert msg_id == "msg-42"
    assert sleeps == [0.2, 2.0]
    assert adapter._client.request.call_count == 3


def test_edit_message_retries_429(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch,
        [_response(429, {"retry_after": 0.3}), _response(200, {"id": "msg-1"})],
    )

    ok = adapter.edit_message("chan-1", "msg-1", "updated")

    assert ok is True
    assert sleeps == [0.3]
    assert adapter._client.request.call_count == 2


def test_send_dm_retries_429_on_channel_and_message(monkeypatch) -> None:
    adapter, sleeps = _adapter(
        monkeypatch,
        [
            _response(429, {"retry_after": 0.1}),
            _response(200, {"id": "dm-1"}),
            _response(429, {"retry_after": 0.2}),
            _response(200, {"id": "msg-1"}),
        ],
    )

    ok = adapter.send_dm("user-1", "hi")

    assert ok is True
    assert sleeps == [0.1, 0.2]
    assert adapter._client.request.call_count == 4


def test_add_and_remove_role_retry_429(monkeypatch) -> None:
    roles_resp = _response(200, [{"id": "r1", "name": "Contributor", "position": 1}])
    adapter, sleeps = _adapter(
        monkeypatch,
        [
            roles_resp,
            _response(429, {"retry_after": 0.15}),
            _response(204),
            roles_resp,
            _response(429, {"retry_after": 0.25}),
            _response(204),
        ],
    )

    assert adapter.add_role("user-1", "Contributor") is True
    adapter.remove_role("user-1", "Contributor")

    assert sleeps == [0.15, 0.25]
    assert adapter._client.request.call_count == 6
