"""Review requests are planned only for PRs known to need a reviewer."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.rest import ReviewList
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import (
    AssignmentConfig,
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    IdentityMapping,
    RuntimeConfig,
)
from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy, needs_reviewer
from ghdcbot.engine.orchestrator import Orchestrator


def _pr(number, **extra):
    return {"repo": "r", "number": number, "author": "dev", **extra}


def _review(login, kind="User", state="APPROVED"):
    return {"user": {"login": login, "type": kind}, "state": state}


def _needs(pr, reviews):
    return needs_reviewer(pr, lambda *args: reviews, "org")


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ([], True),
        ([_review("amy")], False),
        ([_review("amy", state="PENDING")], True),
        ([_review("DEV")], True),
        ([_review("ci", "Bot")], True),
        ([{"user": {"login": "coderabbitai[bot]"}}], True),
        (None, False),
        (ReviewList(incomplete=True), False),
    ],
)
def test_review_history(reviews, expected):
    assert _needs(_pr(1), reviews) is expected


def test_requested_reviewers_or_teams_are_enough():
    assert not _needs(_pr(1, requested_reviewers=["amy"]), [])
    assert not _needs(_pr(1, requested_teams=["core"]), [])
    assert not _needs(_pr(1, has_requested_teams=True), [])


def test_no_review_reader_fails_closed():
    assert not needs_reviewer(_pr(1), None, "org")


@pytest.mark.parametrize("workload_aware", [False, True])
def test_planner_skips_handled_prs_and_the_author(workload_aware):
    strategy = RoleBasedAssignmentStrategy(
        {"Maintainer": ["alice", "bob"]}, [], ["Maintainer"], workload_aware=workload_aware
    )

    plans = strategy.plan_review_requests(
        [_pr(1), _pr(2, author="Alice")], [], still_needed=lambda pr: pr["number"] != 1
    )

    assert [(plan.pr_number, plan.reviewer) for plan in plans] == [(2, "bob")]


@pytest.mark.parametrize("workload_aware", [False, True])
def test_outstanding_bot_request_blocks_both_planners(workload_aware):
    strategy = RoleBasedAssignmentStrategy(
        {"Maintainer": ["alice"]}, [], ["Maintainer"], workload_aware=workload_aware
    )

    plans = strategy.plan_review_requests(
        [_pr(1, requested_reviewers=["copilot[bot]"])],
        [],
        still_needed=lambda pr: _needs(pr, []),
    )

    assert plans == []


@pytest.mark.parametrize(
    ("member_roles", "expected_calls"),
    [({}, 0), ({"1": ["Maintainer"]}, 1)],
)
def test_reviews_are_fetched_only_when_someone_is_eligible(tmp_path, member_roles, expected_calls):
    reader = MagicMock()
    reader.list_contributions.return_value = []
    reader.list_open_issues.return_value = []
    reader.list_open_pull_requests.return_value = [_pr(1)]
    reader.get_pull_request_reviews.return_value = []
    reader.peek_repos_for_sync.return_value = 1
    reader.sync_repos_processed = 1
    reader.sync_request_count = 0
    reader.sync_incomplete_repos = frozenset()
    config = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            data_dir=str(tmp_path),
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(org="org", token="t", api_base="https://api.github.com"),
        discord=DiscordConfig(guild_id="1", token="t"),
        assignments=AssignmentConfig(issue_assignees=[], review_roles=["Maintainer"]),
        identity_mappings=[IdentityMapping(github_user="amy", discord_user_id="1")],
    )
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    orchestrator = Orchestrator(
        github_reader=reader,
        github_writer=reader,
        discord_reader=SimpleNamespace(list_member_roles=lambda: member_roles),
        discord_writer=MagicMock(),
        storage=storage,
        config=config,
    )

    orchestrator.run_once()

    assert reader.get_pull_request_reviews.call_count == expected_calls
