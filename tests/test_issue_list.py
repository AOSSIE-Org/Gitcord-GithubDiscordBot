"""Tests for /issue command engine helpers (issue_list)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.engine.issue_list import (
    _chunk_message_lines,
    clamp_issue_limit,
    filter_open_issues,
    format_issue_list_messages,
    format_single_issue_entry,
    normalize_issue_labels,
    resolve_repo_for_issue,
)


def test_chunk_message_lines_reproduced_character_limit():
    messages = _chunk_message_lines(["A" * 100, "B" * 1890], max_chars=1900)

    assert len(messages) == 2
    assert len(messages[0]) == 100
    assert messages[1] == "B" * 1890
    assert len(messages[1]) <= 1900


def test_chunk_message_lines_full_chunk_preserves_continuation_marker():
    messages = _chunk_message_lines(["A" * 1900, "", "B"], max_chars=1900)

    assert messages == ["A" * 1900, "*(continued)*\nB"]
    assert all(len(message) <= 1900 for message in messages)


def test_chunk_message_lines_multiple_blank_separators_preserve_marker():
    messages = _chunk_message_lines(
        ["A" * 1900, "", "", "B"],
        max_chars=1900,
    )

    assert messages == ["A" * 1900, "*(continued)*\nB"]
    assert all(message != "*(continued)*" for message in messages)
    assert all(len(message) <= 1900 for message in messages)


def test_chunk_message_lines_preserves_interior_blank_line():
    messages = _chunk_message_lines(["header", "", "issue"], max_chars=100)

    assert messages == ["header\n\nissue"]


def test_format_issue_list_messages_preserves_blank_lines_between_entries():
    issues = [
        {
            "number": 1,
            "title": "First",
            "html_url": "https://github.com/org/repo/issues/1",
            "state": "open",
            "user": {"login": "alice"},
            "comments": 0,
            "labels": [],
        },
        {
            "number": 2,
            "title": "Second",
            "html_url": "https://github.com/org/repo/issues/2",
            "state": "open",
            "user": {"login": "bob"},
            "comments": 0,
            "labels": [],
        },
    ]

    messages = format_issue_list_messages(issues, org="org", repo="repo", limit=2)

    assert len(messages) == 1
    assert "\n\n• [#1]" in messages[0]
    assert "\n\n• [#2]" in messages[0]


def test_chunk_message_lines_continuation_marker_close_to_boundary():
    messages = _chunk_message_lines(["A" * 14, "BB"], max_chars=16)

    assert len(messages) == 2
    assert messages[1].startswith("*(continued)*")
    assert len(messages[1]) == 16
    assert messages[1].endswith("BB")
    assert messages[1] != "*(continued)*"


def test_chunk_message_lines_truncates_individually_long_line():
    messages = _chunk_message_lines(["A" * 30], max_chars=20)

    assert messages == ["A" * 19 + "…"]


def test_chunk_message_lines_multiple_chunks():
    messages = _chunk_message_lines(
        ["A" * 20, "B" * 20, "C" * 20],
        max_chars=30,
    )

    assert len(messages) == 3
    assert messages[0] == "A" * 20
    assert messages[1] == "B" * 20
    assert messages[2] == "C" * 20
    assert all(message != "*(continued)*" for message in messages)
    assert all(len(message) <= 30 for message in messages)


def test_chunk_message_lines_discards_blank_at_chunk_boundary():
    messages = _chunk_message_lines(
        ["A" * 20, "", "B" * 20],
        max_chars=30,
    )

    assert len(messages) == 2
    assert messages == ["A" * 20, "B" * 20]
    assert all(message != "*(continued)*" for message in messages)
    assert all(len(message) <= 30 for message in messages)


def test_chunk_message_lines_skips_empty_lines_without_marker_only_chunk():
    messages = _chunk_message_lines(
        ["A" * 20, "B" * 20, ""],
        max_chars=30,
    )

    assert len(messages) == 2
    assert "A" * 20 in messages[0]
    assert "B" * 20 in messages[1]
    assert all(message != "*(continued)*" for message in messages)
    assert all(len(message) <= 30 for message in messages)


def test_chunk_message_lines_never_exceeds_custom_limit():
    cases = [
        ([], 20),
        (["A" * 100, "B" * 1890], 1900),
        (["A" * 50, "B" * 50, "C" * 50], 30),
        (["A" * 20], 1),
        (["A" * 20, "B" * 20], 14),
        (["A", "B", "C"], 5),
    ]

    for lines, max_chars in cases:
        messages = _chunk_message_lines(lines, max_chars=max_chars)
        assert all(len(message) <= max_chars for message in messages)


def test_chunk_message_lines_continuation_marker_uses_available_space():
    messages = _chunk_message_lines(["A" * 14, "", "BB"], max_chars=16)

    assert messages == ["A" * 14, "*(continued)*\nBB"]
    assert all(len(message) <= 16 for message in messages)


@pytest.mark.parametrize("max_chars", [0, -1])
def test_chunk_message_lines_rejects_non_positive_limit(max_chars):
    with pytest.raises(ValueError, match="max_chars must be at least 1"):
        _chunk_message_lines(["A"], max_chars=max_chars)


def test_chunk_message_lines_supports_one_character_limit():
    assert _chunk_message_lines(["AA", "BB"], max_chars=1) == ["…", "…"]


def test_chunk_message_lines_supports_normal_positive_limit():
    messages = _chunk_message_lines(["alpha", "beta", "gamma"], max_chars=12)

    assert len(messages) == 2
    assert messages == ["alpha\nbeta", "gamma"]
    assert all(len(message) <= 12 for message in messages)


def test_clamp_issue_limit():
    assert clamp_issue_limit(None) == 10
    assert clamp_issue_limit(0) == 1
    assert clamp_issue_limit(-5) == 1
    assert clamp_issue_limit(25) == 25
    assert clamp_issue_limit(50) == 50
    assert clamp_issue_limit(100) == 50


def test_filter_open_issues_excludes_prs_and_closed():
    items = [
        {"number": 1, "title": "Issue 1", "state": "open"},
        {"number": 2, "title": "PR 2", "state": "open", "pull_request": {"url": "https://..."}},
        {"number": 3, "title": "Issue 3", "state": "closed"},
        {"number": 4, "title": "Issue 4", "state": "open"},
        {"number": 5, "title": "Issue 5", "state": "open"},
    ]
    filtered = filter_open_issues(items, limit=2)
    assert len(filtered) == 2
    assert [i["number"] for i in filtered] == [1, 4]


def test_format_single_issue_entry_with_author_and_labels():
    issue = {
        "number": 42,
        "title": "Add dark mode toggle",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
        "user": {"login": "octocat"},
        "comments": 3,
        "labels": [{"name": "enhancement"}, {"name": "ui"}],
        "body": "Please add dark mode.",
    }
    lines = format_single_issue_entry(issue, org="org", repo="repo", storage=None)
    assert len(lines) == 2
    assert lines[0] == "• [#42](<https://github.com/org/repo/issues/42>) — **Add dark mode toggle**"
    assert "Status: `Open 🟢`" in lines[1]
    assert "Opened by: octocat" in lines[1]
    assert "💬 3 comments" in lines[1]
    assert "🏷️ enhancement, ui" in lines[1]


def test_format_single_issue_entry_with_discord_link():
    mapping = MagicMock()
    mapping.github_user = "alice"
    mapping.discord_user_id = "123456789"
    storage = MagicMock()
    storage.list_verified_identity_mappings.return_value = [mapping]

    issue = {
        "number": 10,
        "title": "Fix bug",
        "html_url": "https://github.com/org/repo/issues/10",
        "state": "open",
        "user": {"login": "alice"},
        "comments": 1,
        "labels": [],
        "body": None,
    }
    lines = format_single_issue_entry(issue, org="org", repo="repo", storage=storage)
    assert len(lines) == 2
    assert "Opened by: <@123456789> (alice)" in lines[1]
    assert "💬 1 comment" in lines[1]
    assert "🏷️" not in lines[1]


def test_format_issue_list_messages_chunking():
    issues = [
        {
            "number": i,
            "title": f"Issue title {i} " + "X" * 100,
            "html_url": f"https://github.com/org/repo/issues/{i}",
            "state": "open",
            "user": {"login": f"user{i}"},
            "comments": i,
            "labels": [{"name": "bug"}],
            "body": "Body content " * 20,
        }
        for i in range(1, 20)
    ]
    messages = format_issue_list_messages(issues, org="org", repo="repo", limit=20)
    assert len(messages) > 1
    for msg in messages:
        assert len(msg) <= 1900


def test_resolve_repo_for_issue():
    config = MagicMock()
    config.github.repos.mode = "allow"
    config.github.repos.names = ["Knowledge-Agent"]
    config.discord.pr_open_channels = {"Knowledge-Agent": "11223344"}
    config.repo_contributor_roles = {}

    # Explicit repo allowed
    repo, err = resolve_repo_for_issue(config, repo="Knowledge-Agent")
    assert repo == "Knowledge-Agent"
    assert err is None

    # Explicit repo not allowed
    repo, err = resolve_repo_for_issue(config, repo="Unknown-Repo")
    assert repo is None
    assert "not allowed" in err

    # Auto-detect via channel ID
    repo, err = resolve_repo_for_issue(config, channel_id="11223344")
    assert repo == "Knowledge-Agent"
    assert err is None

    # Auto-detect via channel name
    repo, err = resolve_repo_for_issue(config, channel_name="knowledge-agent")
    assert repo == "Knowledge-Agent"
    assert err is None

    # Auto-detect via single repo
    repo, err = resolve_repo_for_issue(config)
    assert repo == "Knowledge-Agent"
    assert err is None

    # Multi-repo config
    config_multi = MagicMock()
    config_multi.github.repos.mode = "allow"
    config_multi.github.repos.names = ["Knowledge-Agent", "Devr.AI"]
    config_multi.discord.pr_open_channels = {"Knowledge-Agent": "11223344"}
    config_multi.repo_contributor_roles = {}

    # Multi-repo: explicit allowed repo chosen
    repo, err = resolve_repo_for_issue(config_multi, repo="Devr.AI")
    assert repo == "Devr.AI"
    assert err is None

    # Multi-repo: explicit repo with whitespace
    repo, err = resolve_repo_for_issue(config_multi, repo="  Devr.AI  ")
    assert repo == "Devr.AI"
    assert err is None

    # Multi-repo: cannot auto-detect, prompts to specify repo
    repo, err = resolve_repo_for_issue(config_multi, channel_id="99999999", channel_name="general")
    assert repo is None
    assert "specify repo" in err


def test_github_rest_adapter_list_repo_open_issues():
    from ghdcbot.adapters.github.rest import GitHubRestAdapter

    fake_items = [
        {"number": 1, "title": "Real issue 1", "state": "open"},
        {"number": 2, "title": "Pull request 2", "state": "open", "pull_request": {"url": "..."}},
        {"number": 3, "title": "Real issue 3", "state": "open"},
    ]

    with GitHubRestAdapter("fake-token", "fake-org", "https://api.github.com") as adapter:
        adapter._paginate = MagicMock(return_value=[fake_items])
        issues = adapter.list_repo_open_issues("fake-org", "fake-repo", limit=10)

        assert len(issues) == 2
        assert [i["number"] for i in issues] == [1, 3]
        adapter._paginate.assert_called_once_with(
            "/repos/fake-org/fake-repo/issues",
            params={"state": "open", "sort": "created", "direction": "desc", "per_page": 100},
            raise_on_error=True,
        )

        # Verify per_page specifies GitHub API page size
        adapter._paginate.reset_mock()
        adapter._paginate.return_value = [fake_items]
        adapter.list_repo_open_issues("fake-org", "fake-repo", limit=10, per_page=25)
        adapter._paginate.assert_called_once_with(
            "/repos/fake-org/fake-repo/issues",
            params={"state": "open", "sort": "created", "direction": "desc", "per_page": 25},
            raise_on_error=True,
        )

        # Verify per_page > 100 is clamped and does not exceed limit
        adapter._paginate.reset_mock()
        adapter._paginate.return_value = [fake_items]
        limited = adapter.list_repo_open_issues("fake-org", "fake-repo", limit=1, per_page=200)
        assert len(limited) == 1
        assert limited[0]["number"] == 1
        adapter._paginate.assert_called_once_with(
            "/repos/fake-org/fake-repo/issues",
            params={"state": "open", "sort": "created", "direction": "desc", "per_page": 100},
            raise_on_error=True,
        )

        # Verify non-positive limit returns empty list without making API calls
        adapter._paginate.reset_mock()
        assert adapter.list_repo_open_issues("fake-org", "fake-repo", limit=0) == []
        adapter._paginate.assert_not_called()

        # Verify mock returning None or yielding None propagates None
        adapter._paginate = MagicMock(return_value=None)
        assert adapter.list_repo_open_issues("fake-org", "fake-repo") is None
        adapter._paginate = MagicMock(return_value=[None])
        assert adapter.list_repo_open_issues("fake-org", "fake-repo") is None

        # Verify GitHubPaginationError propagates as None
        from ghdcbot.adapters.github.rest import GitHubPaginationError

        adapter._paginate = MagicMock(side_effect=GitHubPaginationError("Request failed"))
        assert adapter.list_repo_open_issues("fake-org", "fake-repo") is None

    assert adapter._client.is_closed

    # Verify request failure (None from _request) propagates None
    with GitHubRestAdapter("fake-token", "fake-org", "https://api.github.com") as real_paginate_adapter:
        real_paginate_adapter._request = MagicMock(return_value=None)
        assert real_paginate_adapter.list_repo_open_issues("fake-org", "nonexistent-repo") is None

        # Verify non-200 response (e.g. 500 server error) propagates None
        error_response = MagicMock(status_code=500)
        real_paginate_adapter._request = MagicMock(return_value=error_response)
        assert real_paginate_adapter.list_repo_open_issues("fake-org", "server-error-repo") is None

        # Verify 200 OK with empty issues list returns empty list [] (not None)
        ok_empty_response = MagicMock(status_code=200)
        ok_empty_response.json.return_value = []
        ok_empty_response.headers = {}
        real_paginate_adapter._request = MagicMock(return_value=ok_empty_response)
        assert real_paginate_adapter.list_repo_open_issues("fake-org", "empty-repo") == []

    assert real_paginate_adapter._client.is_closed


def test_list_repo_open_issues_concurrency() -> None:
    """Concurrent list_repo_open_issues invocations do not corrupt each other's error state."""
    import concurrent.futures
    from typing import Any
    from unittest.mock import MagicMock

    from ghdcbot.adapters.github.rest import GitHubRestAdapter

    with GitHubRestAdapter("fake-token", "fake-org", "https://api.github.com") as adapter:
        def fake_request(method: str, path: str, params: dict | None = None) -> Any:
            if "fail-repo" in path:
                return MagicMock(status_code=500)
            if "success-repo" in path:
                res = MagicMock(status_code=200)
                res.json.return_value = [{"number": 1, "title": "Success issue", "state": "open"}]
                res.headers = {}
                return res
            return None

        adapter._request = MagicMock(side_effect=fake_request)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            fut_fail = executor.submit(adapter.list_repo_open_issues, "fake-org", "fail-repo")
            fut_success = executor.submit(adapter.list_repo_open_issues, "fake-org", "success-repo")

            assert fut_fail.result() is None
            success_issues = fut_success.result()
            assert success_issues is not None
            assert len(success_issues) == 1
            assert success_issues[0]["number"] == 1


def test_issue_handling_fetch_error_vs_empty() -> None:
    """Exercise real issue_cmd.callback with None (fetch error) and [] (empty list)."""
    import asyncio
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="allow", names=["Knowledge-Agent", "Devr.AI"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    mock_gh = MagicMock()

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", return_value=mock_gh),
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
    issue_cmd = next(c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "issue")

    # 1. Error case (list_repo_open_issues returns None)
    mock_gh.list_repo_open_issues.return_value = None
    mock_interaction = MagicMock()
    mock_interaction.response.defer = AsyncMock()
    mock_interaction.followup.send = AsyncMock()
    mock_interaction.channel_id = 99999
    mock_interaction.channel.name = "general"
    mock_interaction.user.id = 456

    asyncio.run(issue_cmd.callback(mock_interaction, repo="Devr.AI", limit=5))

    mock_interaction.followup.send.assert_called_once()
    err_text = mock_interaction.followup.send.call_args[0][0]
    assert "❌ Error fetching issues. Please try again later." in err_text

    # 2. Empty case (list_repo_open_issues returns [])
    mock_gh.list_repo_open_issues.return_value = []
    mock_interaction.followup.send.reset_mock()

    asyncio.run(issue_cmd.callback(mock_interaction, repo="Devr.AI", limit=5))

    mock_interaction.followup.send.assert_called_once()
    empty_text = mock_interaction.followup.send.call_args[0][0]
    assert "No open issues found in **Devr.AI**." in empty_text


def test_issue_repo_autocomplete_choice_creation() -> None:
    """Issue repo autocomplete choices filter and map correctly via get_issue_repo_choices."""
    from ghdcbot.bot import get_issue_repo_choices
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="allow", names=["Knowledge-Agent", "Devr.AI"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    choices = get_issue_repo_choices(cfg, "dev")
    assert len(choices) == 1
    assert choices[0].name == "Devr.AI"
    assert choices[0].value == "Devr.AI"

    # Multiple match
    all_choices = get_issue_repo_choices(cfg, "")
    assert len(all_choices) == 2
    assert [c.name for c in all_choices] == ["Knowledge-Agent", "Devr.AI"]


def test_issue_repo_autocomplete_deny_mode_excludes_blocked_names() -> None:
    """Deny-mode github.repos.names are blocked — never returned as autocomplete choices."""
    from ghdcbot.bot import get_issue_repo_choices
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="deny", names=["blocked-repo"]),
        ),
        discord=DiscordConfig(
            guild_id="123",
            token="fake",
            pr_open_channels={"allowed-repo": "9999", "blocked-repo": "8888"},
        ),
    )

    choices = get_issue_repo_choices(cfg, "")
    assert [c.name for c in choices] == ["allowed-repo"]

    # With no alternate configured repos, deny mode yields no static suggestions
    # (assign-issue falls back to a dynamic org listing instead of suggesting blocked names).
    cfg_deny_only = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="deny", names=["blocked-repo"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )
    assert get_issue_repo_choices(cfg_deny_only, "") == []


def test_unassigned_open_issue_autocomplete_entries() -> None:
    """Assignment autocomplete keeps unassigned issues and drops assigned ones."""
    from ghdcbot.bot import unassigned_open_issue_autocomplete_entries

    raw = [
        {"number": 1, "title": "Free", "assignees": []},
        {"number": 2, "title": "Taken", "assignees": [{"login": "alice"}]},
        {"number": 3, "title": "Also free"},
    ]
    assert unassigned_open_issue_autocomplete_entries(raw) == [
        {"number": 1, "title": "Free"},
        {"number": 3, "title": "Also free"},
    ]
    assert unassigned_open_issue_autocomplete_entries(None) == []



def test_issue_repo_autocomplete_integration() -> None:
    """In run_bot, /issue command has repo param with autocomplete connected to config."""
    from typing import Any
    from unittest.mock import patch

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="allow", names=["Knowledge-Agent", "Devr.AI"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter"),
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

    assert len(captured) == 1
    tree = captured[0]
    issue_cmds = [
        cmd
        for cmd in tree.get_commands(guild=discord.Object(id=123))
        if cmd.name == "issue"
    ]
    assert len(issue_cmds) == 1
    issue = issue_cmds[0]

    # Verify repo parameter exists and has autocomplete registered using public API
    repo_params = [p for p in issue.parameters if p.name == "repo"]
    assert len(repo_params) == 1
    assert repo_params[0].autocomplete is True


def test_issue_cmd_with_explicit_repo() -> None:
    """Calling /issue with an explicit repo queries that repo."""
    import asyncio
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="allow", names=["Knowledge-Agent", "Devr.AI"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    mock_gh = MagicMock()
    mock_gh.list_repo_open_issues.return_value = [
        {"number": 101, "title": "Devr issue", "state": "open"}
    ]

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", return_value=mock_gh),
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
    issue_cmd = next(c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "issue")

    mock_interaction = MagicMock()
    mock_interaction.response.defer = AsyncMock()
    mock_interaction.followup.send = AsyncMock()
    mock_interaction.channel_id = 99999
    mock_interaction.channel.name = "general"
    mock_interaction.user.id = 456

    asyncio.run(issue_cmd.callback(mock_interaction, repo="Devr.AI", limit=5))

    mock_gh.list_repo_open_issues.assert_called_once_with("test-org", "Devr.AI", 5)
    mock_interaction.followup.send.assert_called_once()
    sent_text = mock_interaction.followup.send.call_args[0][0]
    assert "Devr.AI" in sent_text
    assert "#101" in sent_text





def test_normalize_issue_labels():
    assert normalize_issue_labels(None) is None
    assert normalize_issue_labels("   ") is None
    assert normalize_issue_labels(" , ,") is None
    assert normalize_issue_labels("good first issue") == "good first issue"
    assert normalize_issue_labels(" bug , help wanted,, ") == "bug,help wanted"


def test_format_issue_list_messages_empty_names_applied_filters():
    assert format_issue_list_messages([], org="org", repo="repo") == [
        "No open issues found in **repo**."
    ]
    assert format_issue_list_messages([], org="org", repo="repo", label="bug") == [
        "No open issues found in **repo** with label **bug**."
    ]
    assert format_issue_list_messages([], org="org", repo="repo", unassigned=True) == [
        "No open issues found in **repo** with no assignee."
    ]
    assert format_issue_list_messages(
        [], org="org", repo="repo", label="good first issue", unassigned=True
    ) == ["No open issues found in **repo** with label **good first issue** and no assignee."]


def test_format_issue_list_messages_empty_shortens_long_label():
    # A label far longer than a Discord message (2000 characters) is not echoed in full.
    full = "x" * 100
    assert format_issue_list_messages([], org="org", repo="repo", label=full) == [
        f"No open issues found in **repo** with label **{full}**."
    ]
    (message,) = format_issue_list_messages(
        [], org="org", repo="repo", label="x" * 6000, unassigned=True
    )
    assert message == (
        f"No open issues found in **repo** with label **{'x' * 99}…** and no assignee."
    )
    assert len(message) <= 2000


def test_list_repo_open_issues_label_and_unassigned_params():
    from ghdcbot.adapters.github.rest import GitHubRestAdapter

    base = {"state": "open", "sort": "created", "direction": "desc", "per_page": 100}
    items = [
        {"number": 1, "state": "open"},
        {"number": 2, "state": "open", "pull_request": {"url": "..."}},
        {"number": 3, "state": "open"},
        {"number": 4, "state": "open"},
    ]

    with GitHubRestAdapter("fake-token", "fake-org", "https://api.github.com") as adapter:
        adapter._paginate = MagicMock(return_value=[items])

        # Both filters are sent to GitHub; pull requests are still dropped and the
        # limit applies to what is left.
        issues = adapter.list_repo_open_issues(
            "fake-org", "fake-repo", limit=2, labels="good first issue,bug", unassigned=True
        )
        assert [i["number"] for i in issues] == [1, 3]
        adapter._paginate.assert_called_once_with(
            "/repos/fake-org/fake-repo/issues",
            params={**base, "labels": "good first issue,bug", "assignee": "none"},
            raise_on_error=True,
        )

        # Only the requested filter is sent.
        adapter._paginate.reset_mock()
        adapter.list_repo_open_issues("fake-org", "fake-repo", labels="bug")
        assert adapter._paginate.call_args.kwargs["params"] == {**base, "labels": "bug"}

        adapter._paginate.reset_mock()
        adapter.list_repo_open_issues("fake-org", "fake-repo", unassigned=True)
        assert adapter._paginate.call_args.kwargs["params"] == {**base, "assignee": "none"}

        # Default call: no labels and no assignee key at all.
        adapter._paginate.reset_mock()
        adapter.list_repo_open_issues("fake-org", "fake-repo")
        assert adapter._paginate.call_args.kwargs["params"] == base


def test_issue_cmd_passes_label_and_unassigned_filters() -> None:
    """/issue forwards normalized filters, leaves the default call unchanged, names filters when empty."""
    import asyncio
    from typing import Any
    from unittest.mock import AsyncMock, patch

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="allow", names=["Devr.AI"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    mock_gh = MagicMock()

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", return_value=mock_gh),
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
    issue_cmd = next(c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "issue")
    assert {p.name for p in issue_cmd.parameters} >= {"label", "unassigned"}

    mock_interaction = MagicMock()
    mock_interaction.response.defer = AsyncMock()
    mock_interaction.followup.send = AsyncMock()
    mock_interaction.channel_id = 99999
    mock_interaction.channel.name = "general"
    mock_interaction.user.id = 456

    # Default call is unchanged: no extra arguments.
    mock_gh.list_repo_open_issues.return_value = []
    asyncio.run(issue_cmd.callback(mock_interaction, repo="Devr.AI", limit=5))
    mock_gh.list_repo_open_issues.assert_called_once_with("test-org", "Devr.AI", 5)

    # A blank label and unassigned=False are treated as no filter.
    mock_gh.list_repo_open_issues.reset_mock()
    asyncio.run(issue_cmd.callback(mock_interaction, repo="Devr.AI", limit=5, label="  ,"))
    mock_gh.list_repo_open_issues.assert_called_once_with("test-org", "Devr.AI", 5)

    # Filters are forwarded and the empty reply says which ones were applied.
    mock_gh.list_repo_open_issues.reset_mock()
    mock_interaction.followup.send.reset_mock()
    asyncio.run(
        issue_cmd.callback(
            mock_interaction,
            repo="Devr.AI",
            limit=5,
            label=" good first issue , bug",
            unassigned=True,
        )
    )
    mock_gh.list_repo_open_issues.assert_called_once_with(
        "test-org", "Devr.AI", 5, labels="good first issue,bug", unassigned=True
    )
    sent_text = mock_interaction.followup.send.call_args[0][0]
    assert sent_text == (
        "No open issues found in **Devr.AI** with label **good first issue,bug** and no assignee."
    )


def test_resolve_repo_for_issue_falls_back_to_parent_channel_in_thread(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.engine.issue_list import resolve_repo_for_issue

    cfg = SimpleNamespace(
        github=SimpleNamespace(repos=SimpleNamespace(mode="allow", names=["repo-a", "repo-b"])),
        discord=SimpleNamespace(pr_open_channels={"repo-a": "111222333"}),
    )

    resolved, err = resolve_repo_for_issue(
        cfg,
        channel_id="999888777",
        channel_name="bug-discussion",
        parent_channel_id="111222333",
        parent_channel_name="general",
    )
    assert err is None
    assert resolved == "repo-a"

    resolved_by_name, err_by_name = resolve_repo_for_issue(
        cfg,
        channel_id="999888777",
        channel_name="bug-discussion",
        parent_channel_id="444555666",
        parent_channel_name="repo-b",
    )
    assert err_by_name is None
    assert resolved_by_name == "repo-b"

    # End-to-end check through /issue slash command callback inside a Discord thread
    captured_tree = None
    mock_client = MagicMock()
    mock_client.event = MagicMock(return_value=lambda f: f)
    mock_client.run = MagicMock()
    mock_tree = MagicMock()

    def _capture_tree(client):
        nonlocal captured_tree
        captured_tree = mock_tree
        return mock_tree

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
    mock_gh.list_repo_open_issues.return_value = []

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
            org="test-org",
            token="tok",
            api_base="https://api.github.com",
            repos=SimpleNamespace(mode="allow", names=["repo-a", "repo-b"]),
        ),
        discord=SimpleNamespace(
            token="dtok",
            guild_id="123456",
            pr_open_channels={"repo-a": "111222333"},
        ),
        identity=None,
    )

    monkeypatch.setattr("ghdcbot.bot.load_config", lambda _: bot_cfg)
    monkeypatch.setattr("ghdcbot.bot.configure_logging", lambda _: None)
    monkeypatch.setattr("ghdcbot.bot.resolve_github_token", lambda **_: "tok")
    monkeypatch.setattr(
        "ghdcbot.bot.build_adapter",
        lambda name, **_: mock_gh if name == "github_rest" else MagicMock(),
    )
    monkeypatch.setattr("ghdcbot.bot.discord.Client", lambda **_: mock_client)
    monkeypatch.setattr("ghdcbot.bot.app_commands.CommandTree", _capture_tree)

    run_bot("dummy.yaml")
    issue_cmd = commands_by_name["issue"]

    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.user = MagicMock(id=999)
    mock_interaction.channel_id = 999888777
    mock_interaction.channel = SimpleNamespace(
        id=999888777,
        name="bug-discussion",
        parent_id=111222333,
        parent=SimpleNamespace(name="general"),
    )

    async def _defer(**kwargs):
        return None

    async def _send(*args, **kwargs):
        return None

    mock_interaction.response.defer = MagicMock(side_effect=_defer)
    mock_interaction.followup.send = MagicMock(side_effect=_send)

    asyncio.run(issue_cmd.callback(mock_interaction, limit=5))
    mock_gh.list_repo_open_issues.assert_called_once_with("test-org", "repo-a", 5)

    # Also verify uncached parent (parent is None, parent_id still populated)
    mock_gh.list_repo_open_issues.reset_mock()
    mock_interaction.channel = SimpleNamespace(
        id=999888777,
        name="bug-discussion",
        parent_id=111222333,
        parent=None,
    )
    asyncio.run(issue_cmd.callback(mock_interaction, limit=5))
    mock_gh.list_repo_open_issues.assert_called_once_with("test-org", "repo-a", 5)

    # Thread name takes precedence over parent channel ID when both match different repos
    resolved_conflict, err_conflict = resolve_repo_for_issue(
        cfg,
        channel_id="999888777",
        channel_name="repo-b",
        parent_channel_id="111222333",
        parent_channel_name="general",
    )
    assert err_conflict is None
    assert resolved_conflict == "repo-b"


def test_filter_unassigned_open_issues() -> None:
    from ghdcbot.engine.issue_list import filter_unassigned_open_issues

    items = [
        {"number": 1, "state": "open", "assignee": {"login": "alice"}},
        {"number": 2, "state": "open", "assignees": [{"login": "bob"}]},
        {"number": 3, "state": "open", "pull_request": {"url": "..."}},
        {"number": 4, "state": "closed"},
        {"number": 5, "state": "open", "title": "Unassigned newcomer task"},
    ]
    res = filter_unassigned_open_issues(items, limit=10)
    assert [i["number"] for i in res] == [5]


def test_collect_good_first_issues_or_labels_and_dedupe() -> None:
    from unittest.mock import MagicMock

    from ghdcbot.engine.issue_list import collect_good_first_issues

    adapter = MagicMock()

    def fake_list(org, repo, limit, *, labels=None, unassigned=False):
        assert unassigned is True
        if repo == "repo-a" and labels == "good first issue":
            return [
                {"number": 10, "state": "open", "title": "GFI", "created_at": "2026-01-02T00:00:00Z"},
                {"number": 11, "state": "open", "title": "Both", "created_at": "2026-01-01T00:00:00Z"},
            ]
        if repo == "repo-a" and labels == "help wanted":
            return [
                {"number": 11, "state": "open", "title": "Both", "created_at": "2026-01-01T00:00:00Z"},
                {"number": 12, "state": "open", "title": "HW", "created_at": "2026-01-03T00:00:00Z"},
            ]
        if repo == "repo-a" and labels == "docs":
            return [
                {"number": 20, "state": "open", "title": "Docs fix", "created_at": "2026-01-04T00:00:00Z"},
            ]
        return []

    adapter.list_repo_open_issues.side_effect = fake_list

    items, failed = collect_good_first_issues(adapter, "org", ["repo-a"])
    assert failed == []
    assert [i["number"] for _, i in items] == [12, 10, 11]

    custom_items, _ = collect_good_first_issues(adapter, "org", ["repo-a"], label="docs")
    assert [i["number"] for _, i in custom_items] == [20]


def test_format_good_first_issue_messages_multi_repo_and_empty() -> None:
    from ghdcbot.engine.issue_list import format_good_first_issue_messages

    empty_msgs = format_good_first_issue_messages([], "org", repos=["repo-a"])
    assert "No open, unassigned issues found" in empty_msgs[0]
    assert "`good first issue` or `help wanted`" in empty_msgs[0]

    items = [
        ("repo-a", {"number": 7, "title": "Add test", "user": {"login": "alice"}, "comments": 1}),
        ("repo-b", {"number": 9, "title": "Fix typo", "user": {"login": "bob"}, "comments": 0}),
    ]
    msgs = format_good_first_issue_messages(items, "org", repos=["repo-a", "repo-b"])
    combined = "\n".join(msgs)
    assert "2 repositories" in combined
    assert "**repo-a** [#7]" in combined
    assert "**repo-b** [#9]" in combined


def test_good_first_issues_cmd_end_to_end() -> None:
    import asyncio
    from typing import Any
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="test-org",
            repos=RepoFilterConfig(mode="allow", names=["repo-a", "repo-b"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    mock_gh = MagicMock()
    mock_gh.list_repo_open_issues.side_effect = lambda org, repo, limit, *, labels=None, unassigned=False: (
        [{"number": 42, "state": "open", "title": "First task", "user": {"login": "alice"}}]
        if repo == "repo-a" and labels == "good first issue"
        else []
    )

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", return_value=mock_gh),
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
    cmd = next(
        c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "good-first-issues"
    )

    # 1. From #general with no repo -> scans configured repos (repo-a & repo-b)
    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.channel_id = 99999
    interaction.channel.name = "general"
    interaction.channel.parent_id = None
    interaction.channel.parent = None
    interaction.user.id = 456

    asyncio.run(cmd.callback(interaction))
    interaction.followup.send.assert_called_once()
    sent = interaction.followup.send.call_args[0][0]
    assert "repo-a" in sent
    assert "#42" in sent
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
    assert interaction.followup.send.call_args.kwargs["suppress_embeds"] is True

    # 2. Disallowed repo is rejected
    bad_interaction = MagicMock()
    bad_interaction.response.defer = AsyncMock()
    bad_interaction.followup.send = AsyncMock()
    bad_interaction.channel_id = 99999
    bad_interaction.channel.name = "general"
    bad_interaction.channel.parent_id = None
    bad_interaction.channel.parent = None
    bad_interaction.user.id = 456

    asyncio.run(cmd.callback(bad_interaction, repo="secret-repo"))
    assert "not allowed" in bad_interaction.followup.send.call_args[0][0]

    # 3. Autocomplete for repo and label
    repo_choices = asyncio.run(cmd._params["repo"].autocomplete(interaction, "repo-b"))
    assert [c.value for c in repo_choices] == ["repo-b"]

    label_choices = asyncio.run(cmd._params["label"].autocomplete(interaction, "help"))
    assert [c.value for c in label_choices] == ["help wanted"]

