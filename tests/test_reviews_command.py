"""Tests for /reviews Discord slash command and GitHub review requests adapter."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.config.models import BotConfig, RepoFilterConfig, SlashCommandPermissionRule


class _SearchMockClient:
    def __init__(self, payload: dict | None = None, *, status_code: int = 200) -> None:
        self._payload = payload or {"items": []}
        self._status_code = status_code
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, path: str, params: dict | None = None, **kwargs: object) -> httpx.Response:
        self.calls.append((method, path, params))
        return httpx.Response(self._status_code, json=self._payload, headers={"X-RateLimit-Remaining": "10"})


# -----------------------------------------------------------------------------
# Adapter Tests
# -----------------------------------------------------------------------------

def test_list_review_requests_for_user_queries_and_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = _SearchMockClient({
        "items": [
            {
                "number": 101,
                "title": "Allowed PR",
                "html_url": "https://github.com/AOSSIE-Org/PictoPy/pull/101",
                "created_at": "2026-07-11T10:00:00Z",
                "updated_at": "2026-07-11T12:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/PictoPy",
                "user": {"login": "bob"},
                "draft": False,
            },
            {
                "number": 202,
                "title": "Denied PR",
                "html_url": "https://github.com/AOSSIE-Org/DeniedRepo/pull/202",
                "created_at": "2026-07-11T11:00:00Z",
                "updated_at": "2026-07-11T13:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/DeniedRepo",
                "user": {"login": "charlie"},
                "draft": True,
            },
        ]
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: RepoFilterConfig(mode="allow", names=["PictoPy"]),
    )

    prs = adapter.list_review_requests_for_user("alice")

    assert len(client.calls) >= 1
    method, path, params = client.calls[0]
    assert method == "GET"
    assert path == "/search/issues"
    assert params is not None
    assert params["q"] == "is:pr is:open review-requested:alice org:AOSSIE-Org"
    assert params["sort"] == "created"
    assert params["order"] == "asc"

    assert len(prs) == 1
    assert prs[0]["repo"] == "PictoPy"
    assert prs[0]["number"] == 101
    assert prs[0]["author"] == "bob"
    assert prs[0]["title"] == "Allowed PR"
    assert prs[0]["draft"] is False


def test_list_review_requests_for_user_with_repo_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = _SearchMockClient({
        "items": [
            {
                "number": 42,
                "title": "Repo Specific PR",
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/42",
                "created_at": "2026-07-11T10:00:00Z",
                "updated_at": "2026-07-11T12:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                "user": {"login": "bob"},
                "draft": False,
            }
        ]
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: None,
    )

    prs = adapter.list_review_requests_for_user("alice", repo="Gitcord")

    assert len(client.calls) >= 1
    method, path, params = client.calls[0]
    assert method == "GET"
    assert path == "/search/issues"
    assert params is not None
    assert params["q"] == "is:pr is:open review-requested:alice repo:AOSSIE-Org/Gitcord"
    assert len(prs) == 1
    assert prs[0]["repo"] == "Gitcord"


def test_list_review_requests_empty_user_or_error() -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")

    # Empty user returns empty list
    assert adapter.list_review_requests_for_user("") == []
    assert adapter.list_review_requests_for_user("   ") == []

    # API error raises RuntimeError to propagate failure
    error_client = _SearchMockClient(status_code=500)
    adapter._client = error_client  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        adapter.list_review_requests_for_user("alice")


def test_list_review_requests_uses_timeline_review_requested_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = _SearchMockClient({
        "items": [
            {
                "number": 101,
                "title": "PR with later review request",
                "html_url": "https://github.com/AOSSIE-Org/PictoPy/pull/101",
                "created_at": "2026-07-01T10:00:00Z",
                "updated_at": "2026-07-25T12:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/PictoPy",
                "user": {"login": "bob"},
                "draft": False,
            }
        ]
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: None,
    )
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda owner, repo, issue_num, **kwargs: [
            {
                "event": "review_requested",
                "requested_reviewer": {"login": "Alice"},
                "created_at": "2026-07-20T15:30:00Z",
            }
        ],
    )

    prs = adapter.list_review_requests_for_user("alice")
    assert len(prs) == 1
    assert prs[0]["created_at"] == "2026-07-01T10:00:00Z"
    assert prs[0]["requested_at"] == "2026-07-20T15:30:00Z"


# -----------------------------------------------------------------------------
# Bot Slash Command Tests
# -----------------------------------------------------------------------------

def _build_test_bot_config() -> Any:
    return BotConfig.model_validate({
        "runtime": {
            "mode": "active",
            "log_level": "INFO",
            "data_dir": "/tmp",
            "github_adapter": "ghdcbot.adapters.github.rest:GitHubRestAdapter",
            "discord_adapter": "ghdcbot.adapters.discord.api:DiscordApiAdapter",
            "storage_adapter": "ghdcbot.adapters.storage.sqlite:SqliteStorage",
        },
        "github": {
            "org": "AOSSIE-Org",
            "token": "fake-token",
            "api_base": "https://api.github.com",
            "permissions": {"write": True},
            "repos": {"mode": "allow", "names": ["Gitcord", "PictoPy"]},
        },
        "discord": {
            "guild_id": "123",
            "token": "fake-discord-token",
            "unrestricted_slash_commands": True,
        },
        "assignments": {"review_roles": [], "issue_assignees": []},
        "identity_mappings": [],
    })


def _setup_commands(config: Any, mock_github: Any, mock_storage: Any) -> dict[str, Any]:
    import discord

    from ghdcbot.bot import run_bot

    captured_trees: list[Any] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured_trees.append(tree_self)
        orig_tree_init(tree_self, client)

    def fake_build_adapter(adapter_name: str, **kwargs: Any) -> Any:
        if "github" in adapter_name.lower():
            return mock_github
        if "storage" in adapter_name.lower():
            return mock_storage
        return MagicMock()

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

    guild_id = int(config.discord.guild_id)
    tree = captured_trees[0]
    return {c.name: c for c in tree.get_commands(guild=discord.Object(id=guild_id))}


@pytest.mark.asyncio
async def test_reviews_command_self_lookup_success() -> None:
    config = _build_test_bot_config()
    mock_github = MagicMock()
    mock_github.list_review_requests_for_user.return_value = [
        {
            "repo": "Gitcord",
            "number": 42,
            "title": "Fix bug",
            "author": "bob",
            "created_at": "2026-06-10T10:00:00Z",
            "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/42",
            "draft": False,
        }
    ]
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.user.mention = "<@111>"
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await cmd.callback(interaction, contributor=None, repo=None, page=1)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_github.list_review_requests_for_user.assert_called_once_with("alice", repo=None)
    interaction.followup.send.assert_awaited_once()

    send_kwargs = interaction.followup.send.call_args[1]
    assert send_kwargs.get("ephemeral") is True
    embed = send_kwargs.get("embed")
    assert embed is not None
    assert "Pending Review Requests" in embed.title
    assert "alice" in embed.description
    assert len(embed.fields) == 1
    assert "Gitcord#42" in embed.fields[0].name


@pytest.mark.asyncio
async def test_reviews_command_contributor_lookup() -> None:
    config = _build_test_bot_config()
    mock_github = MagicMock()
    mock_github.list_review_requests_for_user.return_value = []
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="222", github_user="mentor_bob"),
    ]

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    contributor = MagicMock()
    contributor.id = 222
    contributor.mention = "<@222>"

    await cmd.callback(interaction, contributor=contributor, repo="PictoPy", page=1)

    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    mock_github.list_review_requests_for_user.assert_called_once_with("mentor_bob", repo="PictoPy")
    interaction.followup.send.assert_awaited_once()

    embed = interaction.followup.send.call_args[1].get("embed")
    assert embed is not None
    assert "All caught up" in embed.description
    assert "in `PictoPy`" in embed.description
    assert "across configured repositories" not in embed.description
    assert "<@222>" in embed.description


@pytest.mark.asyncio
async def test_reviews_command_contributor_permission_denied() -> None:
    config = _build_test_bot_config()
    config.discord.unrestricted_slash_commands = False
    config.discord.command_permissions = {
        "reviews": SlashCommandPermissionRule(role_names=["Mentor"]),
    }
    mock_github = MagicMock()
    mock_storage = MagicMock()

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.user.roles = []  # not a mentor
    interaction.guild.get_member.return_value = interaction.user
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    contributor = MagicMock()
    contributor.id = 222

    await cmd.callback(interaction, contributor=contributor)

    interaction.followup.send.assert_awaited_once()
    msg = interaction.followup.send.call_args[0][0]
    assert "permission" in msg.lower() or "not allowed" in msg.lower()
    assert interaction.followup.send.call_args[1].get("ephemeral") is True


@pytest.mark.asyncio
async def test_reviews_command_unlinked_identity() -> None:
    config = _build_test_bot_config()
    mock_github = MagicMock()
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = []  # no verified links

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    # 1. Unlinked self
    interaction_self = MagicMock()
    interaction_self.user.id = 999
    interaction_self.response.defer = AsyncMock()
    interaction_self.followup.send = AsyncMock()

    await cmd.callback(interaction_self, contributor=None)
    assert "You have not verified your GitHub identity" in interaction_self.followup.send.call_args[0][0]
    assert interaction_self.followup.send.call_args[1].get("ephemeral") is True

    # 2. Unlinked contributor
    interaction_other = MagicMock()
    interaction_other.user.id = 111
    interaction_other.response.defer = AsyncMock()
    interaction_other.followup.send = AsyncMock()
    target = MagicMock()
    target.id = 888
    target.mention = "<@888>"

    await cmd.callback(interaction_other, contributor=target)
    assert "<@888> has not verified their GitHub identity" in interaction_other.followup.send.call_args[0][0]


@pytest.mark.asyncio
async def test_reviews_command_error_handling() -> None:
    config = _build_test_bot_config()
    mock_github = MagicMock()
    mock_github.list_review_requests_for_user.side_effect = RuntimeError("GitHub outage")
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await cmd.callback(interaction, contributor=None)

    interaction.followup.send.assert_awaited_once()
    msg = interaction.followup.send.call_args[0][0]
    assert "Error fetching review requests" in msg
    assert interaction.followup.send.call_args[1].get("ephemeral") is True


@pytest.mark.asyncio
async def test_reviews_repo_autocomplete() -> None:
    config = _build_test_bot_config()
    commands = _setup_commands(config, MagicMock(), MagicMock())
    cmd = commands["reviews"]

    repo_params = [p for p in cmd.parameters if p.name == "repo"]
    assert len(repo_params) == 1
    assert repo_params[0].autocomplete is True

    callback = cmd._params["repo"].autocomplete
    interaction = MagicMock()

    choices = await callback(interaction, "Git")
    choice_values = [c.value for c in choices]
    assert "Gitcord" in choice_values
    assert "PictoPy" not in choice_values


def test_list_review_requests_timeline_failure_falls_back_to_created_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = _SearchMockClient({
        "items": [
            {
                "number": 102,
                "title": "PR with failing timeline pagination",
                "html_url": "https://github.com/AOSSIE-Org/PictoPy/pull/102",
                "created_at": "2026-07-05T10:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/PictoPy",
                "user": {"login": "bob"},
            }
        ]
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: None,
    )

    def _failing_timeline(*args: Any, **kwargs: Any) -> list[dict]:
        raise RuntimeError("Timeline pagination failed midway")

    monkeypatch.setattr(adapter, "_fetch_issue_timeline", _failing_timeline)

    prs = adapter.list_review_requests_for_user("alice")
    assert len(prs) == 1
    # Fallback to created_at when timeline retrieval fails
    assert prs[0]["requested_at"] == "2026-07-05T10:00:00Z"


def test_list_review_requests_capped_search_marks_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")

    # Simulate search that returns 5 full pages and total_count = 600
    page_items = [
        {
            "number": i,
            "title": f"PR {i}",
            "html_url": f"https://github.com/AOSSIE-Org/Gitcord/pull/{i}",
            "created_at": "2026-07-01T10:00:00Z",
            "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
            "user": {"login": "bob"},
        }
        for i in range(100)
    ]
    client = _SearchMockClient({
        "total_count": 600,
        "items": page_items,
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: None,
    )
    monkeypatch.setattr(adapter, "_fetch_active_review_requested_at", lambda *args: None)

    prs = adapter.list_review_requests_for_user("alice")
    assert getattr(prs, "incomplete", False) is True


def test_list_review_requests_capped_search_narrows_allowed_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ghdcbot.config.models import RepoFilterConfig

    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")

    # When org query runs, it returns total_count = 600 (capped).
    # Then it should re-run per-repo search for allowed repos "Gitcord" and "PictoPy".
    calls: list[str] = []

    def mock_request(method: str, path: str, *, params: dict | None = None, **kwargs: Any) -> Any:
        q = (params or {}).get("q", "")
        calls.append(q)
        if "org:AOSSIE-Org" in q:
            # Org search returns 100 items with total_count=600 to trigger capping
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "total_count": 600,
                    "items": [
                        {
                            "number": 999,
                            "title": "PR from other repo",
                            "html_url": "https://github.com/AOSSIE-Org/OtherRepo/pull/999",
                            "created_at": "2026-07-01T10:00:00Z",
                            "repository_url": "https://api.github.com/repos/AOSSIE-Org/OtherRepo",
                            "user": {"login": "bob"},
                        }
                    ] * 100,
                },
            )
        # Narrow per-repo search returns 1 repo-specific item and total_count=1 (not capped)
        repo_target = "Gitcord" if "Gitcord" in q else "PictoPy"
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "total_count": 1,
                "items": [
                    {
                        "number": 1,
                        "title": f"PR in {repo_target}",
                        "html_url": f"https://github.com/AOSSIE-Org/{repo_target}/pull/1",
                        "created_at": "2026-07-01T10:00:00Z",
                        "repository_url": f"https://api.github.com/repos/AOSSIE-Org/{repo_target}",
                        "user": {"login": "bob"},
                    }
                ],
            },
        )

    monkeypatch.setattr(adapter, "_request", mock_request)
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: RepoFilterConfig(mode="allow", names=["Gitcord", "PictoPy"]),
    )
    monkeypatch.setattr(adapter, "_fetch_active_review_requested_at", lambda *args: None)

    prs = adapter.list_review_requests_for_user("alice")
    # Both allowed repos were queried narrower
    assert any("repo:AOSSIE-Org/Gitcord" in c for c in calls)
    assert any("repo:AOSSIE-Org/PictoPy" in c for c in calls)
    assert len(prs) == 2
    assert getattr(prs, "incomplete", False) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", [None, " Gitcord "])
async def test_reviews_command_shows_incomplete_warning(repo: str | None) -> None:
    from ghdcbot.adapters.github.rest import ReviewRequestList

    config = _build_test_bot_config()
    mock_github = MagicMock()
    mock_github.list_review_requests_for_user.return_value = ReviewRequestList([], incomplete=True)
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await cmd.callback(interaction, contributor=None, repo=repo)

    interaction.followup.send.assert_awaited_once()
    embed = interaction.followup.send.call_args[1].get("embed")
    assert embed is not None
    assert embed.color.value == 0xFEE75C  # Yellow warning
    if repo:
        assert "Results for `Gitcord` may be incomplete" in embed.description
        assert "limit" not in embed.description.lower()
        assert "specify the `repo`" not in embed.description
    else:
        assert "reached the GitHub API limit" in embed.description
        assert "specify the `repo`" in embed.description


def test_list_review_requests_empty_response_with_incomplete_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When GitHub search times out and returns 0 items with incomplete_results=True, mark incomplete."""
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = _SearchMockClient({
        "total_count": 0,
        "incomplete_results": True,
        "items": [],
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: None,
    )

    prs = adapter.list_review_requests_for_user("alice")
    assert len(prs) == 0
    assert getattr(prs, "incomplete", False) is True


def test_list_review_requests_short_response_with_incomplete_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When GitHub search returns a partial page (< 100 items) with incomplete_results=True, mark incomplete."""
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = _SearchMockClient({
        "total_count": 2,
        "incomplete_results": True,
        "items": [
            {
                "number": 1,
                "title": "PR 1",
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/1",
                "created_at": "2026-07-01T10:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                "user": {"login": "bob"},
            },
            {
                "number": 2,
                "title": "PR 2",
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/2",
                "created_at": "2026-07-02T10:00:00Z",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                "user": {"login": "charlie"},
            },
        ],
    })
    adapter._client = client  # type: ignore[assignment]
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: None,
    )
    monkeypatch.setattr(adapter, "_fetch_active_review_requested_at", lambda *args: None)

    prs = adapter.list_review_requests_for_user("alice")
    assert len(prs) == 2
    assert getattr(prs, "incomplete", False) is True


@pytest.mark.asyncio
async def test_reviews_command_rejects_disallowed_repo() -> None:
    config = _build_test_bot_config()
    config = config.model_copy(
        update={
            "github": config.github.model_copy(
                update={"repos": RepoFilterConfig(mode="allow", names=["Gitcord"])}
            )
        }
    )
    mock_github = MagicMock()
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]

    commands = _setup_commands(config, mock_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await cmd.callback(interaction, contributor=None, repo="secret-repo")

    mock_github.list_review_requests_for_user.assert_not_called()
    interaction.followup.send.assert_awaited_once()
    msg = interaction.followup.send.call_args[0][0]
    assert "Repository **secret-repo** is not allowed by Gitcord configuration." in msg


def test_fetch_active_review_requested_at_supports_team_review_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_is_user_in_team",
        lambda org, slug, user: slug == "core-reviewers" and user == "alice",
    )
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *args, **kwargs: [
            {
                "event": "review_requested",
                "created_at": "2026-07-08T15:30:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "core-reviewers", "name": "Core Reviewers"},
            }
        ],
    )
    ts = adapter._fetch_active_review_requested_at("AOSSIE-Org", "Gitcord", 42, "alice")
    assert ts == "2026-07-08T15:30:00Z"


def test_fetch_active_review_requested_at_uses_newer_matching_team_and_ignores_unrelated_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_is_user_in_team",
        lambda org, slug, user: slug == "core-reviewers" and user == "alice",
    )
    # 1. Both user request and matching team request exist; older direct request wins (longest wait)
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *args, **kwargs: [
            {
                "event": "review_requested",
                "created_at": "2026-07-01T10:00:00Z",
                "requested_reviewer": {"login": "alice"},
                "requested_team": None,
            },
            {
                "event": "review_requested",
                "created_at": "2026-07-08T15:30:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "core-reviewers", "name": "Core Reviewers"},
            },
            {
                "event": "review_requested",
                "created_at": "2026-07-12T09:00:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "unrelated-team", "name": "Unrelated"},
            },
        ],
    )
    assert adapter._fetch_active_review_requested_at("AOSSIE-Org", "Gitcord", 42, "alice") == "2026-07-01T10:00:00Z"

    # 2. Only unrelated team requested -> returns None so caller falls back to PR created_at
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *args, **kwargs: [
            {
                "event": "review_requested",
                "created_at": "2026-07-12T09:00:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "unrelated-team", "name": "Unrelated"},
            },
        ],
    )
    assert adapter._fetch_active_review_requested_at("AOSSIE-Org", "Gitcord", 42, "alice") is None


@pytest.mark.asyncio
async def test_reviews_command_unsupported_adapter_and_repo_unaware_fallback_and_autocomplete() -> None:
    config = _build_test_bot_config()
    config = config.model_copy(
        update={
            "github": config.github.model_copy(
                update={"repos": RepoFilterConfig(mode="deny", names=["DeniedRepo"])}
            ),
            "discord": config.discord.model_copy(
                update={"pr_open_channels": {"AllowedRepo": "1", "DeniedRepo": "2"}}
            ),
        }
    )
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]

    # 1. Unsupported adapter returns explicit error instead of "All caught up!"
    unsupported_github = SimpleNamespace()
    commands = _setup_commands(config, unsupported_github, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    await cmd.callback(interaction, contributor=None)
    assert "cannot list review requests" in interaction.followup.send.call_args[0][0]

    # 2. Autocomplete excludes denied repositories even when present in pr_open_channels
    choices = await cmd._params["repo"].autocomplete(interaction, "")
    assert [c.value for c in choices] == ["AllowedRepo"]

    # 3. Repo-unaware adapter fallback filters locally by repo_name and allows page > 50
    class _RepoUnawareAdapter:
        def list_review_requests_for_user(self, github_user: str):
            return [
                {
                    "repo": "AllowedRepo",
                    "number": 1,
                    "title": "PR 1",
                    "html_url": "https://github.com/AOSSIE-Org/AllowedRepo/pull/1",
                    "created_at": "2026-07-01T10:00:00Z",
                    "requested_at": "2026-07-01T10:00:00Z",
                    "author": "bob",
                },
                {
                    "repo": "OtherRepo",
                    "number": 2,
                    "title": "PR 2",
                    "html_url": "https://github.com/AOSSIE-Org/OtherRepo/pull/2",
                    "created_at": "2026-07-01T10:00:00Z",
                    "requested_at": "2026-07-01T10:00:00Z",
                    "author": "carol",
                },
            ]

    commands2 = _setup_commands(config, _RepoUnawareAdapter(), mock_storage)
    cmd2 = commands2["reviews"]
    inter2 = MagicMock()
    inter2.user.id = 111
    inter2.response.defer = AsyncMock()
    inter2.followup.send = AsyncMock()
    await cmd2.callback(inter2, contributor=None, repo="AllowedRepo", page=55)
    embed = inter2.followup.send.call_args[1]["embed"]
    assert len(embed.fields) == 1
    assert "AllowedRepo#1" in embed.fields[0].name


def test_list_review_requests_rejects_non_bare_repo_and_exact_total_count_not_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ghdcbot.adapters.github import rest as rest_mod

    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    called = False

    def _fail_request(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Should not call GitHub for non-bare repo")

    monkeypatch.setattr(adapter, "_request", _fail_request)
    assert adapter.list_review_requests_for_user("alice", repo="cli repo:AOSSIE-Org/other") == []
    assert adapter.list_review_requests_for_user("alice", repo="../other") == []
    assert adapter.list_review_requests_for_user("alice", repo=".") == []
    assert called is False

    # Exact 500 matches across _GITHUB_SEARCH_MAX_PAGES=5 full pages should NOT mark incomplete
    monkeypatch.setattr(rest_mod, "_GITHUB_SEARCH_MAX_PAGES", 5)
    monkeypatch.setattr(adapter, "_fetch_active_review_requested_at", lambda *args: "2026-07-01T10:00:00Z")

    def _page_resp(method: str, path: str, params=None, **kwargs):
        page = (params or {}).get("page", 1)
        items = [
            {
                "number": (page - 1) * 100 + i + 1,
                "title": f"PR {(page - 1) * 100 + i + 1}",
                "html_url": f"https://github.com/AOSSIE-Org/Gitcord/pull/{(page - 1) * 100 + i + 1}",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                "user": {"login": "bob"},
                "created_at": "2026-07-01T10:00:00Z",
                "updated_at": "2026-07-01T10:00:00Z",
            }
            for i in range(100)
        ]
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"total_count": 500, "incomplete_results": False, "items": items}
        return resp

    monkeypatch.setattr(adapter, "_request", _page_resp)
    res = adapter.list_review_requests_for_user("alice", repo="Gitcord")
    assert len(res) == 500
    assert res.incomplete is False


def test_review_queue_sanitizes_pr_title_in_embed_field_names() -> None:
    from ghdcbot.engine.review_queue import build_review_queue_embed

    embed_dict = build_review_queue_embed(
        reviews=[
            {
                "repo": "Gitcord",
                "number": 7,
                "title": "Fix [link](https://evil.test) @everyone <@123456>",
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/7",
                "created_at": "2026-07-01T10:00:00Z",
                "requested_at": "2026-07-01T10:00:00Z",
                "author": "bob",
            }
        ],
        github_user="alice",
        target_mention="alice",
        org="AOSSIE-Org",
    )
    field_name = embed_dict["fields"][0]["name"]
    assert "[link]" not in field_name
    assert "\\[link\\]" in field_name
    assert "@everyone" not in field_name
    assert "<@123456>" not in field_name


def test_fetch_active_review_requested_at_excludes_removed_requests_and_defers_timeline_hydration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ghdcbot.adapters.github import rest as rest_mod

    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_is_user_in_team",
        lambda org, slug, user: slug == "core-reviewers" and user == "alice",
    )

    # 1. Direct request removed on Dec 10 -> active Dec 1 team request wins
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *args, **kwargs: [
            {
                "event": "review_requested",
                "created_at": "2026-12-01T10:00:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "core-reviewers"},
            },
            {
                "event": "review_requested",
                "created_at": "2026-12-09T10:00:00Z",
                "requested_reviewer": {"login": "alice"},
                "requested_team": None,
            },
            {
                "event": "review_request_removed",
                "created_at": "2026-12-10T10:00:00Z",
                "requested_reviewer": {"login": "alice"},
                "requested_team": None,
            },
        ],
    )
    assert adapter._fetch_active_review_requested_at("AOSSIE-Org", "Gitcord", 42, "alice") == "2026-12-01T10:00:00Z"

    # 2. Broad search capped -> timeline hydration happens only once for final selected PRs
    monkeypatch.setattr(rest_mod, "_load_repo_filter", lambda: RepoFilterConfig(mode="allow", names=["AllowedRepo"]))
    monkeypatch.setattr(rest_mod, "_GITHUB_SEARCH_MAX_PAGES", 1)

    timeline_calls: list[tuple[str, int]] = []

    def _track_timeline(owner: str, repo: str, pr_number: int, user: str) -> str:
        timeline_calls.append((repo, pr_number))
        return "2026-12-05T10:00:00Z"

    monkeypatch.setattr(adapter, "_fetch_active_review_requested_at", _track_timeline)

    def _capped_search(method: str, path: str, params=None, **kwargs):
        q = (params or {}).get("q", "")
        resp = MagicMock()
        resp.status_code = 200
        if "repo:AOSSIE-Org/AllowedRepo" in q:
            resp.json.return_value = {
                "total_count": 1,
                "incomplete_results": False,
                "items": [
                    {
                        "number": 99,
                        "title": "Narrow PR",
                        "html_url": "https://github.com/AOSSIE-Org/AllowedRepo/pull/99",
                        "repository_url": "https://api.github.com/repos/AOSSIE-Org/AllowedRepo",
                        "user": {"login": "bob"},
                        "created_at": "2026-12-01T00:00:00Z",
                        "updated_at": "2026-12-01T00:00:00Z",
                    }
                ],
            }
        else:
            resp.json.return_value = {
                "total_count": 200,
                "incomplete_results": True,
                "items": [
                    {
                        "number": 99,
                        "title": "Broad PR",
                        "html_url": "https://github.com/AOSSIE-Org/AllowedRepo/pull/99",
                        "repository_url": "https://api.github.com/repos/AOSSIE-Org/AllowedRepo",
                        "user": {"login": "bob"},
                        "created_at": "2026-12-01T00:00:00Z",
                        "updated_at": "2026-12-01T00:00:00Z",
                    }
                ],
            }
        return resp

    monkeypatch.setattr(adapter, "_request", _capped_search)
    res = adapter.list_review_requests_for_user("alice")
    assert len(res) == 1
    assert timeline_calls == [("AllowedRepo", 99)]


@pytest.mark.asyncio
async def test_reviews_command_aborts_long_rate_limit_sleep_within_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from ghdcbot.adapters.github import rest as rest_mod

    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    resp = MagicMock()
    resp.status_code = 403
    resp.reason_phrase = "Forbidden"
    resp.headers = {
        "X-RateLimit-Remaining": "0",
        "X-RateLimit-Reset": str(int(time.time()) + 1800),
    }

    mock_client = MagicMock()
    mock_client.request.return_value = resp
    monkeypatch.setattr(adapter, "_client", mock_client)
    monkeypatch.setattr(rest_mod.time, "sleep", MagicMock(side_effect=AssertionError("Should not sleep")))

    with pytest.raises(RuntimeError, match="GitHub search failed"):
        adapter.list_review_requests_for_user("alice", timeout_seconds=5.0)

    config = _build_test_bot_config()
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]
    commands = _setup_commands(config, adapter, mock_storage)
    cmd = commands["reviews"]

    interaction = MagicMock()
    interaction.user.id = 111
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    await cmd.callback(interaction, contributor=None)
    assert "Error fetching review requests" in interaction.followup.send.call_args[0][0]


def test_team_membership_cache_shared_across_prs_and_failed_lookup_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    assert isinstance(adapter._deadline_local, threading.local)

    # 1. Failed team membership lookup (None / 500) returns None from _is_user_in_team
    #    and causes _fetch_active_review_requested_at to return None instead of stale direct ts.
    monkeypatch.setattr(adapter, "_request", lambda *a, **kw: None)
    assert adapter._is_user_in_team("AOSSIE-Org", "core-reviewers", "alice") is None

    resp_404 = MagicMock()
    resp_404.status_code = 404
    monkeypatch.setattr(adapter, "_request", lambda *a, **kw: resp_404)
    assert adapter._is_user_in_team("AOSSIE-Org", "core-reviewers", "alice") is False

    monkeypatch.setattr(adapter, "_is_user_in_team", lambda org, slug, user: None)
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *a, **kw: [
            {
                "event": "review_requested",
                "created_at": "2026-12-01T10:00:00Z",
                "requested_reviewer": {"login": "alice"},
                "requested_team": None,
            },
            {
                "event": "review_requested",
                "created_at": "2026-12-10T10:00:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "core-reviewers"},
            },
        ],
    )
    assert adapter._fetch_active_review_requested_at("AOSSIE-Org", "Gitcord", 42, "alice") is None

    # 2. Shared team_membership_cache avoids duplicate membership calls across PRs in one fetch
    membership_calls: list[str] = []

    def _count_membership(org: str, slug: str, user: str) -> bool:
        membership_calls.append(slug)
        return True

    monkeypatch.setattr(adapter, "_is_user_in_team", _count_membership)
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *a, **kw: [
            {
                "event": "review_requested",
                "created_at": "2026-12-10T10:00:00Z",
                "requested_reviewer": None,
                "requested_team": {"slug": "core-reviewers"},
            }
        ],
    )

    search_resp = MagicMock()
    search_resp.status_code = 200
    search_resp.json.return_value = {
        "total_count": 2,
        "incomplete_results": False,
        "items": [
            {
                "number": 1,
                "title": "PR 1",
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/1",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                "user": {"login": "bob"},
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-01T00:00:00Z",
            },
            {
                "number": 2,
                "title": "PR 2",
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/2",
                "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                "user": {"login": "carol"},
                "created_at": "2026-12-01T00:00:00Z",
                "updated_at": "2026-12-01T00:00:00Z",
            },
        ],
    }
    monkeypatch.setattr(adapter, "_request", lambda *a, **kw: search_resp)

    res = adapter.list_review_requests_for_user("alice", repo="Gitcord")
    assert len(res) == 2
    assert membership_calls == ["core-reviewers"]


@pytest.mark.asyncio
async def test_reviews_command_filters_unscoped_adapter_and_bounds_token_mint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ghdcbot.adapters.github import app_auth
    from ghdcbot.adapters.github.app_auth import GitHubAppTokenProvider

    # 1. token_mint_deadline bounds httpx.Client timeout and aborts expired deadlines
    captured_timeouts: list[float] = []

    class _FakeClient:
        def __init__(self, *, timeout: float) -> None:
            captured_timeouts.append(timeout)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None):
            r = MagicMock()
            r.status_code = 201
            r.json.return_value = {"token": "tok", "expires_at": "2030-01-01T00:00:00Z"}
            return r

    monkeypatch.setattr(app_auth.httpx, "Client", _FakeClient)
    provider = GitHubAppTokenProvider(app_id="1", installation_id="2", private_key_pem="k")
    monkeypatch.setattr(provider, "_app_jwt", lambda: "jwt")
    with app_auth.token_mint_deadline(5.0):
        assert provider.get_token() == "tok"
    assert captured_timeouts and captured_timeouts[0] <= 5.0

    with app_auth.token_mint_deadline(0.0):
        with pytest.raises(RuntimeError, match="deadline exceeded"):
            provider._mint_installation_token()

    # 2. Unscoped adapter rows are re-filtered against config.github.repos before embed rendering
    config = _build_test_bot_config()
    config = config.model_copy(
        update={
            "github": config.github.model_copy(
                update={"repos": RepoFilterConfig(mode="allow", names=["AllowedRepo"])}
            )
        }
    )

    class _UnscopedAdapter:
        def list_review_requests_for_user(self, github_user: str):
            return [
                {
                    "repo": "AllowedRepo",
                    "number": 1,
                    "title": "Allowed PR",
                    "html_url": "https://github.com/AOSSIE-Org/AllowedRepo/pull/1",
                    "created_at": "2026-07-01T10:00:00Z",
                    "requested_at": "2026-07-01T10:00:00Z",
                    "author": "bob",
                },
                {
                    "repo": "SecretRepo",
                    "number": 2,
                    "title": "Secret PR",
                    "html_url": "https://github.com/AOSSIE-Org/SecretRepo/pull/2",
                    "created_at": "2026-07-01T10:00:00Z",
                    "requested_at": "2026-07-01T10:00:00Z",
                    "author": "eve",
                },
            ]

    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]
    commands = _setup_commands(config, _UnscopedAdapter(), mock_storage)
    inter = MagicMock()
    inter.user.id = 111
    inter.response.defer = AsyncMock()
    inter.followup.send = AsyncMock()
    await commands["reviews"].callback(inter, contributor=None)
    embed = inter.followup.send.call_args.kwargs["embed"]
    assert len(embed.fields) == 1
    assert "AllowedRepo#1" in embed.fields[0].name


@pytest.mark.asyncio
async def test_reviews_command_converts_validated_pydantic_api_base_to_string() -> None:
    from ghdcbot.config.models import (
        AssignmentConfig,
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RuntimeConfig,
    )

    validated_config = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            data_dir="/tmp",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="AOSSIE-Org",
            token="t",
            api_base="https://github.enterprise.example/api/v3",
        ),
        discord=DiscordConfig(guild_id="12345", token="d"),
        assignments=AssignmentConfig(),
        identity_mappings=[],
    )

    class _GheAdapter:
        def list_review_requests_for_user(self, github_user: str, *, repo: str | None = None):
            return [
                {
                    "repo": "AllowedRepo",
                    "number": 7,
                    "title": "GHE PR",
                    "html_url": "https://github.enterprise.example/AOSSIE-Org/AllowedRepo/pull/7",
                    "created_at": "2026-07-01T10:00:00Z",
                    "requested_at": "2026-07-01T10:00:00Z",
                    "author": "bob",
                }
            ]

    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        SimpleNamespace(discord_user_id="111", github_user="alice"),
    ]
    commands = _setup_commands(validated_config, _GheAdapter(), mock_storage)
    inter = MagicMock()
    inter.user.id = 111
    inter.response.defer = AsyncMock()
    inter.followup.send = AsyncMock()
    await commands["reviews"].callback(inter, contributor=None)
    embed = inter.followup.send.call_args.kwargs["embed"]
    assert "https://github.enterprise.example/AOSSIE-Org/AllowedRepo/pull/7" in embed.fields[0].value


def test_list_review_requests_drops_affirmatively_removed_assignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    monkeypatch.setattr(adapter, "_list_repos", lambda: [{"name": "Gitcord", "owner": {"login": "AOSSIE-Org"}}])

    class _SearchResp:
        status_code = 200
        headers = {}

        def json(self):
            return {
                "total_count": 1,
                "items": [
                    {
                        "number": 42,
                        "title": "Removed review",
                        "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/42",
                        "repository_url": "https://api.github.com/repos/AOSSIE-Org/Gitcord",
                        "user": {"login": "bob"},
                        "created_at": "2026-07-01T10:00:00Z",
                        "updated_at": "2026-07-02T10:00:00Z",
                        "draft": False,
                    }
                ],
            }

    monkeypatch.setattr(adapter, "_request", lambda *a, **kw: _SearchResp())
    monkeypatch.setattr(
        adapter,
        "_fetch_issue_timeline",
        lambda *args, **kwargs: [
            {
                "event": "review_requested",
                "created_at": "2026-07-01T10:00:00Z",
                "requested_reviewer": {"login": "alice"},
            },
            {
                "event": "review_request_removed",
                "created_at": "2026-07-02T10:00:00Z",
                "requested_reviewer": {"login": "alice"},
            },
        ],
    )
    rows = adapter.list_review_requests_for_user("alice")
    assert list(rows) == []


@pytest.mark.parametrize(
    "bad_repo",
    ["AOSSIE-Org/Gitcord", "repo name", "repo$name", ".", "..", "*" * 2000],
)
def test_reviews_and_pr_commands_reject_invalid_repo_name_before_adapter_call(
    monkeypatch, bad_repo: str
) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import IdentityMapping

    mock_client = MagicMock()
    mock_client.event = MagicMock(return_value=lambda f: f)
    mock_client.run = MagicMock()
    mock_tree = MagicMock()
    commands_by_name = {}

    def _fake_command(**kwargs):
        def _decorator(fn):
            cmd = MagicMock()
            cmd.callback = fn
            cmd.autocomplete = lambda param: (lambda afn: afn)
            commands_by_name[kwargs.get("name")] = cmd
            return cmd

        return _decorator

    mock_tree.command = _fake_command

    mock_gh = MagicMock()
    mock_storage = MagicMock()
    mock_storage.list_verified_identity_mappings.return_value = [
        IdentityMapping(discord_user_id="999", github_user="alice")
    ]

    bot_cfg = SimpleNamespace(
        runtime=SimpleNamespace(
            github_adapter="github_rest",
            discord_adapter="discord_api",
            storage_adapter="sqlite",
            data_dir=".",
            log_level="INFO",
            mode="active",
        ),
        github=SimpleNamespace(
            org="AOSSIE-Org",
            token="tok",
            api_base="https://api.github.com",
            repos=None,
        ),
        discord=SimpleNamespace(token="dtok", guild_id="123456"),
        identity=None,
    )

    monkeypatch.setattr("ghdcbot.bot.load_config", lambda _: bot_cfg)
    monkeypatch.setattr("ghdcbot.bot.configure_logging", lambda _: None)
    monkeypatch.setattr("ghdcbot.bot.resolve_github_token", lambda **_: "tok")
    monkeypatch.setattr(
        "ghdcbot.bot.build_adapter",
        lambda name, **_: (
            mock_gh
            if name == "github_rest"
            else (mock_storage if name == "sqlite" else MagicMock())
        ),
    )
    monkeypatch.setattr("ghdcbot.bot.discord.Client", lambda **_: mock_client)
    monkeypatch.setattr("ghdcbot.bot.app_commands.CommandTree", lambda _: mock_tree)

    run_bot("dummy.yaml")

    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.user = MagicMock(id=999, mention="<@999>")

    sent_messages: list[str] = []

    async def _defer(**kwargs):
        return None

    async def _send(msg="", **kwargs):
        sent_messages.append(msg)

    mock_interaction.response.defer = MagicMock(side_effect=_defer)
    mock_interaction.followup.send = MagicMock(side_effect=_send)

    asyncio.run(commands_by_name["reviews"].callback(mock_interaction, repo=bad_repo))
    mock_gh.list_review_requests_for_user.assert_not_called()
    assert len(sent_messages) == 1
    assert len(sent_messages[0]) <= 2000
    assert "without the owner prefix" in sent_messages[0]

    sent_messages.clear()
    asyncio.run(commands_by_name["pr"].callback(mock_interaction, repo=bad_repo))
    mock_gh.list_pull_requests_for_author.assert_not_called()
    assert len(sent_messages) == 1
    assert len(sent_messages[0]) <= 2000
    assert "without the owner prefix" in sent_messages[0]
