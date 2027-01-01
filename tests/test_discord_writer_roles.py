"""Tests for DiscordPlanWriter._fetch_roles defensive JSON and schema handling."""

from __future__ import annotations

from unittest.mock import MagicMock

from ghdcbot.adapters.discord.writer import DiscordPlanWriter
from ghdcbot.core.models import DiscordRolePlan
from ghdcbot.core.modes import MutationPolicy, RunMode


def _make_writer(client: MagicMock) -> DiscordPlanWriter:
    writer = DiscordPlanWriter(token="fake-token", guild_id="12345")
    writer._client = client
    return writer


def test_fetch_roles_returns_none_on_invalid_json() -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")

    client = MagicMock()
    client.request.return_value = resp
    writer = _make_writer(client)

    assert writer._fetch_roles() is None
    assert writer._role_cache is None

    # apply_plans degrades gracefully without raising
    plan = DiscordRolePlan(
        discord_user_id="99",
        role="Contributor",
        action="add",
        reason="test",
        source={"origin": "test"},
    )
    policy = MutationPolicy(
        mode=RunMode.ACTIVE,
        github_write_allowed=False,
        discord_write_allowed=True,
    )
    writer.apply_plans([plan], policy)


def test_fetch_roles_returns_none_on_non_list_payload() -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"message": "unexpected object"}

    client = MagicMock()
    client.request.return_value = resp
    writer = _make_writer(client)

    assert writer._fetch_roles() is None
    assert writer._role_cache is None


def test_fetch_roles_skips_malformed_role_entries() -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = [
        "not-a-dict",
        {"id": "1"},  # missing name
        {"name": "NoId"},  # missing id
        {"name": "", "id": "2"},  # empty name
        {"name": "Contributor", "id": "100"},
    ]

    client = MagicMock()
    client.request.return_value = resp
    writer = _make_writer(client)

    assert writer._fetch_roles() == {"Contributor": "100"}
