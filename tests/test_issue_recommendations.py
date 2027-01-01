from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot.bot import run_bot
from ghdcbot.config.models import BotConfig
from ghdcbot.engine.issue_recommendations import has_recent_work_claim, parse_skills, rank_issues


def issue(number, title, **fields):
    return {"number": number, "title": title, "state": "open", **fields}


def test_distinct_skills_then_headline_then_recency():
    rows = [
        issue(5, "Docs", body="Python Python Python"),
        issue(4, "Docs", labels=[{"name": "python"}]),
        issue(3, "Python API"),
        issue(2, "SQLite", body="Python"),
        issue(1, "Other", body=None),
    ]
    terms = parse_skills(" Python, PYTHON, , SQLite ")
    assert rank_issues(rows, terms) == [
        (2, "SQLite", ["sqlite", "python"]),
        (4, "Docs", ["python"]),
        (3, "Python API", ["python"]),
        (5, "Docs", ["python"]),
    ]


def test_literal_terms_and_word_boundaries():
    rows = [issue(1, "RapidAPI and C++"), issue(2, "Machine learning")]
    assert rank_issues(rows, ["api", "c"]) == []
    assert rank_issues(rows, parse_skills("C++, machine learning")) == [
        (1, "RapidAPI and C++", ["c++"]),
        (2, "Machine learning", ["machine learning"]),
    ]


def test_skips_ineligible_items_and_limits_matches():
    rows = [
        issue(11, "API", pull_request={}),
        issue(10, "API", state="closed"),
        issue(9, "API", assignees=[{"login": "user"}]),
        issue(8, "API", assignee={"login": "user"}),
    ] + [issue(i, "API") for i in range(7, 0, -1)]
    assert [n for n, _, _ in rank_issues(rows, ["api"])] == [7, 6, 5, 4, 3]


@pytest.mark.parametrize(
    "level,label",
    [
        ("beginner", " Good First Issue "),
        ("beginner", "easy"),
        ("beginner", "beginner"),
        ("intermediate", "Medium"),
        ("intermediate", "intermediate"),
        ("advanced", "hard"),
        ("advanced", "ADVANCED"),
    ],
)
def test_level_filters_before_result_limit_and_keeps_skill_ranking(level, label):
    rows = [issue(n, "Python API", body=level) for n in range(10, 5, -1)]
    rows += [
        issue(5, "Python API", labels=[f"not {level}"]),
        issue(4, "Python", labels=[label]),
        issue(3, "Python API", labels=[{"name": label}]),
        issue(2, "Other", labels=[label]),
    ]
    terms = ["python", "api"]
    assert [n for n, _, _ in rank_issues(rows, terms)] == [10, 9, 8, 7, 6]
    assert [n for n, _, _ in rank_issues(rows, terms, level=level)] == [3, 4]


@pytest.fixture
def registered_command():
    cfg = BotConfig(
        runtime=dict(
            data_dir="./data", github_adapter="gh", discord_adapter="dc", storage_adapter="db"
        ),
        github=dict(org="example", repos=dict(mode="allow", names=["sample"])),
        discord=dict(guild_id="123", token="fake"),
    )
    adapter = MagicMock()
    tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", return_value=adapter),
        patch("ghdcbot.bot.GitHubIdentityReader"),
        patch("discord.app_commands.CommandTree", return_value=tree),
        patch("discord.Client.run"),
    ):
        run_bot("dummy.yaml")
    cmd = tree.get_command("recommend-issues", guild=discord.Object(id=123))
    interaction = MagicMock(channel=None)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return cmd, adapter, interaction


@pytest.fixture
def command(registered_command):
    cmd, adapter, interaction = registered_command
    return cmd.callback, adapter.list_repo_open_issues, interaction


def test_level_choices_are_optional(registered_command):
    cmd, _, _ = registered_command
    option = cmd.get_parameter("level")
    assert not option.required
    assert [choice.value for choice in option.choices] == ["beginner", "intermediate", "advanced"]


@pytest.mark.asyncio
async def test_optional_level_filters_private_reply(command):
    callback, fetch, interaction = command
    fetch.return_value = [
        issue(1, "API", labels=["good first issue"]),
        issue(2, "API", labels=["hard"]),
    ]
    await callback(interaction, "API", "sample", level="advanced")
    fetch.assert_called_once_with("example", "sample", 50, unassigned=True)
    sent = interaction.followup.send.await_args
    assert sent.kwargs["ephemeral"]
    assert "advanced" in sent.args[0]
    assert "[#2]" in sent.args[0] and "[#1]" not in sent.args[0]


@pytest.mark.asyncio
async def test_level_no_matches_suggests_unfiltered_search(command):
    callback, fetch, interaction = command
    fetch.return_value = [issue(1, "API")]
    await callback(interaction, "API", level="intermediate")
    assert "omitting `level`" in interaction.followup.send.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("skills,repo", [(",,,", None), ("a,b,c,d,e,f", None), ("API", "other")])
async def test_invalid_query_does_not_fetch(command, skills, repo):
    callback, fetch, interaction = command
    await callback(interaction, skills, repo)
    fetch.assert_not_called()
    interaction.followup.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_private_recommendation_with_reason(command):
    callback, fetch, interaction = command
    fetch.return_value = [issue(7, "**API** @everyone")]
    await callback(interaction, "API")
    fetch.assert_called_once_with("example", "sample", 50, unassigned=True)
    sent = interaction.followup.send.await_args
    assert "https://github.com/example/sample/issues/7" in sent.args[0]
    assert "Matched api" in sent.args[0]
    assert "**API**" not in sent.args[0]
    assert sent.kwargs["ephemeral"]
    assert not sent.kwargs["allowed_mentions"].everyone


@pytest.mark.asyncio
@pytest.mark.parametrize("items,expected", [(None, "Error fetching"), ([], "No matching")])
async def test_fetch_failure_distinct_from_no_matches(command, items, expected):
    callback, fetch, interaction = command
    fetch.return_value = items
    await callback(interaction, "API", "sample")
    assert expected in interaction.followup.send.await_args.args[0]


@pytest.mark.asyncio
async def test_linked_matches_are_replaced_before_display_limit(registered_command):
    cmd, adapter, interaction = registered_command
    adapter.list_repo_open_issues.return_value = [
        issue(n, "API", node_id=str(n), labels=["easy"]) for n in range(1, 8)
    ] + [issue(8, "API", node_id="8"), issue(9, "Other", node_id="9", labels=["easy"])]
    lookup = adapter.linked_open_prs
    lookup.return_value = {n: [{"number": 99}] if n == 1 else [] for n in range(1, 8)}
    await cmd.callback(interaction, "API", level="beginner")
    lookup.assert_called_once_with("example", "sample", [str(n) for n in range(1, 8)])
    message = interaction.followup.send.await_args.args[0]
    assert "[#1]" not in message and "[#7]" not in message
    assert "[#6]" in message and message.count("Matched api") == 5
    assert "could not be checked" not in message


@pytest.mark.asyncio
async def test_all_linked_is_distinct_from_no_skill_matches(registered_command):
    cmd, adapter, interaction = registered_command
    adapter.list_repo_open_issues.return_value = [issue(1, "API", node_id="A")]
    adapter.linked_open_prs.return_value = {1: [{"number": 9}]}
    await cmd.callback(interaction, "API")
    assert "have linked open PRs" in interaction.followup.send.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [None, {}, {1: []}, RuntimeError("offline")])
async def test_incomplete_pr_lookup_preserves_results_with_warning(registered_command, response):
    cmd, adapter, interaction = registered_command
    adapter.list_repo_open_issues.return_value = [
        issue(1, "API", node_id="A"), issue(2, "API", node_id="B")
    ]
    lookup = adapter.linked_open_prs
    if isinstance(response, Exception):
        lookup.side_effect = response
    else:
        lookup.return_value = response
    await cmd.callback(interaction, "API")
    message = interaction.followup.send.await_args.args[0]
    assert "[#1]" in message and "[#2]" in message
    assert "could not be checked" in message


def _comment(body, when, login="alice", kind="User"):
    return {
        "author": {"login": login, "__typename": kind},
        "body": body,
        "createdAt": when.isoformat(),
    }


@pytest.mark.parametrize(
    "body,expected",
    [
        ("I'm working on this.", True),
        ("I’m currently working on it!", True),
        ("I will work on this issue", True),
        ("I'll submit a PR shortly.", True),
        ("Can I take this issue?", False),
        ("I am interested in this.", False),
        ("> I'm working on this", False),
        ("I'm working on this if no one else is.", False),
        ("I'm not working on this", False),
    ],
)
def test_work_claim_requires_a_direct_statement(body, expected):
    now = datetime.now(UTC)
    assert has_recent_work_claim([_comment(body, now)], now) is expected


def test_claim_time_window_and_author():
    now = datetime.now(UTC)
    body = "I'm working on this"
    assert has_recent_work_claim([_comment(body, now - timedelta(days=7))], now)
    assert not has_recent_work_claim(
        [
            None,
            {"author": None},
            _comment(body, now, kind="Bot"),
            _comment(body, now - timedelta(days=8), "old"),
            _comment(body, now + timedelta(hours=1), "future"),
            _comment(body, now.replace(tzinfo=None), "naive"),
            {**_comment(body, now, "bad"), "createdAt": "bad"},
        ],
        now,
    )


def test_newer_comment_supersedes_same_author_only():
    now = datetime.now(UTC)
    claim = _comment("I'm working on this", now - timedelta(hours=1))
    assert not has_recent_work_claim([claim, _comment("Stepping back", now, "ALICE")], now)
    assert has_recent_work_claim([claim, _comment("Thanks", now, "bob")], now)


@pytest.mark.asyncio
async def test_comment_hint_keeps_rank_and_limits_lookup(registered_command):
    cmd, adapter, interaction = registered_command
    adapter.list_repo_open_issues.return_value = [
        issue(n, "API", node_id=str(n), comments=1) for n in range(1, 9)
    ]
    adapter.linked_open_prs.return_value = {1: [{"number": 12}]}
    adapter.recent_issue_comments.return_value = {
        2: [_comment("I'm working on this.", datetime.now(UTC), "private-login")]
    }
    await cmd.callback(interaction, "API")
    adapter.recent_issue_comments.assert_called_once_with(
        "example", "sample", ["2", "3", "4", "5", "6"]
    )
    message = interaction.followup.send.await_args.args[0]
    assert message.index("[#2]") < message.index("Possible work") < message.index("[#3]")
    assert "private-login" not in message and "I'm working" not in message
    assert len(message) <= 1900


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1])
async def test_missing_comments_preserve_results(registered_command, count):
    cmd, adapter, interaction = registered_command
    adapter.list_repo_open_issues.return_value = [issue(1, "API", node_id="A", comments=count)]
    adapter.recent_issue_comments.side_effect = RuntimeError("offline")
    await cmd.callback(interaction, "API")
    assert adapter.recent_issue_comments.call_count == count
    message = interaction.followup.send.await_args.args[0]
    assert "[#1]" in message and "Possible work" not in message
