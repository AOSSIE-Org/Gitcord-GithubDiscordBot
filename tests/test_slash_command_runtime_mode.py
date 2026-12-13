from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.core.modes import MutationPolicy, RunMode


def _setup_bot_commands(
    tmp_path: Path,
    *,
    mode: str,
    write_enabled: bool,
    fake_gh: MagicMock,
    storage: SqliteStorage,
) -> dict:
    captured_commands: dict = {}

    class FakeTree:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def command(self, *args, **kwargs):
            name = kwargs.get("name")

            def _decorator(fn):
                captured_commands[name] = fn
                fn.autocomplete = lambda *a, **kw: (lambda f: f)
                return fn

            return _decorator

        def add_command(self, *args, **kwargs) -> None:
            pass

        def get_command(self, *args, **kwargs):
            return None

        def error(self, fn):
            return fn

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            self.user = MagicMock()

        def event(self, fn):
            return fn

        def run(self, *args, **kwargs) -> None:
            return None

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
runtime:
  mode: {mode}
  data_dir: {tmp_path}
  github_adapter: github_rest
  discord_adapter: discord_rest
  storage_adapter: sqlite
github:
  org: testorg
  token: CANARY_GH_TOKEN
  permissions:
    write: {str(write_enabled).lower()}
  repos:
    mode: allow
    names:
      - public-repo
assignments:
  issue_assignees:
    - Mentor
discord:
  guild_id: "1234567890"
  token: CANARY_DISCORD_TOKEN
  permissions:
    write: false
""",
        encoding="utf-8",
    )

    from ghdcbot import bot as bot_mod

    def _fake_build(name: str, **kwargs):
        if name == "sqlite":
            return storage
        if name == "github_rest":
            return fake_gh
        return MagicMock()

    with (
        patch.object(discord, "Client", FakeClient),
        patch.object(discord.app_commands, "CommandTree", FakeTree),
        patch.object(bot_mod, "build_adapter", side_effect=_fake_build),
    ):
        bot_mod.run_bot(str(cfg_path))

    return captured_commands


def _make_storage(tmp_path: Path) -> SqliteStorage:
    storage = SqliteStorage(tmp_path)
    storage.init_schema()
    storage.create_identity_claim(
        "1001", "normuser", "CODE1", datetime.now(UTC) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("1001", "normuser")
    return storage


def _make_member(user_id: int, role_name: str) -> MagicMock:
    role = MagicMock()
    role.name = role_name
    role.id = 111 if role_name == "Contributor" else 222
    member = MagicMock()
    member.id = user_id
    member.roles = [role]
    member.guild_permissions.administrator = False
    return member


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["dry-run", "observer"])
async def test_create_issue_blocked_in_non_active_modes(tmp_path: Path, mode: str) -> None:
    storage = _make_storage(tmp_path)
    fake_gh = MagicMock()
    commands = _setup_bot_commands(
        tmp_path, mode=mode, write_enabled=True, fake_gh=fake_gh, storage=storage
    )

    interaction = MagicMock()
    interaction.user = _make_member(1001, "Contributor")
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await commands["create-issue"](
        interaction, repo="public-repo", title="Test issue", description="Body"
    )

    fake_gh.create_issue.assert_not_called()
    msg = interaction.followup.send.call_args.args[0]
    assert f"Bot is in {mode} mode, no GitHub changes were made." in msg


@pytest.mark.asyncio
async def test_create_issue_blocked_when_write_false(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    fake_gh = MagicMock()
    commands = _setup_bot_commands(
        tmp_path, mode="dry-run", write_enabled=False, fake_gh=fake_gh, storage=storage
    )

    interaction = MagicMock()
    interaction.user = _make_member(1001, "Contributor")
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await commands["create-issue"](
        interaction, repo="public-repo", title="Test issue", description="Body"
    )

    fake_gh.create_issue.assert_not_called()
    msg = interaction.followup.send.call_args.args[0]
    assert "GitHub write permissions are not enabled" in msg


@pytest.mark.asyncio
async def test_create_issue_active_writes_and_audits(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    fake_gh = MagicMock()
    fake_gh.create_issue.return_value = {
        "number": 42,
        "title": "Test issue",
        "html_url": "https://github.com/testorg/public-repo/issues/42",
    }
    commands = _setup_bot_commands(
        tmp_path, mode="active", write_enabled=True, fake_gh=fake_gh, storage=storage
    )

    interaction = MagicMock()
    interaction.user = _make_member(1001, "Contributor")
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await commands["create-issue"](
        interaction, repo="public-repo", title="Test issue", description="Body"
    )

    fake_gh.create_issue.assert_called_once()
    events = storage.list_audit_events()
    created_events = [e for e in events if e.get("event_type") == "issue_created"]
    assert len(created_events) == 1
    ev = created_events[0]
    assert ev["actor_type"] == "discord_user"
    assert ev["actor_id"] == "1001"
    assert ev["timestamp"]
    assert ev["context"]["github_user"] == "normuser"
    assert ev["context"]["repo"] == "public-repo"

    from ghdcbot.engine.audit_export import filter_audit_events

    assert filter_audit_events(events, user="1001", event_type="issue_created") == [ev]
    assert filter_audit_events(events, user="normuser", event_type="issue_created") == [ev]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["dry-run", "observer"])
async def test_assign_issue_and_confirm_blocked_in_non_active_modes(
    tmp_path: Path, mode: str
) -> None:
    storage = _make_storage(tmp_path)
    fake_gh = MagicMock()
    fake_gh.get_issue.return_value = {"number": 1, "state": "open", "assignees": []}
    commands = _setup_bot_commands(
        tmp_path, mode=mode, write_enabled=True, fake_gh=fake_gh, storage=storage
    )

    interaction = MagicMock()
    interaction.user = _make_member(2002, "Mentor")
    interaction.response.send_message = AsyncMock()
    assignee = _make_member(1001, "Contributor")

    await commands["assign-issue"](
        interaction, repo="public-repo", issue_number=1, assignee_1=assignee
    )

    fake_gh.get_issue.assert_not_called()
    fake_gh.assign_issue.assert_not_called()
    msg = interaction.response.send_message.call_args.args[0]
    assert f"Bot is in {mode} mode, no GitHub changes were made." in msg

    from ghdcbot.bot import IssueAssignmentView

    view = IssueAssignmentView(
        github_adapter=fake_gh,
        owner="testorg",
        repo="public-repo",
        issue_number=1,
        storage=storage,
        discord_ids=["1001"],
        initial_github_assignees=["normuser"],
        requester_id=2002,
        policy=MutationPolicy(
            mode=RunMode(mode), github_write_allowed=True, discord_write_allowed=False
        ),
    )
    confirm_inter = MagicMock()
    confirm_inter.user = _make_member(2002, "Mentor")
    confirm_inter.response.defer = AsyncMock()
    confirm_inter.edit_original_response = AsyncMock()

    await view.confirm(confirm_inter)

    fake_gh.assign_issue.assert_not_called()
    confirm_msg = confirm_inter.edit_original_response.call_args.kwargs["content"]
    assert f"Bot is in {mode} mode, no GitHub changes were made." in confirm_msg


@pytest.mark.asyncio
async def test_assign_issue_blocked_when_write_false(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    fake_gh = MagicMock()
    commands = _setup_bot_commands(
        tmp_path, mode="dry-run", write_enabled=False, fake_gh=fake_gh, storage=storage
    )

    interaction = MagicMock()
    interaction.user = _make_member(2002, "Mentor")
    interaction.response.send_message = AsyncMock()
    assignee = _make_member(1001, "Contributor")

    await commands["assign-issue"](
        interaction, repo="public-repo", issue_number=1, assignee_1=assignee
    )

    fake_gh.assign_issue.assert_not_called()
    msg = interaction.response.send_message.call_args.args[0]
    assert "GitHub write permissions are not enabled" in msg


@pytest.mark.asyncio
async def test_assign_issue_active_writes_and_audits(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    fake_gh = MagicMock()
    fake_gh.get_issue.return_value = {"number": 1, "state": "open", "assignees": []}
    fake_gh.assign_issue.return_value = True
    commands = _setup_bot_commands(
        tmp_path, mode="active", write_enabled=True, fake_gh=fake_gh, storage=storage
    )

    interaction = MagicMock()
    interaction.user = _make_member(2002, "Mentor")
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    assignee = _make_member(1001, "Contributor")

    await commands["assign-issue"](
        interaction, repo="public-repo", issue_number=1, assignee_1=assignee
    )

    view = interaction.followup.send.call_args.kwargs["view"]
    confirm_inter = MagicMock()
    confirm_inter.user = _make_member(2002, "Mentor")
    confirm_inter.response.defer = AsyncMock()
    confirm_inter.edit_original_response = AsyncMock()

    await view.confirm(confirm_inter)

    fake_gh.assign_issue.assert_called_once_with("testorg", "public-repo", 1, "normuser")
    events = storage.list_audit_events()
    assert any(e.get("event_type") == "issue_assigned" for e in events)


@pytest.mark.asyncio
async def test_assign_issue_audit_records_only_successful_discord_ids(tmp_path: Path) -> None:
    storage = _make_storage(tmp_path)
    storage.create_identity_claim(
        "1002", "failuser", "CODE2", datetime.now(UTC) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("1002", "failuser")

    fake_gh = MagicMock()
    fake_gh.get_issue.return_value = {"number": 1, "state": "open", "assignees": []}
    fake_gh.assign_issue.side_effect = [True, False]

    from ghdcbot.bot import IssueAssignmentView

    view = IssueAssignmentView(
        github_adapter=fake_gh,
        owner="testorg",
        repo="public-repo",
        issue_number=1,
        storage=storage,
        discord_ids=["1001", "1002"],
        initial_github_assignees=["normuser", "failuser"],
        requester_id=2002,
        policy=MutationPolicy(
            mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=False
        ),
    )
    confirm_inter = MagicMock()
    confirm_inter.user = _make_member(2002, "Mentor")
    confirm_inter.response.defer = AsyncMock()
    confirm_inter.edit_original_response = AsyncMock()

    await view.confirm(confirm_inter)

    events = [e for e in storage.list_audit_events() if e.get("event_type") == "issue_assigned"]
    assert len(events) == 1
    assert events[0]["context"]["assignees"] == ["normuser"]
    assert events[0]["context"]["discord_ids"] == ["1001"]

