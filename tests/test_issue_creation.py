"""Tests for issue creation feature."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import BotConfig
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.engine.issue_creation import (
    build_created_issue_event,
    build_issue_created_embed,
    format_issue_creation_audit_context,
    validate_issue_params,
)
from ghdcbot.engine.notifications import update_issue_channel_announcement_for_event


def test_validate_issue_params_valid() -> None:
    ok, err = validate_issue_params("Valid Title", "my-repo", "org")
    assert ok is True
    assert err == ""

def test_validate_issue_params_empty_title() -> None:
    ok, err = validate_issue_params("", "my-repo", "org")
    assert ok is False
    assert "empty" in err.lower()

def test_validate_issue_params_title_too_long() -> None:
    long_title = "A" * 257
    ok, err = validate_issue_params(long_title, "my-repo", "org")
    assert ok is False
    assert "too long" in err.lower()

def test_validate_issue_params_empty_repo() -> None:
    ok, err = validate_issue_params("Title", "", "org")
    assert ok is False
    assert "empty" in err.lower()

def test_validate_issue_params_invalid_repo() -> None:
    ok, err = validate_issue_params("Title", "my repo", "org")
    assert ok is False
    assert "invalid" in err.lower()

def test_build_issue_created_embed() -> None:
    issue_data = {
        "number": 42,
        "title": "Bug found",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
    }
    embed = build_issue_created_embed(issue_data, "org", "repo", "testuser", "123")
    
    assert embed["title"] == "✅ Issue Created Successfully"
    assert embed["url"] == "https://github.com/org/repo/issues/42"
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "testuser" in fields["Creator"]
    assert "123" in fields["Creator"]
    assert "repo" in fields["Repository"]
    assert "42" in fields["Issue"]

def test_build_issue_created_embed_with_labels() -> None:
    issue_data = {
        "number": 42,
        "title": "Bug found",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
        "labels": [{"name": "bug"}, "urgent"]
    }
    embed = build_issue_created_embed(issue_data, "org", "repo", "testuser", "123")
    
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Labels"] == "`bug`, `urgent`"

def test_format_issue_creation_audit_context() -> None:
    ctx = format_issue_creation_audit_context("org", "repo", 42, "Title", "user", "123")
    assert ctx["action"] == "issue_created_from_discord"
    assert ctx["issue_number"] == 42
    assert ctx["creator_github"] == "user"
    assert ctx["github_user"] == "user"

def test_list_org_repo_names(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    # Mock _list_repos to return some dicts
    def mock_list_repos():
        yield {"name": "repo1"}
        yield {"name": "repo2"}
        yield {"id": 123} # No name, should be skipped
        
    monkeypatch.setattr(adapter, "_list_repos", mock_list_repos)
    
    names = adapter.list_org_repo_names()
    assert names == ["repo1", "repo2"]

def test_list_org_repo_names_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    call_count = 0
    def mock_list_repos():
        nonlocal call_count
        call_count += 1
        yield {"name": "repo1"}
        
    monkeypatch.setattr(adapter, "_list_repos", mock_list_repos)
    
    # First call should hit the mocked _list_repos
    names1 = adapter.list_org_repo_names()
    assert names1 == ["repo1"]
    assert call_count == 1
    
    # Second call should use cache
    names2 = adapter.list_org_repo_names()
    assert names2 == ["repo1"]
    assert call_count == 1  # Still 1
    
    # Explicit invalidation should cause another hit
    adapter.invalidate_repo_cache()
    names3 = adapter.list_org_repo_names()
    assert names3 == ["repo1"]
    assert call_count == 2

def test_create_issue_success(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    mock_response = MagicMock()
    mock_response.status_code = 201
    mock_response.json.return_value = {"number": 1, "title": "Test"}
    mock_response.headers = {}
    
    mock_client = MagicMock()
    mock_client.post.return_value = mock_response
    monkeypatch.setattr(adapter, "_client", mock_client)
    
    issue = adapter.create_issue("org", "repo", "Test", "Body", ["bug"])
    
    assert issue is not None
    assert issue["number"] == 1
    mock_client.post.assert_called_once()
    _, kwargs = mock_client.post.call_args
    assert kwargs["json"] == {"title": "Test", "body": "Body", "labels": ["bug"]}

def test_create_issue_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.headers = {}
    
    mock_client = MagicMock()
    mock_client.post.return_value = mock_response
    monkeypatch.setattr(adapter, "_client", mock_client)
    
    issue = adapter.create_issue("org", "repo", "Test", "Body")
    
    assert issue is None


def test_build_created_issue_event() -> None:
    issue_data = {
        "number": 77,
        "title": "Crash on startup",
        "labels": [{"name": "bug"}],
        "created_at": "2026-12-21T10:00:00Z",
    }
    event = build_created_issue_event(issue_data, "my-repo", "alice")
    assert event is not None
    assert event.event_type == "issue_opened"
    assert event.repo == "my-repo"
    assert event.github_user == "alice"
    assert event.payload["issue_number"] == 77
    assert event.payload["title"] == "Crash on startup"
    assert event.payload["labels"] == ["bug"]

    assert build_created_issue_event({}, "my-repo", "alice") is None


def test_create_issue_posts_channel_announcement_and_tracks_lifecycle(tmp_path: Path) -> None:
    from ghdcbot.bot import run_bot

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim("123", "alice", "tok", datetime.now(UTC) + timedelta(hours=1))
    storage.mark_identity_verified("123", "alice")

    fake_github = MagicMock()
    fake_github.create_issue.return_value = {
        "number": 42,
        "title": "Login fails on Safari",
        "html_url": "https://github.com/test-org/my-repo/issues/42",
        "state": "open",
        "labels": [{"name": "bug"}],
        "created_at": "2026-12-21T12:00:00Z",
    }

    posted_messages: list[tuple[str, str, list[dict] | None]] = []
    edited_messages: list[tuple[str, str, str, list[dict] | None]] = []

    fake_discord = MagicMock()

    def _create_message(channel_id: str, content: str, embeds: list[dict] | None = None) -> str:
        posted_messages.append((channel_id, content, embeds))
        return "msg-9001"

    def _edit_message(
        channel_id: str, message_id: str, content: str, embeds: list[dict] | None = None
    ) -> bool:
        edited_messages.append((channel_id, message_id, content, embeds))
        return True

    fake_discord.create_message.side_effect = _create_message
    fake_discord.edit_message.side_effect = _edit_message

    config = BotConfig.model_validate(
        {
            "runtime": {
                "mode": "active",
                "data_dir": str(tmp_path),
                "github_adapter": "ghdcbot.adapters.github.rest:GitHubRestAdapter",
                "discord_adapter": "ghdcbot.adapters.discord.api:DiscordApiAdapter",
                "storage_adapter": "ghdcbot.adapters.storage.sqlite:SqliteStorage",
            },
            "github": {
                "org": "test-org",
                "token": "fake-token",
                "api_base": "https://api.github.com",
                "permissions": {"write": True},
            },
            "discord": {
                "guild_id": "123",
                "token": "fake-discord-token",
                "permissions": {"write": True},
                "pr_open_channels": {"my-repo": "chan-999"},
            },
            "assignments": {"review_roles": [], "issue_assignees": ["Mentor"]},
            "identity_mappings": [],
        }
    )

    captured_trees: list[discord.app_commands.CommandTree] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: discord.app_commands.CommandTree, client: discord.Client) -> None:
        captured_trees.append(tree_self)
        orig_tree_init(tree_self, client)

    def fake_build_adapter(adapter_name: str, **kwargs: object) -> object:
        if "github" in adapter_name.lower():
            return fake_github
        if "storage" in adapter_name.lower():
            return storage
        return fake_discord

    with (
        patch("ghdcbot.bot.load_config", return_value=config),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake_token"),
        patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
        patch("ghdcbot.bot.GitHubIdentityReader"),
        patch("ghdcbot.bot.IdentityLinkService"),
        patch("ghdcbot.bot.SocialProfileService"),
        patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
        patch("discord.Client.run", side_effect=SystemExit(0)),
    ):
        try:
            run_bot("dummy.yaml")
        except SystemExit:
            pass

    commands = {c.name: c for c in captured_trees[0].get_commands(guild=discord.Object(id=123))}
    create_cmd = commands["create-issue"]

    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    member = MagicMock()
    member.id = 123
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=False)
    interaction.user = member

    import asyncio

    asyncio.run(create_cmd.callback(interaction, repo="my-repo", title="Login fails on Safari", label="bug"))

    # Ephemeral confirmation was sent
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True

    # Channel announcement was posted with creator's Discord mention and GitHub username
    assert len(posted_messages) == 1
    chan_id, content, embeds = posted_messages[0]
    assert chan_id == "chan-999"
    assert content == ""
    assert embeds and len(embeds) == 1
    desc = embeds[0]["description"]
    assert "Login fails on Safari" in desc
    assert "<@123>" in desc
    assert "alice" in desc
    assert "`bug`" in desc

    # Tracked in DB for lifecycle edits
    tracked = storage.get_issue_channel_announcement("my-repo", 42)
    assert tracked is not None
    assert tracked["channel_id"] == "chan-999"
    assert tracked["message_id"] == "msg-9001"
    assert tracked["author_github"] == "alice"
    assert tracked["status"] == "open"

    # Subsequent lifecycle event updates the tracked message
    close_event = ContributionEvent(
        github_user="alice",
        event_type="issue_closed",
        repo="my-repo",
        created_at=datetime(2026, 12, 21, 13, 0, tzinfo=UTC),
        payload={"issue_number": 42, "closed_by": "alice", "closed_at": "2026-12-21T13:00:00Z"},
    )
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    assert config.discord.notifications is not None
    assert config.discord.notifications.enabled is True
    assert config.discord.notifications.update_issue_channel_on_lifecycle is True
    assert config.discord.notifications.issue_assignment is False
    assert config.discord.notifications.pr_review_requested is False
    assert config.discord.notifications.pr_merged is False
    updated = update_issue_channel_announcement_for_event(
        close_event,
        storage,
        fake_discord,
        policy,
        config.discord.notifications,
        config.github.org,
    )
    assert updated is True
    assert len(edited_messages) == 1
    assert edited_messages[0][0] == "chan-999"
    assert edited_messages[0][1] == "msg-9001"


def test_create_issue_channel_post_failure_still_sends_ephemeral(tmp_path: Path) -> None:
    from ghdcbot.bot import run_bot

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim("123", "alice", "tok", datetime.now(UTC) + timedelta(hours=1))
    storage.mark_identity_verified("123", "alice")

    fake_github = MagicMock()
    fake_github.create_issue.return_value = {
        "number": 43,
        "title": "Minor typo",
        "html_url": "https://github.com/test-org/my-repo/issues/43",
        "state": "open",
    }

    fake_discord = MagicMock()
    fake_discord.create_message.side_effect = RuntimeError("Discord API unavailable")

    config = BotConfig.model_validate(
        {
            "runtime": {
                "mode": "active",
                "data_dir": str(tmp_path),
                "github_adapter": "ghdcbot.adapters.github.rest:GitHubRestAdapter",
                "discord_adapter": "ghdcbot.adapters.discord.api:DiscordApiAdapter",
                "storage_adapter": "ghdcbot.adapters.storage.sqlite:SqliteStorage",
            },
            "github": {
                "org": "test-org",
                "token": "fake-token",
                "api_base": "https://api.github.com",
                "permissions": {"write": True},
            },
            "discord": {
                "guild_id": "123",
                "token": "fake-discord-token",
                "permissions": {"write": True},
                "pr_open_channels": {"my-repo": "chan-999"},
            },
            "assignments": {"review_roles": [], "issue_assignees": ["Mentor"]},
            "identity_mappings": [],
        }
    )

    captured_trees: list[discord.app_commands.CommandTree] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: discord.app_commands.CommandTree, client: discord.Client) -> None:
        captured_trees.append(tree_self)
        orig_tree_init(tree_self, client)

    def fake_build_adapter(adapter_name: str, **kwargs: object) -> object:
        if "github" in adapter_name.lower():
            return fake_github
        if "storage" in adapter_name.lower():
            return storage
        return fake_discord

    with (
        patch("ghdcbot.bot.load_config", return_value=config),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake_token"),
        patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
        patch("ghdcbot.bot.GitHubIdentityReader"),
        patch("ghdcbot.bot.IdentityLinkService"),
        patch("ghdcbot.bot.SocialProfileService"),
        patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
        patch("discord.Client.run", side_effect=SystemExit(0)),
    ):
        try:
            run_bot("dummy.yaml")
        except SystemExit:
            pass

    commands = {c.name: c for c in captured_trees[0].get_commands(guild=discord.Object(id=123))}
    create_cmd = commands["create-issue"]

    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    member = MagicMock()
    member.id = 123
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=False)
    interaction.user = member

    import asyncio

    asyncio.run(create_cmd.callback(interaction, repo="my-repo", title="Minor typo"))
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True


def test_create_issue_skips_channel_post_when_discord_write_disabled(tmp_path: Path) -> None:
    from ghdcbot.bot import run_bot

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim("123", "alice", "tok", datetime.now(UTC) + timedelta(hours=1))
    storage.mark_identity_verified("123", "alice")

    fake_github = MagicMock()
    fake_github.create_issue.return_value = {
        "number": 44,
        "title": "Quiet issue",
        "html_url": "https://github.com/test-org/my-repo/issues/44",
        "state": "open",
    }

    fake_discord = MagicMock()

    config = BotConfig.model_validate(
        {
            "runtime": {
                "mode": "active",
                "data_dir": str(tmp_path),
                "github_adapter": "ghdcbot.adapters.github.rest:GitHubRestAdapter",
                "discord_adapter": "ghdcbot.adapters.discord.api:DiscordApiAdapter",
                "storage_adapter": "ghdcbot.adapters.storage.sqlite:SqliteStorage",
            },
            "github": {
                "org": "test-org",
                "token": "fake-token",
                "api_base": "https://api.github.com",
                "permissions": {"write": True},
            },
            "discord": {
                "guild_id": "123",
                "token": "fake-discord-token",
                "permissions": {"write": False},
                "pr_open_channels": {"my-repo": "chan-999"},
            },
            "assignments": {"review_roles": [], "issue_assignees": ["Mentor"]},
            "identity_mappings": [],
        }
    )

    captured_trees: list[discord.app_commands.CommandTree] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: discord.app_commands.CommandTree, client: discord.Client) -> None:
        captured_trees.append(tree_self)
        orig_tree_init(tree_self, client)

    def fake_build_adapter(adapter_name: str, **kwargs: object) -> object:
        if "github" in adapter_name.lower():
            return fake_github
        if "storage" in adapter_name.lower():
            return storage
        return fake_discord

    with (
        patch("ghdcbot.bot.load_config", return_value=config),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake_token"),
        patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
        patch("ghdcbot.bot.GitHubIdentityReader"),
        patch("ghdcbot.bot.IdentityLinkService"),
        patch("ghdcbot.bot.SocialProfileService"),
        patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
        patch("discord.Client.run", side_effect=SystemExit(0)),
    ):
        try:
            run_bot("dummy.yaml")
        except SystemExit:
            pass

    commands = {c.name: c for c in captured_trees[0].get_commands(guild=discord.Object(id=123))}
    create_cmd = commands["create-issue"]

    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    member = MagicMock()
    member.id = 123
    member.roles = []
    member.guild_permissions = SimpleNamespace(administrator=False)
    interaction.user = member

    import asyncio

    asyncio.run(create_cmd.callback(interaction, repo="my-repo", title="Quiet issue"))
    fake_discord.create_message.assert_not_called()
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True


def test_build_created_issue_event_uses_canonical_repo_name() -> None:
    issue_data = {
        "number": 88,
        "title": "Case test",
        "repository_url": "https://api.github.com/repos/test-org/My-Repo",
        "html_url": "https://github.com/test-org/My-Repo/issues/88",
        "created_at": "2026-12-21T10:00:00Z",
    }
    event = build_created_issue_event(issue_data, "my-repo", "alice")
    assert event is not None
    assert event.repo == "My-Repo"


def test_explicit_null_notifications_does_not_enable_dms(tmp_path: Path) -> None:
    config = BotConfig.model_validate(
        {
            "runtime": {
                "mode": "active",
                "data_dir": str(tmp_path),
                "github_adapter": "ghdcbot.adapters.github.rest:GitHubRestAdapter",
                "discord_adapter": "ghdcbot.adapters.discord.api:DiscordApiAdapter",
                "storage_adapter": "ghdcbot.adapters.storage.sqlite:SqliteStorage",
            },
            "github": {
                "org": "test-org",
                "token": "fake-token",
                "api_base": "https://api.github.com",
            },
            "discord": {
                "guild_id": "123",
                "token": "fake-discord-token",
                "notifications": None,
            },
            "assignments": {"review_roles": [], "issue_assignees": ["Mentor"]},
            "identity_mappings": [],
        }
    )
    notif = config.discord.notifications
    assert notif.enabled is True
    assert notif.update_issue_channel_on_lifecycle is True
    assert notif.issue_assignment is False
    assert notif.pr_review_requested is False
    assert notif.pr_review_result is False
    assert notif.pr_merged is False
    assert notif.pr_closed is False
    assert notif.issue_reopened is False
    assert notif.pr_reopened is False
