"""Tests for DiscordPlanWriter._fetch_roles defensive JSON and schema handling."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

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


def test_resolve_role_id_matches_case_insensitively_and_trimmed() -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = [
        {"name": "Contributor", "id": "100"},
        {"name": "  Core Reviewer ", "id": "200"},
    ]

    client = MagicMock()
    client.request.return_value = resp
    writer = _make_writer(client)

    assert writer._resolve_role_id("contributor") == "100"
    assert writer._resolve_role_id(" CONTRIBUTOR ") == "100"
    assert writer._resolve_role_id("core reviewer") == "200"
    assert writer._resolve_role_id("   ") is None


def test_resolve_role_id_prefers_exact_and_rejects_ambiguous_case(
    caplog: pytest.LogCaptureFixture,
) -> None:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = [
        {"name": "Contributor", "id": "1"},
        {"name": "contributor", "id": "2"},
    ]

    client = MagicMock()
    client.request.return_value = resp
    writer = _make_writer(client)

    assert writer._resolve_role_id("contributor") == "2"
    assert writer._resolve_role_id("Contributor") == "1"
    with caplog.at_level(logging.WARNING, logger="DiscordPlanWriter"):
        assert writer._resolve_role_id("CONTRIBUTOR") is None
    assert any("Ambiguous case-insensitive role match" in r.message for r in caplog.records)


def test_apply_plans_resolves_case_variant_role_for_add_and_remove() -> None:
    roles_resp = MagicMock()
    roles_resp.status_code = 200
    roles_resp.json.return_value = [{"name": "Contributor", "id": "100"}]

    write_resp = MagicMock()
    write_resp.status_code = 204

    client = MagicMock()
    client.request.side_effect = [roles_resp, write_resp, write_resp]
    writer = _make_writer(client)

    policy = MutationPolicy(
        mode=RunMode.ACTIVE,
        github_write_allowed=False,
        discord_write_allowed=True,
    )
    plans = [
        DiscordRolePlan(
            discord_user_id="99",
            role="contributor",
            action="add",
            reason="merged PR",
            source={"origin": "test"},
        ),
        DiscordRolePlan(
            discord_user_id="99",
            role="CONTRIBUTOR",
            action="remove",
            reason="score dropped",
            source={"origin": "test"},
        ),
    ]

    writer.apply_plans(plans, policy)

    assert client.request.call_count == 3
    assert client.request.call_args_list[1].args == ("PUT", "/guilds/12345/members/99/roles/100")
    assert client.request.call_args_list[2].args == ("DELETE", "/guilds/12345/members/99/roles/100")


def test_apply_plans_skips_mutation_on_ambiguous_case_collision() -> None:
    roles_resp = MagicMock()
    roles_resp.status_code = 200
    roles_resp.json.return_value = [
        {"name": "Contributor", "id": "1"},
        {"name": "contributor", "id": "2"},
    ]

    client = MagicMock()
    client.request.return_value = roles_resp
    writer = _make_writer(client)

    policy = MutationPolicy(
        mode=RunMode.ACTIVE,
        github_write_allowed=False,
        discord_write_allowed=True,
    )
    plan = DiscordRolePlan(
        discord_user_id="99",
        role="CONTRIBUTOR",
        action="add",
        reason="merged PR",
        source={"origin": "test"},
    )

    writer.apply_plans([plan], policy)

    assert client.request.call_count == 1
    assert client.request.call_args_list[0].args == ("GET", "/guilds/12345/roles")
