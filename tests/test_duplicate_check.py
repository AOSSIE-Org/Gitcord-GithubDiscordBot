"""Tests for the read-only /duplicate detection engine and adapter helper."""

from __future__ import annotations

from unittest.mock import MagicMock

from ghdcbot.adapters.github.rest import GitHubPaginationError, GitHubRestAdapter
from ghdcbot.engine.duplicate_check import (
    clamp_duplicate_limit,
    extract_referenced_issue_numbers,
    find_duplicates,
    format_duplicate_results,
    has_duplicate_label,
    is_pull_request,
    score_duplicate_candidate,
)


def _pr(
    number: int,
    title: str,
    body: str = "",
    *,
    labels: list | None = None,
    state: str = "open",
) -> dict:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "html_url": f"https://github.com/AOSSIE-Org/Gitcord/pull/{number}",
        "pull_request": {"url": f"https://api.github.com/repos/AOSSIE-Org/Gitcord/pulls/{number}"},
        "labels": labels or [],
    }


def _issue(
    number: int,
    title: str,
    body: str = "",
    *,
    labels: list | None = None,
    state: str = "open",
) -> dict:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "html_url": f"https://github.com/AOSSIE-Org/Gitcord/issues/{number}",
        "labels": labels or [],
    }


def test_extract_referenced_issue_numbers_closing_keywords_only() -> None:
    text = (
        "Fixes #12, closes `#34`, Resolved: #56. "
        "Fixes aossie-org/gitcord#78, "
        "closes https://github.com/AOSSIE-Org/Gitcord/issues/90. "
        "Fixes other-org/other-repo#99. See also #101 for context."
    )
    assert extract_referenced_issue_numbers(
        text, owner="AOSSIE-Org", repo="Gitcord"
    ) == frozenset({12, 34, 56, 78, 90})
    assert extract_referenced_issue_numbers(None) == frozenset()
    assert extract_referenced_issue_numbers("") == frozenset()
    oversized = "Fixes #" + "9" * 4301 + " and closes #42"
    assert extract_referenced_issue_numbers(oversized) == frozenset({42})


def test_find_duplicates_preserves_unicode_titles() -> None:
    target = _pr(10, "修复登录错误", "")
    candidate = _pr(11, "修复登录错误", "")
    matches = find_duplicates(target, [target, candidate])
    assert len(matches) == 1
    assert matches[0].number == 11
    assert matches[0].score == 1.0


def test_format_duplicate_results_escapes_trailing_backslash() -> None:
    target = _pr(10, r"Fix Windows path C:\\")
    match = score_duplicate_candidate(target, _pr(11, r"Fix Windows path C:\\"))
    messages = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=[match],
    )
    text = "\n".join(messages)
    assert r"C:\\\\](" in text


def test_format_duplicate_results_discloses_truncated_scan() -> None:
    target = _issue(1, "Add feature")
    no_match = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=[],
        scan_truncated=True,
        scan_limit=100,
    )
    assert "older items were not scanned" in no_match[0]

    match = score_duplicate_candidate(target, _issue(2, "Add feature"))
    with_match = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=[match],
        scan_truncated=True,
        scan_limit=100,
    )
    assert "older items were not checked" in "\n".join(with_match)


def test_has_duplicate_label_handles_dicts_and_strings() -> None:
    assert has_duplicate_label({"labels": [{"name": "Duplicate"}]}) is True
    assert has_duplicate_label({"labels": ["bug", "duplicate"]}) is True
    assert has_duplicate_label({"labels": [{"name": "enhancement"}]}) is False
    assert has_duplicate_label({"labels": None}) is False
    assert has_duplicate_label({}) is False


def test_is_pull_request_detection() -> None:
    assert is_pull_request(_pr(1, "PR")) is True
    assert is_pull_request({"number": 2, "head": {"ref": "feat"}, "base": {"ref": "main"}}) is True
    assert is_pull_request({"number": 3, "html_url": "https://github.com/org/repo/pull/3"}) is True
    assert is_pull_request(_issue(4, "Issue")) is False


def test_clamp_duplicate_limit() -> None:
    assert clamp_duplicate_limit(None) == 5
    assert clamp_duplicate_limit(0) == 1
    assert clamp_duplicate_limit(50) == 20
    assert clamp_duplicate_limit(7) == 7


def test_score_pr_linked_issue_collision_boosts_score() -> None:
    target = _pr(10, "Refactor login handler", "Fixes #42")
    candidate = _pr(11, "Update auth flow completely", "Closes #42")
    match = score_duplicate_candidate(target, candidate)
    assert match.shared_issues == (42,)
    assert match.score >= 0.85


def test_score_missing_body_does_not_dilute_title_similarity() -> None:
    target = _pr(10, "Fix OAuth callback timeout", "")
    candidate = _pr(11, "Fix OAuth callback timeout", "Some long body text")
    match = score_duplicate_candidate(target, candidate)
    assert match.score == 1.0


def test_score_issue_does_not_apply_pr_linked_issue_boost() -> None:
    target = _issue(10, "Add dark mode", "Fixes #42 by updating CSS palette colors")
    candidate = _issue(11, "Completely unrelated feature", "Fixes #42 via backend migration script")
    issue_match = score_duplicate_candidate(target, candidate)
    pr_match = score_duplicate_candidate(
        _pr(10, "Add dark mode", "Fixes #42 by updating CSS palette colors"),
        _pr(11, "Completely unrelated feature", "Fixes #42 via backend migration script"),
    )
    assert issue_match.shared_issues == ()
    assert issue_match.score < 0.85
    assert pr_match.shared_issues == (42,)
    assert pr_match.score >= 0.85


def test_find_duplicates_excludes_self_dedupes_and_ranks_deterministically() -> None:
    target = _pr(100, "Fix crash on empty repo list", "Fixes #12")
    candidates = [
        target,
        _pr(101, "Fix crash on empty repo list", "Fixes #12"),
        _pr(101, "Duplicate entry in candidate list", ""),
        _pr(102, "Handle empty repo list crash", "Fixes #12", labels=[{"name": "duplicate"}]),
        _pr(103, "Fix crash when repo list is empty", ""),
        _pr(104, "Improve Docker compose documentation", "Unrelated docs update"),
    ]
    matches = find_duplicates(target, candidates, threshold=0.35, limit=5)
    numbers = [m.number for m in matches]
    assert 100 not in numbers
    assert 104 not in numbers
    assert numbers.count(101) == 1
    assert numbers[0] == 101
    assert 102 in numbers
    assert 103 in numbers


def test_find_duplicates_respects_limit() -> None:
    target = _issue(1, "Add rate limiting to slash commands")
    candidates = [_issue(i, "Add rate limiting to slash commands") for i in range(2, 12)]
    matches = find_duplicates(target, candidates, limit=3)
    assert len(matches) == 3


def test_format_duplicate_results_no_matches() -> None:
    target = _issue(7, "Add export command")
    messages = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=[],
        threshold=0.35,
    )
    assert len(messages) == 1
    assert "No likely duplicates found" in messages[0]
    assert "<https://github.com/AOSSIE-Org/Gitcord/issues/7>" in messages[0]


def test_format_duplicate_results_suppresses_embeds_and_shows_badges() -> None:
    target = _pr(10, "Fix [auth] bug", "Fixes #42", labels=[{"name": "duplicate"}])
    match = score_duplicate_candidate(
        target,
        _pr(11, "Fix [auth] bug regression", "Closes #42", labels=[{"name": "duplicate"}]),
    )
    messages = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=[match],
    )
    text = "\n".join(messages)
    assert "already labeled `duplicate`" in text
    assert "<https://github.com/AOSSIE-Org/Gitcord/pull/10>" in text
    assert "<https://github.com/AOSSIE-Org/Gitcord/pull/11>" in text
    assert "Fix (auth) bug" in text
    assert "links #42" in text
    assert "🏷️ duplicate" in text
    assert "% match" in text


def test_list_repo_open_pulls_for_duplicates_respects_limit() -> None:
    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._logger = MagicMock()
    page1 = [_pr(1, "PR 1"), _pr(2, "PR 2")]
    page2 = [_pr(3, "PR 3")]
    adapter._paginate = MagicMock(return_value=iter([page1, page2]))

    result = adapter.list_repo_open_pulls_for_duplicates("AOSSIE-Org", "Gitcord", limit=2)
    assert result is not None
    assert [p["number"] for p in result] == [1, 2]


def test_find_duplicates_ignores_invalid_candidates_and_breaks_ties_by_label() -> None:
    target = _issue(1, "Add export command")
    candidates = [
        None,
        "not-a-dict",
        {"number": True, "title": "Add export command"},
        _issue(3, "Add export command", labels=[]),
        _issue(2, "Add export command", labels=[{"name": "duplicate"}]),
    ]
    matches = find_duplicates(target, candidates, limit=5)
    assert [m.number for m in matches] == [2, 3]


def test_format_duplicate_results_chunks_and_truncates_long_lines() -> None:
    target = _pr(10, "A" * 2200)
    matches = [score_duplicate_candidate(target, _pr(i, "A" * 100)) for i in range(11, 25)]
    messages = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=matches,
    )
    assert len(messages) >= 2
    assert all(len(msg) <= 1900 for msg in messages)
    assert "…" in messages[0]


def test_format_duplicate_results_escapes_angle_brackets_in_url() -> None:
    target = _issue(7, "Test URL")
    target["html_url"] = "https://github.com/AOSSIE-Org/Gitcord/issues/7>injected"
    messages = format_duplicate_results(
        repo="Gitcord",
        org="AOSSIE-Org",
        target=target,
        matches=[],
    )
    assert "<https://github.com/AOSSIE-Org/Gitcord/issues/7%3Einjected>" in messages[0]


def test_list_repo_open_pulls_for_duplicates_edge_cases() -> None:
    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._logger = MagicMock()
    assert adapter.list_repo_open_pulls_for_duplicates("AOSSIE-Org", "Gitcord", limit=0) == []

    adapter._paginate = MagicMock(return_value=None)
    assert adapter.list_repo_open_pulls_for_duplicates("AOSSIE-Org", "Gitcord", limit=5) is None

    adapter._paginate = MagicMock(return_value=iter([["bad", None, _pr(4, "PR 4")]]))
    result = adapter.list_repo_open_pulls_for_duplicates("AOSSIE-Org", "Gitcord", limit=5)
    assert result is not None
    assert [p["number"] for p in result] == [4]


def test_list_repo_open_pulls_for_duplicates_returns_none_on_error() -> None:
    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._logger = MagicMock()
    adapter._paginate = MagicMock(side_effect=GitHubPaginationError("boom"))

    assert adapter.list_repo_open_pulls_for_duplicates("AOSSIE-Org", "Gitcord") is None


def _get_duplicate_cmd(mock_gh: MagicMock):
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
            org="AOSSIE-Org",
            repos=RepoFilterConfig(mode="allow", names=["Gitcord"]),
        ),
        discord=DiscordConfig(guild_id="123", token="fake"),
    )

    captured: list[Any] = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self: Any, client: Any) -> None:
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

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
    return next(c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "duplicate")


def _make_interaction() -> MagicMock:
    from unittest.mock import AsyncMock

    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.channel_id = 99999
    interaction.channel.name = "general"
    interaction.channel.parent_id = None
    interaction.channel.parent = None
    interaction.user.id = 456
    return interaction


def test_duplicate_cmd_pr_target_queries_prs_and_suppresses_mentions() -> None:
    import asyncio

    import discord

    mock_gh = MagicMock()
    mock_gh.get_issue.return_value = _pr(10, "Fix OAuth timeout", "Fixes #42")
    mock_gh.list_repo_open_pulls_for_duplicates.return_value = [
        _pr(10, "Fix OAuth timeout", "Fixes #42"),
        _pr(11, "Fix OAuth callback timeout", "Closes #42"),
    ]
    cmd = _get_duplicate_cmd(mock_gh)
    interaction = _make_interaction()

    asyncio.run(cmd.callback(interaction, number=10, repo="Gitcord", limit=5))

    mock_gh.list_repo_open_pulls_for_duplicates.assert_called_once_with("AOSSIE-Org", "Gitcord", 101)
    mock_gh.list_repo_open_issues.assert_not_called()
    assert mock_gh.request_deadline.call_count == 2
    interaction.followup.send.assert_called_once()
    args, kwargs = interaction.followup.send.call_args
    assert "#11" in args[0]
    assert kwargs["ephemeral"] is True
    assert kwargs["suppress_embeds"] is True
    assert kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()


def test_duplicate_cmd_issue_target_queries_issues() -> None:
    import asyncio

    mock_gh = MagicMock()
    mock_gh.get_issue.return_value = _issue(20, "Add export command")
    mock_gh.list_repo_open_issues.return_value = [
        _issue(20, "Add export command"),
        _issue(21, "Add data export command"),
    ]
    cmd = _get_duplicate_cmd(mock_gh)
    interaction = _make_interaction()

    asyncio.run(cmd.callback(interaction, number=20, repo="Gitcord", limit=5))

    mock_gh.list_repo_open_issues.assert_called_once_with("AOSSIE-Org", "Gitcord", 101)
    mock_gh.list_repo_open_pulls_for_duplicates.assert_not_called()
    assert "#21" in interaction.followup.send.call_args[0][0]


def test_duplicate_cmd_discloses_truncated_scan_and_checks_permissions() -> None:
    import asyncio
    from unittest.mock import patch

    mock_gh = MagicMock()
    mock_gh.get_issue.return_value = _pr(10, "Unique PR title", "")
    mock_gh.list_repo_open_pulls_for_duplicates.return_value = [
        _pr(i, f"Completely different item {i}", "") for i in range(100, 201)
    ]
    cmd = _get_duplicate_cmd(mock_gh)

    truncated = _make_interaction()
    asyncio.run(cmd.callback(truncated, number=10, repo="Gitcord", limit=5))
    assert "older items were not scanned" in truncated.followup.send.call_args[0][0]

    denied_pr = _make_interaction()
    with patch("ghdcbot.bot.slash_command_allowed", return_value=False):
        asyncio.run(cmd.callback(denied_pr, number=10, repo="Gitcord", limit=5))
    mock_gh.list_repo_open_pulls_for_duplicates.assert_called_once()


def test_duplicate_cmd_rejects_disallowed_repo_and_handles_missing_target() -> None:
    import asyncio

    mock_gh = MagicMock()
    mock_gh.get_issue.return_value = None
    cmd = _get_duplicate_cmd(mock_gh)

    denied = _make_interaction()
    asyncio.run(cmd.callback(denied, number=10, repo="OtherRepo", limit=5))
    mock_gh.get_issue.assert_not_called()
    assert "not allowed" in denied.followup.send.call_args[0][0]

    traversal = _make_interaction()
    asyncio.run(cmd.callback(traversal, number=10, repo="./Gitcord", limit=5))
    mock_gh.get_issue.assert_not_called()
    traversal_msg = traversal.followup.send.call_args[0][0]
    assert "not allowed" in traversal_msg or "Invalid" in traversal_msg

    missing = _make_interaction()
    asyncio.run(cmd.callback(missing, number=999, repo="Gitcord", limit=5))
    assert "could not be fetched" in missing.followup.send.call_args[0][0]
