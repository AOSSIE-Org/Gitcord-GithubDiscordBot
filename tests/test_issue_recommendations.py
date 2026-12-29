from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot.bot import run_bot
from ghdcbot.config.models import BotConfig
from ghdcbot.engine.issue_recommendations import parse_skills, rank_issues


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


@pytest.fixture
def command():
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
    return cmd.callback, adapter.list_repo_open_issues, interaction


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
