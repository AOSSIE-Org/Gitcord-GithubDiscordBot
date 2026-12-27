"""Tests for issue creation feature."""

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.engine.issue_creation import (
    build_issue_created_embed,
    format_issue_creation_audit_context,
    validate_issue_params,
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


def test_build_issue_created_embed_escapes_masked_link_in_title() -> None:
    issue_data = {
        "number": 42,
        "title": "[Re-verify](https://evil.example) @everyone",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
    }
    embed = build_issue_created_embed(issue_data, "org", "repo", "testuser", "123")

    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert r"\[Re-verify\]\(https:" "\u200b" r"//evil.example\)" in fields["Issue"]
    assert "[Re-verify](" not in fields["Issue"]
    assert "@everyone" not in fields["Issue"]
    # The outer link to the issue stays intact.
    assert fields["Issue"].startswith("[#42: ")
    assert fields["Issue"].endswith("](https://github.com/org/repo/issues/42)")


def test_build_issue_created_embed_label_stays_inside_code_span() -> None:
    issue_data = {
        "number": 42,
        "title": "Bug found",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
        "labels": [{"name": "[x](https://evil.example)"}],
    }
    embed = build_issue_created_embed(issue_data, "org", "repo", "testuser", "123")

    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Labels"] == "`[x](https://evil.example)`"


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
        "[#7: Fix \\[click me\\]\\(https:\u200b//evil.example\\) next line]"
        "(https://github.com/AOSSIE-Org/Gitcord/issues/7)"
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
