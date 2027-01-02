import logging
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from ghdcbot.adapters.discord.writer import DiscordPlanWriter
from ghdcbot.adapters.github.writer import GitHubPlanWriter
from ghdcbot.core.models import GitHubAssignmentPlan
from ghdcbot.core.modes import MutationPolicy, RunMode


class _FailingClient:
    def request(self, *_args, **_kwargs):
        raise AssertionError("HTTP call should not occur with empty plans")

    def post(self, *_args, **_kwargs):
        raise AssertionError("HTTP call should not occur with empty plans")


def _active_policy() -> MutationPolicy:
    return MutationPolicy(
        mode=RunMode.ACTIVE,
        github_write_allowed=True,
        discord_write_allowed=True,
    )


def _make_plan(action: str, assignee: str = "octocat") -> GitHubAssignmentPlan:
    return GitHubAssignmentPlan(
        repo="repo",
        target_number=42,
        target_type="issue" if action == "assign" else "pull_request",
        assignee=assignee,
        action=action,
        reason="test",
        source={"author": "someone_else"} if action == "request_review" else {},
    )


def _run_plan_with_response(
    caplog: pytest.LogCaptureFixture,
    plan: GitHubAssignmentPlan,
    response: httpx.Response,
) -> list[logging.LogRecord]:
    writer = GitHubPlanWriter(token="t", org="o", api_base="https://api.github.com")
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.return_value = response
    writer._client = mock_client

    with caplog.at_level(logging.INFO, logger="GitHubPlanWriter"):
        writer.apply_plans([plan], _active_policy())

    return [r for r in caplog.records if r.name == "GitHubPlanWriter"]


def _json_response(payload: Any, status_code: int = 201) -> httpx.Response:
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    response.json.return_value = payload
    return response


def test_writers_noop_on_empty_plans() -> None:
    policy = _active_policy()

    discord_writer = DiscordPlanWriter(token="t", guild_id="1")
    discord_writer._client = _FailingClient()
    github_writer = GitHubPlanWriter(token="t", org="o", api_base="https://api.github.com")
    github_writer._client = _FailingClient()

    discord_writer.apply_plans([], policy)
    github_writer.apply_plans([], policy)


@pytest.mark.parametrize(
    ("action", "response_key"),
    [
        ("assign", "assignees"),
        ("request_review", "requested_reviewers"),
    ],
)
def test_apply_plan_success_matching_login(
    caplog: pytest.LogCaptureFixture, action: str, response_key: str
) -> None:
    plan = _make_plan(action, assignee="octocat")
    records = _run_plan_with_response(caplog, plan, _json_response({response_key: [{"login": "octocat"}]}))
    assert len(records) == 1
    assert records[0].result == "applied"


@pytest.mark.parametrize(
    ("action", "response_key"),
    [
        ("assign", "assignees"),
        ("request_review", "requested_reviewers"),
    ],
)
def test_apply_plan_success_case_insensitive_login(
    caplog: pytest.LogCaptureFixture, action: str, response_key: str
) -> None:
    plan = _make_plan(action, assignee="OctoCat")
    records = _run_plan_with_response(caplog, plan, _json_response({response_key: [{"login": "octocat"}]}))
    assert len(records) == 1
    assert records[0].result == "applied"


@pytest.mark.parametrize(
    ("action", "response_key"),
    [
        ("assign", "assignees"),
        ("request_review", "requested_reviewers"),
    ],
)
@pytest.mark.parametrize(
    ("body_kind", "expected_result"),
    [
        ("empty_list", "failed (ignored by github)"),
        ("other_user_only", "failed (ignored by github)"),
        ("missing_key", "failed (unverified response)"),
        ("non_list_field", "failed (unverified response)"),
        ("invalid_entry_non_dict", "failed (unverified response)"),
        ("invalid_entry_missing_login", "failed (unverified response)"),
        ("invalid_entry_empty_login", "failed (unverified response)"),
        ("invalid_entry_non_string_login", "failed (unverified response)"),
        ("non_dict_response", "failed (unverified response)"),
        ("none_response", "failed (unverified response)"),
    ],
)
def test_apply_plan_rejects_unconfirmed_or_invalid_response(
    caplog: pytest.LogCaptureFixture,
    action: str,
    response_key: str,
    body_kind: str,
    expected_result: str,
) -> None:
    bodies: dict[str, Any] = {
        "empty_list": {response_key: []},
        "other_user_only": {response_key: [{"login": "someone_else"}]},
        "missing_key": {},
        "non_list_field": {response_key: "octocat"},
        "invalid_entry_non_dict": {response_key: ["octocat"]},
        "invalid_entry_missing_login": {response_key: [{}]},
        "invalid_entry_empty_login": {response_key: [{"login": ""}]},
        "invalid_entry_non_string_login": {response_key: [{"login": 123}]},
        "non_dict_response": ["not-a-dict"],
        "none_response": None,
    }
    plan = _make_plan(action, assignee="octocat")
    records = _run_plan_with_response(caplog, plan, _json_response(bodies[body_kind]))
    assert len(records) == 1
    assert records[0].result == expected_result


@pytest.mark.parametrize("action", ["assign", "request_review"])
def test_apply_plan_malformed_json(
    caplog: pytest.LogCaptureFixture, action: str
) -> None:
    response = MagicMock(spec=httpx.Response)
    response.status_code = 201
    response.json.side_effect = ValueError("Invalid JSON")

    plan = _make_plan(action, assignee="octocat")
    records = _run_plan_with_response(caplog, plan, response)
    assert len(records) == 1
    assert records[0].result == "failed (unverified response)"


@pytest.mark.parametrize(
    ("action", "response_key", "payload_key"),
    [
        ("assign", "assignees", "assignees"),
        ("request_review", "requested_reviewers", "reviewers"),
    ],
)
def test_apply_plans_strips_assignee_dedupes_case_and_whitespace(
    caplog: pytest.LogCaptureFixture,
    action: str,
    response_key: str,
    payload_key: str,
) -> None:
    writer = GitHubPlanWriter(token="t", org="o", api_base="https://api.github.com")
    mock_client = MagicMock(spec=httpx.Client)
    mock_client.post.return_value = _json_response({response_key: [{"login": "octocat"}]})
    writer._client = mock_client

    plans = [
        GitHubAssignmentPlan(
            repo="  repo  ",
            target_number=42,
            target_type="issue" if action == "assign" else "pull_request",
            assignee="  OctoCat  ",
            action=action,
            reason="test",
            source={"author": "someone_else"} if action == "request_review" else {},
        ),
        GitHubAssignmentPlan(
            repo="Repo",
            target_number=42,
            target_type="issue" if action == "assign" else "pull_request",
            assignee="octocat",
            action=action,
            reason="dup",
            source={"author": "someone_else"} if action == "request_review" else {},
        ),
        _make_plan(action, assignee="   "),
        GitHubAssignmentPlan(
            repo="   ",
            target_number=42,
            target_type="issue" if action == "assign" else "pull_request",
            assignee="octocat",
            action=action,
            reason="blank repo",
            source={"author": "someone_else"} if action == "request_review" else {},
        ),
    ]

    with caplog.at_level(logging.INFO, logger="GitHubPlanWriter"):
        writer.apply_plans(plans, _active_policy())

    expected_path = (
        "/repos/o/repo/issues/42/assignees"
        if action == "assign"
        else "/repos/o/repo/pulls/42/requested_reviewers"
    )
    assert mock_client.post.call_count == 1
    assert mock_client.post.call_args.args == (expected_path,)
    assert mock_client.post.call_args.kwargs["json"] == {payload_key: ["OctoCat"]}
    results = [r.result for r in caplog.records if r.name == "GitHubPlanWriter"]
    assert results == [
        "applied",
        "skipped (duplicate)",
        "skipped (empty assignee)",
        "skipped (empty repo)",
    ]


def test_apply_plan_direct_empty_assignee_or_repo_skips_http(
    caplog: pytest.LogCaptureFixture,
) -> None:
    writer = GitHubPlanWriter(token="t", org="o", api_base="https://api.github.com")
    mock_client = MagicMock(spec=httpx.Client)
    writer._client = mock_client

    with caplog.at_level(logging.INFO, logger="GitHubPlanWriter"):
        writer._apply_plan(_make_plan("assign", assignee="   "))
        writer._apply_plan(
            GitHubAssignmentPlan(
                repo="   ",
                target_number=42,
                target_type="issue",
                assignee="octocat",
                action="assign",
                reason="blank repo",
                source={},
            )
        )

    mock_client.post.assert_not_called()
    results = [r.result for r in caplog.records if r.name == "GitHubPlanWriter"]
    assert results == ["skipped (empty assignee)", "skipped (empty repo)"]
