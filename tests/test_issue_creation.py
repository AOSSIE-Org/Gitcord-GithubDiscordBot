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
from ghdcbot.engine.notifications import (
    send_issue_opened_channel_notification,
    update_issue_channel_announcement_for_event,
)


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
    adapter = GitHubRestAdapter("token", "org", "https://api")
    
    # Mock _list_repos to return some dicts
    def mock_list_repos():
        yield {"name": "repo1"}
        yield {"name": "repo2"}
        yield {"id": 123} # No name, should be skipped
        
    monkeypatch.setattr(adapter, "_list_repos", mock_list_repos)
    
    names = adapter.list_org_repo_names()
    assert names == ["repo1", "repo2"]

def test_list_org_repo_names_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "https://api")
    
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
    adapter = GitHubRestAdapter("token", "org", "https://api")
    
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
    adapter = GitHubRestAdapter("token", "org", "https://api")
    
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.headers = {}
    
    mock_client = MagicMock()
    mock_client.post.return_value = mock_response
    monkeypatch.setattr(adapter, "_client", mock_client)
    
    issue = adapter.create_issue("org", "repo", "Test", "Body")
    
    assert issue is None


@pytest.mark.parametrize("bad_repo", [".", "..", "repo/sub", "my repo", "   "])
def test_validate_issue_params_rejects_dot_and_unsafe_repos(bad_repo: str) -> None:
    ok, err = validate_issue_params("Valid Title", bad_repo, "AOSSIE-Org")
    assert ok is False
    assert err


@pytest.mark.parametrize("bad_org", ["", "   ", ".", "..", "-bad", "bad-", "a--b", "org/../../other", "org name"])
def test_validate_issue_params_rejects_invalid_org(bad_org: str) -> None:
    ok, err = validate_issue_params("Valid Title", "my-repo", bad_org)
    assert ok is False
    assert err


def test_validate_issue_params_accepts_dotted_repo_and_hyphenated_org() -> None:
    ok, err = validate_issue_params("Valid Title", "my.repo_1-test", "AOSSIE-Org")
    assert ok is True
    assert err == ""


def test_build_issue_created_embed_escapes_markdown_and_rejects_unsafe_url() -> None:
    issue_data = {
        "number": 7,
        "title": "Fix [click me](https://evil.example)\nnext line",
        "html_url": "javascript:alert(1)",
        "state": "open",
        "labels": [{"name": "bug`inject"}],
    }
    embed = build_issue_created_embed(issue_data, "AOSSIE-Org", "Gitcord", "alice", "123")

    assert embed["url"] == "https://github.com/AOSSIE-Org/Gitcord/issues/7"
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Issue"] == (
        "[#7](https://github.com/AOSSIE-Org/Gitcord/issues/7): "
        "Fix \\[click me\\]\\(https://evil.example\\) next line"
    )
    assert fields["Labels"] == "`bug'inject`"


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://:443/issue/7",
        "https://github.com:99999/o/r/issues/7",
        "https://evil.example/issues/7",
        "https://evil.example/AOSSIE-Org/Gitcord/issues/7",
        "https://github.com/OtherOrg/Gitcord/issues/7",
        "https://github.com/AOSSIE-Org/Gitcord/pull/7",
        "https://user@github.com/AOSSIE-Org/Gitcord/issues/7",
    ],
)
def test_build_issue_created_embed_rejects_missing_host_or_invalid_port_urls(bad_url: str) -> None:
    issue_data = {"number": 7, "title": "Test", "html_url": bad_url, "state": "open"}
    embed = build_issue_created_embed(issue_data, "AOSSIE-Org", "Gitcord", "alice", "123")
    assert embed["url"] == "https://github.com/AOSSIE-Org/Gitcord/issues/7"


def test_build_issue_created_embed_accepts_canonical_www_github_url() -> None:
    issue_data = {
        "number": 7,
        "title": "Test",
        "html_url": "https://www.github.com/AOSSIE-Org/Gitcord/issues/7",
        "state": "open",
    }
    embed = build_issue_created_embed(issue_data, "AOSSIE-Org", "Gitcord", "alice", "123")
    assert embed["url"] == "https://www.github.com/AOSSIE-Org/Gitcord/issues/7"


@pytest.mark.asyncio
async def test_create_issue_command_strips_org_before_api_embed_and_audit() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch
    import discord
    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            mode="active",
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="  AOSSIE-Org  ",
            permissions={"write": True},
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    github_adapter = MagicMock()
    github_adapter.create_issue.return_value = {
        "number": 12,
        "title": "Bug report",
        "html_url": "https://github.com/AOSSIE-Org/Gitcord/issues/12",
        "state": "open",
        "labels": [],
    }
    storage = MagicMock()
    storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="123", github_user="alice"),
    ]

    captured: list[discord.app_commands.CommandTree] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: object, client: object) -> None:
        captured.append(tree_self)  # type: ignore[arg-type]
        orig_tree_init(tree_self, client)  # type: ignore[arg-type]

    def _fake_build_adapter(path_str: str, **kwargs: object) -> MagicMock:
        if "github" in path_str:
            return github_adapter
        if "storage" in path_str:
            return storage
        return MagicMock()

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", side_effect=_fake_build_adapter),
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

    tree = captured[0]
    create_cmds = [
        cmd for cmd in tree.get_commands(guild=discord.Object(id=123)) if cmd.name == "create-issue"
    ]
    assert len(create_cmds) == 1
    create_cmd = create_cmds[0]

    interaction = MagicMock()
    interaction.user.id = 123
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await create_cmd.callback(interaction, repo="  Gitcord  ", title="  Bug report  ", description="Details")

    github_adapter.create_issue.assert_called_once_with(
        "AOSSIE-Org", "Gitcord", "Bug report", "Details", None
    )
    audit_event = storage.append_audit_event.call_args[0][0]
    assert audit_event["context"]["owner"] == "AOSSIE-Org"
    embed = interaction.followup.send.call_args.kwargs["embed"]
    assert embed.url == "https://github.com/AOSSIE-Org/Gitcord/issues/12"


def test_build_issue_created_embed_preserves_enterprise_prefix_strips_creds_and_rejects_delimiters() -> None:
    # 1. Strips userinfo from api_base and preserves Enterprise path prefix & port
    issue_data = {
        "number": 9,
        "title": "Enterprise issue",
        "html_url": "https://ghe.example.com:8443/git/AOSSIE-Org/Gitcord/issues/9",
        "state": "open",
    }
    embed = build_issue_created_embed(
        issue_data,
        "AOSSIE-Org",
        "Gitcord",
        "alice",
        "123",
        api_base="https://svc:secret@ghe.example.com:8443/git/api/v3",
    )
    assert embed["url"] == "https://ghe.example.com:8443/git/AOSSIE-Org/Gitcord/issues/9"
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Repository"] == "[AOSSIE-Org/Gitcord](https://ghe.example.com:8443/git/AOSSIE-Org/Gitcord)"

    # 2. Maps GitHub Enterprise Cloud api.<tenant>.ghe.com to <tenant>.ghe.com
    ghe_cloud_embed = build_issue_created_embed(
        {
            "number": 7,
            "title": "Cloud issue",
            "html_url": "https://octocorp.ghe.com/AOSSIE-Org/Gitcord/issues/7",
        },
        "AOSSIE-Org",
        "Gitcord",
        "alice",
        "123",
        api_base="https://api.octocorp.ghe.com",
    )
    assert ghe_cloud_embed["url"] == "https://octocorp.ghe.com/AOSSIE-Org/Gitcord/issues/7"
    ghe_fields = {f["name"]: f["value"] for f in ghe_cloud_embed["fields"]}
    assert ghe_fields["Repository"] == "[AOSSIE-Org/Gitcord](https://octocorp.ghe.com/AOSSIE-Org/Gitcord)"

    # 3. Query with Markdown link-breaking delimiter falls back to canonical URL
    delim_embed = build_issue_created_embed(
        {
            "number": 7,
            "title": "Test",
            "html_url": "https://github.com/AOSSIE-Org/Gitcord/issues/7?x=)%20[evil](https://evil.example)",
        },
        "AOSSIE-Org",
        "Gitcord",
        "alice",
        "123",
    )
    assert delim_embed["url"] == "https://github.com/AOSSIE-Org/Gitcord/issues/7"


def test_build_issue_created_embed_normalizes_label_newlines() -> None:
    embed = build_issue_created_embed(
        {
            "number": 8,
            "title": "Newlines in labels",
            "html_url": "https://github.com/AOSSIE-Org/Gitcord/issues/8",
            "labels": [{"name": "bug\ntriage"}, "help\r\nwanted`now"],
        },
        "AOSSIE-Org",
        "Gitcord",
        "alice",
        "123",
    )
    labels_field = next(f for f in embed["fields"] if f["name"] == "Labels")
    assert labels_field["value"] == "`bug triage`, `help wanted'now`"
    assert "\n" not in labels_field["value"]
    assert "\r" not in labels_field["value"]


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
                "notifications": {"enabled": True, "issue_opened": True},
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
                "notifications": {"enabled": True, "issue_opened": True},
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
                "notifications": {"enabled": True, "issue_opened": True},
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
    fake_github.create_issue.assert_called_once()
    fake_discord.create_message.assert_not_called()
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True


def test_create_issue_skips_channel_post_when_issue_opened_disabled(tmp_path: Path) -> None:
    from ghdcbot.bot import run_bot

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim("123", "alice", "tok", datetime.now(UTC) + timedelta(hours=1))
    storage.mark_identity_verified("123", "alice")

    fake_github = MagicMock()
    fake_github.create_issue.return_value = {
        "number": 45,
        "title": "PR-only channel",
        "html_url": "https://github.com/test-org/my-repo/issues/45",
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
                "permissions": {"write": True},
                "pr_open_channels": {"my-repo": "chan-999"},
                "notifications": {"enabled": True, "pr_opened": True, "issue_opened": False},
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

    create_cmd = {
        c.name: c for c in captured_trees[0].get_commands(guild=discord.Object(id=123))
    }["create-issue"]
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

    asyncio.run(create_cmd.callback(interaction, repo="my-repo", title="PR-only channel"))
    fake_github.create_issue.assert_called_once()
    fake_discord.create_message.assert_not_called()
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True


def test_channel_announcement_uses_enterprise_web_origin_and_retries_save(tmp_path: Path) -> None:
    from ghdcbot.config.models import NotificationConfig

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim("123", "alice", "tok", datetime.now(UTC) + timedelta(hours=1))
    storage.mark_identity_verified("123", "alice")

    posted: list[tuple[str, str, list[dict] | None]] = []
    fake_discord = MagicMock()

    def _create_message(channel_id: str, content: str, embeds: list[dict] | None = None) -> str:
        posted.append((channel_id, content, embeds))
        return "msg-777"

    fake_discord.create_message.side_effect = _create_message

    orig_save = storage.save_issue_channel_announcement
    attempts = 0

    def _flaky_save(**kwargs: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient sqlite lock")
        orig_save(**kwargs)

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="my-repo",
        created_at=datetime(2026, 12, 27, 10, 0, tzinfo=UTC),
        payload={"issue_number": 99, "title": "Enterprise issue", "labels": []},
    )
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    notif_cfg = NotificationConfig(enabled=True, issue_opened=True)

    with patch.object(storage, "save_issue_channel_announcement", side_effect=_flaky_save):
        ok = send_issue_opened_channel_notification(
            event,
            storage,
            fake_discord,
            policy,
            notif_cfg,
            {"my-repo": "chan-999"},
            "test-org",
            github_web_origin="https://ghe.example.com:8443/git",
        )

    assert ok is True
    assert len(posted) == 1
    assert attempts == 2
    desc = posted[0][2][0]["description"]
    assert "https://ghe.example.com:8443/git/test-org/my-repo/issues/99" in desc
    assert "https://ghe.example.com:8443/git/test-org/my-repo" in desc
    tracked = storage.get_issue_channel_announcement("my-repo", 99)
    assert tracked is not None
    assert tracked["message_id"] == "msg-777"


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


def test_omitted_and_null_notifications_remain_disabled(tmp_path: Path) -> None:
    base_cfg = {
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
        },
        "assignments": {"review_roles": [], "issue_assignees": ["Mentor"]},
        "identity_mappings": [],
    }
    omitted_cfg = BotConfig.model_validate(base_cfg)
    assert omitted_cfg.discord.notifications is None

    null_cfg = BotConfig.model_validate(
        {
            **base_cfg,
            "discord": {**base_cfg["discord"], "notifications": None},
        }
    )
    assert null_cfg.discord.notifications is None


def test_build_issue_created_embed_escapes_unclosed_code_bold_and_mentions() -> None:
    issue_data = {
        "number": 4,
        "title": "@everyone @here <@&123456> **unclosed bold `unclosed code [link](https://example.com)",
        "html_url": "https://github.com/AOSSIE-Org/Gitcord/issues/4",
        "state": "open",
    }
    embed = build_issue_created_embed(issue_data, "AOSSIE-Org", "Gitcord", "alice", "123")
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    issue_val = fields["Issue"]

    assert issue_val.startswith("[#4](https://github.com/AOSSIE-Org/Gitcord/issues/4): ")
    assert "\\`" in issue_val
    assert "\\*\\*" in issue_val
    assert "\\[link\\]\\(https://example.com\\)" in issue_val
    assert "@everyone" not in issue_val
    assert "@here" not in issue_val
    assert "<@&123456>" not in issue_val
    assert "@\u200beveryone" in issue_val
    assert "@\u200bhere" in issue_val
    assert "<\u200b@&123456\\>" in issue_val
