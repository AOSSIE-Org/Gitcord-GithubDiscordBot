"""Tests for open PR listing helpers."""

from ghdcbot.engine.open_prs import (
    format_open_prs_messages,
    format_open_prs_report,
    list_open_prs_for_author,
)


def _pr(
    *,
    repo: str,
    number: int,
    author: str,
    title: str,
    created_at: str,
    html_url: str | None = None,
) -> dict:
    return {
        "repo": repo,
        "number": number,
        "author": author,
        "title": title,
        "created_at": created_at,
        "html_url": html_url,
    }


def test_list_open_prs_for_author_filters_case_insensitively() -> None:
    prs = [
        _pr(repo="a", number=1, author="Alice", title="One", created_at="2026-07-01T10:00:00Z"),
        _pr(repo="b", number=2, author="bob", title="Two", created_at="2026-07-02T10:00:00Z"),
        _pr(repo="c", number=3, author="alice", title="Three", created_at="2026-07-03T10:00:00Z"),
    ]

    matched = list_open_prs_for_author(prs, "ALICE")

    assert [pr["number"] for pr in matched] == [3, 1]


def test_list_open_prs_for_author_returns_empty_for_unknown_user() -> None:
    prs = [_pr(repo="a", number=1, author="bob", title="One", created_at="2026-07-01T10:00:00Z")]

    assert list_open_prs_for_author(prs, "alice") == []


def test_format_open_prs_report_includes_links_and_opened_dates() -> None:
    prs = [
        _pr(
            repo="Gitcord",
            number=42,
            author="alice",
            title="Add sync safety",
            created_at="2026-07-05T10:14:00Z",
            html_url="https://github.com/AOSSIE-Org/Gitcord/pull/42",
        )
    ]

    message = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
    )

    assert "Open PRs for <@123> (GitHub: alice)" in message
    assert "**Gitcord**#42 — Add sync safety" in message
    assert "opened 2026-07-05 10:14 UTC" in message
    assert "https://github.com/AOSSIE-Org/Gitcord/pull/42" in message


def test_format_open_prs_report_builds_url_when_html_url_missing() -> None:
    prs = [
        _pr(
            repo="EduAid",
            number=7,
            author="alice",
            title="Fix flow",
            created_at="2026-07-01T08:02:00Z",
        )
    ]

    message = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
    )

    assert "https://github.com/AOSSIE-Org/EduAid/pull/7" in message


def test_format_open_prs_report_empty_result() -> None:
    message = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=[],
        org="AOSSIE-Org",
    )

    assert "No open PRs found in configured repos." in message


def test_format_open_prs_report_truncates_long_lists() -> None:
    prs = [
        _pr(
            repo="repo",
            number=i,
            author="alice",
            title=f"PR {i}",
            created_at=f"2026-07-{i:02d}T10:00:00Z",
        )
        for i in range(1, 23)
    ]

    message = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
        max_items=20,
    )

    assert "…and 2 more open PR(s) not shown." in message


def test_format_open_prs_messages_chunks_over_2000_chars() -> None:
    prs = [
        _pr(
            repo=f"Gitcord-GithubDiscordBot-Service-{i:02d}",
            number=100 + i,
            author="alice",
            title=f"Fix critical vulnerability in authentication token verification mechanism part {i}",
            created_at=f"2026-07-{(i % 28) + 1:02d}T10:14:00Z",
            html_url=f"https://github.com/AOSSIE-Org/Gitcord-GithubDiscordBot-Service-{i:02d}/pull/{100 + i}",
        )
        for i in range(1, 21)
    ]

    raw_report = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
    )
    # The full report for 20 PRs is well over Discord's 2,000 char limit (around 4,400 chars)
    assert len(raw_report) > 2000
    assert len(raw_report) > 4000

    chunks = format_open_prs_messages(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
    )

    # Must be split into multiple chunks under the 1,900 limit
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 1900

    # No PR is lost
    joined = "\n".join(chunks)
    for i in range(1, 21):
        assert f"{i}. **Gitcord-GithubDiscordBot-Service-{i:02d}**#{100 + i}" in joined

    # Order is preserved
    positions = [
        joined.index(f"{i}. **Gitcord-GithubDiscordBot-Service-{i:02d}**#{100 + i}")
        for i in range(1, 21)
    ]
    assert positions == sorted(positions)

    # No PR entry is cut in half across two chunks
    for chunk in chunks:
        lines = chunk.splitlines()
        assert not lines[0].startswith("   opened ")
        assert not lines[0].startswith("   http")
        for idx, line in enumerate(lines):
            if line.startswith("   opened "):
                assert idx > 0 and lines[idx - 1]
            if line.startswith("   http"):
                assert idx > 1 and lines[idx - 1].startswith("   opened ")

    # Content joined back equals the original lines
    assert joined == raw_report


def test_open_prs_command_chunks_followup_send() -> None:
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
            org="AOSSIE-Org",
            repos=RepoFilterConfig(mode="allow", names=["Repository-01"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured: list[Any] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    mock_gh = MagicMock()
    fake_prs = [
        _pr(
            repo=f"Repository-{i:02d}",
            number=100 + i,
            author="alice",
            title=f"Fix issue with data validation and synchronization pipeline part {i}",
            created_at=f"2026-07-{(i % 28) + 1:02d}T10:14:00Z",
            html_url=f"https://github.com/AOSSIE-Org/Repository-{i:02d}/pull/{100 + i}",
        )
        for i in range(1, 21)
    ]
    mock_gh.list_open_pull_requests_for_author.return_value = fake_prs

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
    cmd = next(c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "open-prs")

    mock_interaction = MagicMock()
    mock_interaction.response.defer = AsyncMock()
    mock_interaction.followup.send = AsyncMock()

    mock_contributor = MagicMock()
    mock_contributor.id = 12345
    mock_contributor.mention = "<@12345>"

    with patch("ghdcbot.bot.resolve_discord_to_github", return_value="alice"):
        asyncio.run(cmd.callback(mock_interaction, mock_contributor))

    mock_interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    assert mock_interaction.followup.send.call_count > 1
    for call in mock_interaction.followup.send.call_args_list:
        sent_text = call.args[0]
        assert len(sent_text) <= 1900
        assert call.kwargs == {"ephemeral": True, "suppress_embeds": True}

    # Short report (3 PRs) still sends exactly one message
    mock_gh.list_open_pull_requests_for_author.return_value = fake_prs[:3]
    mock_interaction.followup.send.reset_mock()
    with patch("ghdcbot.bot.resolve_discord_to_github", return_value="alice"):
        asyncio.run(cmd.callback(mock_interaction, mock_contributor))

    mock_interaction.followup.send.assert_called_once()
    assert mock_interaction.followup.send.call_args.kwargs == {
        "ephemeral": True,
        "suppress_embeds": True,
    }

    # When contributor is None, defaults to invoking user (Issue #214)
    contributor_param = next(p for p in cmd.parameters if p.name == "contributor")
    assert contributor_param.required is False

    mock_interaction.user.id = 99999
    mock_interaction.user.mention = "<@99999>"
    mock_interaction.followup.send.reset_mock()
    with patch("ghdcbot.bot.resolve_discord_to_github", return_value="alice") as mock_resolve:
        asyncio.run(cmd.callback(mock_interaction, None))

    assert mock_resolve.call_args[0][1] == "99999"
    mock_interaction.followup.send.assert_called_once()
    assert "<@99999>" in mock_interaction.followup.send.call_args.args[0]

    # When invoking user is not verified, error message directs to the invoker
    mock_interaction.followup.send.reset_mock()
    with patch("ghdcbot.bot.resolve_discord_to_github", return_value=None) as mock_resolve_unverified:
        asyncio.run(cmd.callback(mock_interaction, None))
    assert mock_resolve_unverified.call_args[0][1] == "99999"
    mock_interaction.followup.send.assert_called_once()
    assert "<@99999>" in mock_interaction.followup.send.call_args.args[0]
    assert "has not verified their GitHub identity" in mock_interaction.followup.send.call_args.args[0]


def test_format_open_prs_messages_short_report_single_message() -> None:
    prs = [
        _pr(
            repo=f"repo-{i}",
            number=i,
            author="alice",
            title=f"Short PR title {i}",
            created_at=f"2026-07-0{i}T10:00:00Z",
        )
        for i in range(1, 4)
    ]
    expected_report = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
    )
    chunks = format_open_prs_messages(
        contributor_mention="<@123>",
        github_user="alice",
        prs=prs,
        org="AOSSIE-Org",
    )
    assert len(chunks) == 1
    assert chunks[0] == expected_report


def test_chunk_open_prs_report_exact_limit_and_over() -> None:
    from ghdcbot.engine.open_prs import chunk_open_prs_report

    # Exactly at limit (1,900 chars) -> 1 chunk
    line1 = "A" * 1000
    line2 = "B" * 899
    text_exact = f"{line1}\n{line2}"
    assert len(text_exact) == 1900

    chunks_exact = chunk_open_prs_report(text_exact, max_chars=1900)
    assert len(chunks_exact) == 1
    assert chunks_exact[0] == text_exact

    # Exactly one character over limit (1,901 chars) -> 2 chunks
    line2_over = "B" * 900
    text_over = f"{line1}\n{line2_over}"
    assert len(text_over) == 1901

    chunks_over = chunk_open_prs_report(text_over, max_chars=1900)
    assert len(chunks_over) == 2
    assert all(len(c) <= 1900 for c in chunks_over)
    assert "\n".join(chunks_over) == text_over


def test_format_open_prs_messages_empty_list_unchanged() -> None:
    expected_report = format_open_prs_report(
        contributor_mention="<@123>",
        github_user="alice",
        prs=[],
        org="AOSSIE-Org",
    )
    chunks = format_open_prs_messages(
        contributor_mention="<@123>",
        github_user="alice",
        prs=[],
        org="AOSSIE-Org",
    )
    assert len(chunks) == 1
    assert chunks[0] == expected_report
    assert "No open PRs found in configured repos." in chunks[0]


def test_open_prs_repo_filter_and_formatting() -> None:
    open_prs = [
        {
            "repo": "RepoA",
            "number": 10,
            "author": "alice",
            "title": "First PR",
            "created_at": "2026-01-02T10:00:00Z",
        },
        {
            "repo": "RepoB",
            "number": 20,
            "author": "alice",
            "title": "Second PR",
            "created_at": "2026-01-03T10:00:00Z",
        },
    ]

    filtered = list_open_prs_for_author(open_prs, "alice", repo="repoa")
    assert [pr["number"] for pr in filtered] == [10]

    chunks = format_open_prs_messages(
        contributor_mention="<@123>",
        github_user="alice",
        prs=filtered,
        org="AOSSIE-Org",
        repo="RepoA",
    )
    assert len(chunks) == 1
    assert "Open PRs for <@123> (GitHub: alice) in `RepoA`" in chunks[0]
    assert "**RepoA**#10" in chunks[0]
    assert "**RepoB**#20" not in chunks[0]

    empty_chunks = format_open_prs_messages(
        contributor_mention="<@123>",
        github_user="alice",
        prs=[],
        org="AOSSIE-Org",
        repo="RepoC",
    )
    assert len(empty_chunks) == 1
    assert "No open PRs found in `RepoC`." in empty_chunks[0]


def test_open_prs_command_passes_repo_scope_and_falls_back_for_legacy_adapter(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import discord

    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import IdentityMapping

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
    mock_gh.list_open_pull_requests_for_author.return_value = [
        {
            "repo": "RepoA",
            "number": 10,
            "author": "alice",
            "title": "Scoped PR",
            "created_at": "2026-01-02T10:00:00Z",
        }
    ]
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
            repos=SimpleNamespace(mode="allow", names=["RepoA", "RepoB"]),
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
    monkeypatch.setattr("ghdcbot.bot.app_commands.CommandTree", _capture_tree)

    run_bot("dummy.yaml")
    open_prs_cmd = commands_by_name["open-prs"]

    mock_interaction = MagicMock(spec=discord.Interaction)
    mock_interaction.user = MagicMock(id=999, mention="<@999>")

    async def _defer(**kwargs):
        return None

    sent_messages: list[str] = []

    async def _send(msg, **kwargs):
        sent_messages.append(msg)

    mock_interaction.response.defer = MagicMock(side_effect=_defer)
    mock_interaction.followup.send = MagicMock(side_effect=_send)

    # Modern adapter receives repo="RepoA" before Search pagination
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="RepoA"))
    mock_gh.list_open_pull_requests_for_author.assert_called_once_with("alice", repo="RepoA")
    assert len(sent_messages) == 1
    assert "**RepoA**#10" in sent_messages[0]

    # Legacy adapter without repo= falls back and filters locally
    sent_messages.clear()

    def _legacy_list(github_user: str):
        return [
            {
                "repo": "RepoA",
                "number": 10,
                "author": "alice",
                "title": "Scoped PR",
                "created_at": "2026-01-02T10:00:00Z",
            },
            {
                "repo": "RepoB",
                "number": 20,
                "author": "alice",
                "title": "Other PR",
                "created_at": "2026-01-03T10:00:00Z",
            },
        ]

    mock_gh.list_open_pull_requests_for_author = _legacy_list
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="RepoA"))
    assert len(sent_messages) == 1
    assert "**RepoA**#10" in sent_messages[0]
    assert "**RepoB**#20" not in sent_messages[0]

    # Scope-capable adapter raising TypeError internally does not retry unscoped
    sent_messages.clear()

    def _broken_scoped(github_user: str, *, repo: str | None = None):
        raise TypeError("internal adapter failure")

    broken_mock = MagicMock(side_effect=_broken_scoped)
    mock_gh.list_open_pull_requests_for_author = broken_mock
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="RepoA"))
    broken_mock.assert_called_once_with("alice", repo="RepoA")
    assert sent_messages == ["❌ Error fetching open PRs. Please try again later."]

    # Incomplete search result (empty or partial) prompts user to retry
    from ghdcbot.adapters.github.rest import ReviewRequestList

    sent_messages.clear()

    def _incomplete_empty(github_user: str, *, repo: str | None = None):
        return ReviewRequestList([], incomplete=True)

    mock_gh.list_open_pull_requests_for_author = _incomplete_empty
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="RepoA"))
    assert sent_messages == ["⚠️ GitHub search did not complete; please try again in a moment."]

    sent_messages.clear()

    def _incomplete_partial(github_user: str, *, repo: str | None = None):
        return ReviewRequestList(
            [
                {
                    "repo": "RepoA",
                    "number": 10,
                    "author": "alice",
                    "title": "Partial PR",
                    "created_at": "2026-01-02T10:00:00Z",
                }
            ],
            incomplete=True,
        )

    mock_gh.list_open_pull_requests_for_author = _incomplete_partial
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="RepoA"))
    assert sent_messages == ["⚠️ GitHub search did not complete; please try again in a moment."]

    # Invalid repository name (e.g. owner/repo) and overly long names are rejected/bounded before calling the adapter
    sent_messages.clear()
    invalid_guard = MagicMock()
    mock_gh.list_open_pull_requests_for_author = invalid_guard
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="AOSSIE-Org/RepoA"))
    invalid_guard.assert_not_called()
    assert len(sent_messages) == 1
    assert "without the owner prefix" in sent_messages[0]

    sent_messages.clear()
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="*" * 2000))
    invalid_guard.assert_not_called()
    assert len(sent_messages) == 1
    assert len(sent_messages[0]) <= 2000

    # Disallowed long repo name is bounded in the configuration rejection message
    sent_messages.clear()
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="a" * 2000))
    invalid_guard.assert_not_called()
    assert len(sent_messages) == 1
    assert "not allowed by Gitcord configuration" in sent_messages[0]
    assert len(sent_messages[0]) <= 2000

    # HTTP 422 invalid_repo result directs user to check the repository name instead of retrying
    sent_messages.clear()

    def _invalid_repo_result(github_user: str, *, repo: str | None = None):
        return ReviewRequestList([], invalid_repo=True)

    mock_gh.list_open_pull_requests_for_author = _invalid_repo_result
    asyncio.run(open_prs_cmd.callback(mock_interaction, repo="RepoB"))
    assert len(sent_messages) == 1
    assert "RepoB" in sent_messages[0]
    assert "exists and is accessible" in sent_messages[0]
