"""Tests for GitHub PR lifecycle ingestion (Week 5)."""

from __future__ import annotations

import pytest

import logging
from datetime import datetime, timezone

import httpx

from ghdcbot.adapters.github.rest import (
    GitHubRestAdapter,
    _should_emit_pr_closed_for_timeline_close,
)


class _MockClient:
    def __init__(self, routes: dict[str, object]) -> None:
        self._routes = routes

    def request(
        self, method: str, path: str, params: dict | None = None, **kwargs: object
    ) -> httpx.Response:
        data = self._routes.get(path, [])
        headers = {"X-RateLimit-Remaining": "10"}
        return httpx.Response(200, json=data, headers=headers)


def _adapter_with_repo(
    monkeypatch, pulls: list[dict], timelines: dict[int, list[dict]] | None = None
) -> GitHubRestAdapter:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    routes: dict[str, object] = {
        "/repos/owner/repo/issues": [],
        "/repos/owner/repo/pulls": pulls,
    }
    for pr in pulls:
        number = pr["number"]
        routes[f"/repos/owner/repo/pulls/{number}/reviews"] = []
        routes[f"/repos/owner/repo/pulls/{number}/comments"] = []
        routes[f"/repos/owner/repo/issues/{number}/comments"] = []
        # List-PRs omits merged_by; GET single PR includes it (unless explicitly null).
        detail = dict(pr)
        if pr.get("merged_at") and "merged_by" not in pr:
            detail["merged_by"] = {"login": "detail-merger"}
        routes[f"/repos/owner/repo/pulls/{number}"] = detail
        closed_at = pr.get("closed_at")
        merged_at = pr.get("merged_at")
        timeline: list[dict] = []
        if closed_at and not merged_at:
            timeline.append({"event": "closed", "created_at": closed_at})
        if merged_at:
            timeline.append({"event": "merged", "created_at": merged_at})
        timeline.extend((timelines or {}).get(number, []))
        routes[f"/repos/owner/repo/issues/{number}/timeline"] = timeline
    adapter._client = _MockClient(routes)  # type: ignore[arg-type]
    return adapter


def test_pr_merged_fetches_merged_by_from_single_pr(monkeypatch) -> None:
    """List-PRs leaves merged_by null; ingestion must GET /pulls/{n} for the merger."""
    adapter = _adapter_with_repo(
        monkeypatch,
        [
            {
                "number": 214,
                "state": "closed",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-09T00:00:00Z",
                "closed_at": "2024-01-09T00:00:00Z",
                "merged_at": "2024-01-09T00:00:00Z",
                "title": "feat: org filter",
                "html_url": "https://github.com/owner/repo/pull/214",
                "user": {"login": "jikrana1"},
                # Intentionally no merged_by on list payload (GitHub list behavior).
            }
        ],
    )
    # Override detail route with the real merger (not the author).
    adapter._client._routes["/repos/owner/repo/pulls/214"] = {
        "number": 214,
        "merged_at": "2024-01-09T00:00:00Z",
        "user": {"login": "jikrana1"},
        "merged_by": {"login": "Ri1tik"},
        "base": {"ref": "main"},
    }

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    merged = [event for event in events if event.event_type == "pr_merged"]
    assert len(merged) == 1
    assert merged[0].github_user == "jikrana1"
    assert merged[0].payload.get("merged_by") == "Ri1tik"


def test_pr_closed_emitted_when_closed_without_merge(monkeypatch) -> None:
    adapter = _adapter_with_repo(
        monkeypatch,
        [
            {
                "number": 20,
                "state": "closed",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-08T00:00:00Z",
                "closed_at": "2024-01-08T00:00:00Z",
                "merged_at": None,
                "title": "Improve onboarding validation",
                "html_url": "https://github.com/owner/repo/pull/20",
                "user": {"login": "alice"},
            }
        ],
    )

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    closed = [event for event in events if event.event_type == "pr_closed"]

    assert len(closed) == 1
    assert closed[0].github_user == "alice"
    assert closed[0].payload["pr_number"] == 20
    assert closed[0].payload["pr_author"] == "alice"
    assert closed[0].payload["pr_title"] == "Improve onboarding validation"
    assert closed[0].payload["repository"] == "repo"
    assert closed[0].payload["html_url"] == "https://github.com/owner/repo/pull/20"
    assert closed[0].payload["closed_at"] == "2024-01-08T00:00:00Z"
    assert "closed_by" not in closed[0].payload  # the timeline event names no actor


def test_pr_closed_records_who_closed_it(monkeypatch) -> None:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [{"name": "repo", "owner": {"login": "owner"}, "full_name": "owner/repo"}],
    )
    routes = {
        "/repos/owner/repo/issues": [],
        "/repos/owner/repo/pulls": [
            {
                "number": 21,
                "state": "closed",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-08T00:00:00Z",
                "closed_at": "2024-01-08T00:00:00Z",
                "merged_at": None,
                "title": "Improve onboarding validation",
                "html_url": "https://github.com/owner/repo/pull/21",
                "user": {"login": "alice"},
            }
        ],
        "/repos/owner/repo/pulls/21/reviews": [],
        "/repos/owner/repo/pulls/21/comments": [],
        "/repos/owner/repo/issues/21/timeline": [
            {"event": "closed", "created_at": "2024-01-08T00:00:00Z", "actor": {"login": "mentor"}}
        ],
        "/repos/owner/repo/issues/21/comments": [],
    }
    adapter._client = _MockClient(routes)

    events = list(adapter.list_contributions(datetime(2024, 1, 1, tzinfo=timezone.utc)))
    closed = [event for event in events if event.event_type == "pr_closed"]

    assert len(closed) == 1
    assert closed[0].payload["closed_by"] == "mentor"


def test_pr_merged_emitted_not_pr_closed_when_merged(monkeypatch) -> None:
    adapter = _adapter_with_repo(
        monkeypatch,
        [
            {
                "number": 21,
                "state": "closed",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-09T00:00:00Z",
                "closed_at": "2024-01-09T00:00:00Z",
                "merged_at": "2024-01-09T00:00:00Z",
                "title": "Ship feature",
                "html_url": "https://github.com/owner/repo/pull/21",
                "user": {"login": "bob"},
                "base": {"ref": "dev"},
            }
        ],
    )

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    merged = [event for event in events if event.event_type == "pr_merged"]
    closed = [event for event in events if event.event_type == "pr_closed"]

    assert len(merged) == 1
    assert merged[0].payload["pr_number"] == 21
    assert merged[0].payload["base_branch"] == "dev"
    assert merged[0].payload.get("merged_by") == "detail-merger"
    assert len(closed) == 0


def test_pr_closed_not_emitted_when_timeline_has_merged_and_closed(monkeypatch) -> None:
    """A merged PR emits both merged+closed timeline events (same timestamp).

    Even if the close event sorts after the merge event, pr_closed must not fire.
    """
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [{"name": "repo", "owner": {"login": "owner"}, "full_name": "owner/repo"}],
    )
    routes = {
        "/repos/owner/repo/issues": [],
        "/repos/owner/repo/pulls": [
            {
                "number": 28,
                "state": "closed",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-09T00:00:00Z",
                "closed_at": "2024-01-09T00:00:00Z",
                "merged_at": "2024-01-09T00:00:00Z",
                "title": "Week 6 work",
                "html_url": "https://github.com/owner/repo/pull/28",
                "user": {"login": "shubham5080"},
            }
        ],
        "/repos/owner/repo/pulls/28/reviews": [],
        "/repos/owner/repo/pulls/28/comments": [],
        "/repos/owner/repo/issues/28/comments": [],
        # Both events at the same timestamp, closed listed AFTER merged (the buggy order).
        "/repos/owner/repo/issues/28/timeline": [
            {"event": "merged", "created_at": "2024-01-09T00:00:00Z"},
            {"event": "closed", "created_at": "2024-01-09T00:00:00Z"},
        ],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    merged = [event for event in events if event.event_type == "pr_merged"]
    closed = [event for event in events if event.event_type == "pr_closed"]

    assert len(merged) == 1
    assert len(closed) == 0


def test_should_skip_pr_closed_when_merged_event_precedes_close_same_timestamp() -> None:
    """GitHub often orders timeline as merged then closed; skip even without merged_at."""
    timeline = [
        {"event": "merged", "created_at": "2026-07-14T05:48:06Z"},
        {"event": "closed", "created_at": "2026-07-14T05:48:06Z"},
    ]
    assert _should_emit_pr_closed_for_timeline_close(timeline, 1, None) is False


def test_pr_closed_emitted_when_closed_then_reopened_before_sync(monkeypatch) -> None:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    routes = {
        "/repos/owner/repo/issues": [],
        "/repos/owner/repo/pulls": [
            {
                "number": 22,
                "state": "open",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-10T00:00:00Z",
                "closed_at": None,
                "merged_at": None,
                "title": "Reopened PR",
                "html_url": "https://github.com/owner/repo/pull/22",
                "user": {"login": "carol"},
            }
        ],
        "/repos/owner/repo/pulls/22/reviews": [],
        "/repos/owner/repo/pulls/22/comments": [],
        "/repos/owner/repo/issues/22/comments": [],
        "/repos/owner/repo/issues/22/timeline": [
            {"event": "closed", "created_at": "2024-01-08T00:00:00Z"},
            {"event": "reopened", "created_at": "2024-01-10T00:00:00Z"},
        ],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    closed = [event for event in events if event.event_type == "pr_closed"]

    assert len(closed) == 1
    assert closed[0].github_user == "carol"
    assert closed[0].payload["pr_number"] == 22
    assert closed[0].payload["closed_at"] == "2024-01-08T00:00:00Z"


def test_issue_reopened_emitted_when_reopened(monkeypatch) -> None:
    """Test that issue_reopened event is emitted when an issue is reopened."""
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    # Mock timeline endpoint for issue reopened event
    routes = {
        "/repos/owner/repo/issues": [
            {
                "number": 30,
                "state": "open",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-10T00:00:00Z",
                "closed_at": None,
                "title": "Improve onboarding",
                "html_url": "https://github.com/owner/repo/issues/30",
                "user": {"login": "alice"},
                "assignees": [{"login": "eve"}],
            }
        ],
        "/repos/owner/repo/pulls": [],
        "/repos/owner/repo/issues/30/comments": [],
        "/repos/owner/repo/issues/30/timeline": [
            {
                "event": "assigned",
                "created_at": "2024-01-09T09:00:00Z",
                "assignee": {"login": "charlie"},
                "actor": {"login": "mentor"},
            },
            {
                "event": "reopened",
                "created_at": "2024-01-10T10:30:00Z",
                "actor": {"login": "someone"},
            }
        ],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    reopened = [event for event in events if event.event_type == "issue_reopened"]

    assert len(reopened) == 1
    assert reopened[0].github_user == "charlie"  # Assigned to charlie
    assert reopened[0].payload["issue_number"] == 30
    assert reopened[0].payload["title"] == "Improve onboarding"
    assert reopened[0].payload["assignee"] == "charlie"
    assert reopened[0].payload["reopened_at"] == "2024-01-10T10:30:00Z"
    assert reopened[0].payload["reopened_by"] == "someone"


def test_issue_reopened_emitted_for_each_active_assignee(monkeypatch) -> None:
    """Test that issue_reopened emits one event per active assignee at reopen time."""
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    routes = {
        "/repos/owner/repo/issues": [
            {
                "number": 32,
                "state": "open",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-10T00:00:00Z",
                "closed_at": None,
                "title": "Multi-assignee issue",
                "html_url": "https://github.com/owner/repo/issues/32",
                "user": {"login": "alice"},
                "assignees": [{"login": "charlie"}, {"login": "dana"}],
            }
        ],
        "/repos/owner/repo/pulls": [],
        "/repos/owner/repo/issues/32/comments": [],
        "/repos/owner/repo/issues/32/timeline": [
            {
                "event": "assigned",
                "created_at": "2024-01-09T09:00:00Z",
                "assignee": {"login": "charlie"},
                "actor": {"login": "mentor"},
            },
            {
                "event": "assigned",
                "created_at": "2024-01-09T10:00:00Z",
                "assignee": {"login": "dana"},
                "actor": {"login": "mentor"},
            },
            {
                "event": "reopened",
                "created_at": "2024-01-10T10:30:00Z",
                "actor": {"login": "someone"},
            },
        ],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    reopened = [event for event in events if event.event_type == "issue_reopened"]

    assert len(reopened) == 2
    assert {event.github_user for event in reopened} == {"charlie", "dana"}
    assert all(event.payload["issue_number"] == 32 for event in reopened)


def test_pr_reopened_emitted_when_reopened(monkeypatch) -> None:
    """Test that pr_reopened event is emitted when a PR is reopened."""
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    # Mock timeline endpoint for PR reopened event
    routes = {
        "/repos/owner/repo/issues": [],
        "/repos/owner/repo/pulls": [
            {
                "number": 40,
                "state": "open",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-11T00:00:00Z",
                "closed_at": None,
                "merged_at": None,
                "title": "Improve onboarding validation",
                "html_url": "https://github.com/owner/repo/pull/40",
                "user": {"login": "bob"},
            }
        ],
        "/repos/owner/repo/pulls/40/reviews": [],
        "/repos/owner/repo/pulls/40/comments": [],
        "/repos/owner/repo/issues/40/timeline": [
            {
                "event": "reopened",
                "created_at": "2024-01-11T11:00:00Z",
                "actor": {"login": "someone"},
            }
        ],
        "/repos/owner/repo/issues/40/comments": [],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    reopened = [event for event in events if event.event_type == "pr_reopened"]

    assert len(reopened) == 1
    assert reopened[0].github_user == "bob"  # PR author
    assert reopened[0].payload["pr_number"] == 40
    assert reopened[0].payload["title"] == "Improve onboarding validation"
    assert reopened[0].payload["pr_author"] == "bob"
    assert reopened[0].payload["reopened_at"] == "2024-01-11T11:00:00Z"
    assert reopened[0].payload["reopened_by"] == "someone"


def test_issue_reopened_emitted_without_assignee_for_channel(monkeypatch) -> None:
    """Unassigned reopen still emits issue_reopened (channel update; no assignee DM target)."""
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    routes = {
        "/repos/owner/repo/issues": [
            {
                "number": 31,
                "state": "open",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-10T00:00:00Z",
                "closed_at": None,
                "title": "Unassigned issue",
                "html_url": "https://github.com/owner/repo/issues/31",
                "user": {"login": "alice"},
                "assignees": [],  # No assignee
            }
        ],
        "/repos/owner/repo/pulls": [],
        "/repos/owner/repo/issues/31/comments": [],
        "/repos/owner/repo/issues/31/timeline": [
            {
                "event": "reopened",
                "created_at": "2024-01-10T10:30:00Z",
                "actor": {"login": "someone"},
            }
        ],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    reopened = [event for event in events if event.event_type == "issue_reopened"]

    assert len(reopened) == 1
    assert reopened[0].github_user == "someone"
    assert reopened[0].payload["issue_number"] == 31
    assert "assignee" not in reopened[0].payload
    assert reopened[0].payload["reopened_at"] == "2024-01-10T10:30:00Z"

def test_issue_unassigned_emitted_from_timeline(monkeypatch) -> None:
    """Timeline unassigned events become issue_unassigned contribution events."""
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [
            {
                "name": "repo",
                "owner": {"login": "owner"},
                "full_name": "owner/repo",
            }
        ],
    )
    routes = {
        "/repos/owner/repo/issues": [
            {
                "number": 40,
                "state": "open",
                "created_at": "2024-01-02T00:00:00Z",
                "updated_at": "2024-01-11T00:00:00Z",
                "closed_at": None,
                "title": "Needs owner",
                "html_url": "https://github.com/owner/repo/issues/40",
                "user": {"login": "alice"},
                "assignees": [],
            }
        ],
        "/repos/owner/repo/pulls": [],
        "/repos/owner/repo/issues/40/comments": [],
        "/repos/owner/repo/issues/40/timeline": [
            {
                "event": "assigned",
                "created_at": "2024-01-09T09:00:00Z",
                "assignee": {"login": "bob"},
                "actor": {"login": "mentor"},
            },
            {
                "event": "unassigned",
                "created_at": "2024-01-11T12:00:00Z",
                "assignee": {"login": "bob"},
                "actor": {"login": "mentor"},
            },
        ],
    }
    adapter._client = _MockClient(routes)

    since = datetime(2024, 1, 1, tzinfo=timezone.utc)
    events = list(adapter.list_contributions(since))
    assigned = [e for e in events if e.event_type == "issue_assigned"]
    unassigned = [e for e in events if e.event_type == "issue_unassigned"]

    assert len(assigned) == 1
    assert assigned[0].github_user == "bob"
    assert assigned[0].payload.get("assigned_by") == "mentor"

    assert len(unassigned) == 1
    assert unassigned[0].github_user == "bob"
    assert unassigned[0].payload["issue_number"] == 40
    assert unassigned[0].payload.get("unassigned_by") == "mentor"
    assert unassigned[0].payload.get("unassigned_at") == "2024-01-11T12:00:00Z"


def test_pr_merged_with_failed_ci_ignores_null_check_run_conclusion():
    from ghdcbot.adapters.github.rest import _check_pr_ci_status

    routes = {
        "/repos/owner/repo/commits/sha-mixed/check-runs": {
            "check_runs": [
                {"status": "in_progress", "conclusion": None},
                {"status": "completed", "conclusion": "failure"},
            ]
        },
        "/repos/owner/repo/commits/sha-legacy/check-runs": {
            "check_runs": [
                {"status": "queued", "conclusion": None},
            ]
        },
        "/repos/owner/repo/commits/sha-legacy/status": {
            "state": "failure",
        },
    }
    client = _MockClient(routes)

    assert _check_pr_ci_status(
        {"number": 10, "merged_at": "2024-01-10T00:00:00Z", "merge_commit_sha": "sha-mixed"},
        "owner",
        "repo",
        client.request,
    ) is True
    assert _check_pr_ci_status(
        {"number": 11, "merged_at": "2024-01-10T00:00:00Z", "merge_commit_sha": "sha-legacy"},
        "owner",
        "repo",
        client.request,
    ) is True


def _open_pr_with_reviewers(requested: list[str], *, state: str = "open") -> dict:
    return {
        "number": 30,
        "state": state,
        "created_at": "2023-12-20T00:00:00Z",
        "updated_at": "2024-01-06T00:00:00Z",
        "closed_at": None,
        "merged_at": None,
        "title": "Add review DMs",
        "html_url": "https://github.com/owner/repo/pull/30",
        "user": {"login": "alice"},
        "requested_reviewers": [{"login": login} for login in requested],
    }


def _review_requested(reviewer: str | None, created_at: str, requester: str = "alice") -> dict:
    item: dict = {
        "event": "review_requested",
        "created_at": created_at,
        "actor": {"login": requester},
        "review_requester": {"login": requester},
    }
    if reviewer is not None:
        item["requested_reviewer"] = {"login": reviewer}
    return item


def _review_request_removed(reviewer: str, created_at: str) -> dict:
    return {
        "event": "review_request_removed",
        "created_at": created_at,
        "actor": {"login": "alice"},
        "requested_reviewer": {"login": reviewer},
    }


def _reviewed(reviewer: str, submitted_at: str) -> dict:
    # Timeline "reviewed" items carry user and submitted_at, not actor and created_at.
    return {"event": "reviewed", "user": {"login": reviewer}, "submitted_at": submitted_at, "state": "approved"}


def _review_requested_events(monkeypatch, pr: dict, timeline: list[dict]) -> list:
    adapter = _adapter_with_repo(monkeypatch, [pr], timelines={30: timeline})
    since = datetime.fromisoformat("2024-01-01T00:00:00Z")
    events = list(adapter.list_contributions(since))
    return [e for e in events if e.event_type == "pr_review_requested"]


def test_pr_review_requested_emitted_for_pending_reviewer(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [_review_requested("Bob", "2024-01-05T10:00:00Z")],
    )

    assert len(events) == 1
    assert events[0].github_user == "Bob"
    assert events[0].payload["pr_number"] == 30
    assert events[0].payload["title"] == "Add review DMs"
    assert events[0].payload["pr_title"] == "Add review DMs"
    assert events[0].payload["pr_author"] == "alice"
    assert events[0].payload["repository"] == "repo"
    assert events[0].payload["html_url"] == "https://github.com/owner/repo/pull/30"
    assert events[0].payload["requested_at"] == "2024-01-05T10:00:00Z"
    assert events[0].payload["requested_by"] == "alice"


def test_pr_review_requested_removal_matches_reviewer_case_insensitively(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            _review_request_removed("bob", "2024-01-06T10:00:00Z"),
        ],
    )

    assert events == []


def test_pr_review_requested_skipped_when_request_no_longer_pending(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            _review_request_removed("Bob", "2024-01-06T10:00:00Z"),
        ],
    )

    assert events == []


def test_pr_review_requested_skipped_for_closed_pr(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"], state="closed"),
        [_review_requested("Bob", "2024-01-05T10:00:00Z")],
    )

    assert events == []


def test_pr_review_requested_skipped_for_team_request(monkeypatch, caplog) -> None:
    team_request = _review_requested(None, "2024-01-05T10:00:00Z")
    team_request["requested_team"] = {"slug": "maintainers"}
    with caplog.at_level(logging.DEBUG, logger="GitHubRestAdapter"):
        events = _review_requested_events(
            monkeypatch, _open_pr_with_reviewers(["Bob"]), [team_request]
        )

    assert events == []
    skips = [r for r in caplog.records if "team request, no individual reviewer" in r.getMessage()]
    assert len(skips) == 1
    assert skips[0].repo == "repo"
    assert skips[0].pr_number == 30
    assert skips[0].requested_team == "maintainers"


def test_pr_review_requested_keeps_latest_request_per_reviewer(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-03T10:00:00Z"),
            {
                "event": "review_request_removed",
                "created_at": "2024-01-04T10:00:00Z",
                "actor": {"login": "alice"},
                "requested_reviewer": {"login": "Bob"},
            },
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
        ],
    )

    assert len(events) == 1
    assert events[0].payload["requested_at"] == "2024-01-05T10:00:00Z"


def test_pr_review_requested_ignores_request_before_since(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [_review_requested("Bob", "2023-12-31T10:00:00Z")],
    )

    assert events == []


def test_malformed_requested_reviewer_does_not_drop_pr_closed(monkeypatch) -> None:
    pr = _open_pr_with_reviewers([], state="closed")
    pr["closed_at"] = "2024-01-05T10:00:00Z"
    pr["requested_reviewers"] = ["bob"]
    adapter = _adapter_with_repo(monkeypatch, [pr])
    since = datetime.fromisoformat("2024-01-01T00:00:00Z")
    events = list(adapter.list_contributions(since))

    assert [e.event_type for e in events if e.event_type == "pr_closed"] == ["pr_closed"]
    assert [e for e in events if e.event_type == "pr_review_requested"] == []


def test_pr_review_requested_skipped_for_bot_type_reviewer(monkeypatch) -> None:
    request = _review_requested("ci-helper", "2024-01-05T10:00:00Z")
    request["requested_reviewer"]["type"] = "Bot"
    events = _review_requested_events(
        monkeypatch, _open_pr_with_reviewers(["ci-helper"]), [request]
    )

    assert events == []


def test_pr_review_requested_skipped_for_bot_suffix_login(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["coderabbitai[bot]"]),
        [_review_requested("coderabbitai[bot]", "2024-01-05T10:00:00Z")],
    )

    assert events == []


def test_pr_review_requested_emitted_for_user_type_reviewer(monkeypatch) -> None:
    request = _review_requested("Bob", "2024-01-05T10:00:00Z")
    request["requested_reviewer"]["type"] = "User"
    events = _review_requested_events(monkeypatch, _open_pr_with_reviewers(["Bob"]), [request])

    assert len(events) == 1


def test_pr_review_requested_by_falls_back_to_actor(monkeypatch) -> None:
    request = _review_requested("Bob", "2024-01-05T10:00:00Z")
    del request["review_requester"]
    request["actor"] = {"login": "carol"}
    events = _review_requested_events(monkeypatch, _open_pr_with_reviewers(["Bob"]), [request])

    assert len(events) == 1
    assert events[0].payload["requested_by"] == "carol"


def test_pr_review_requested_keeps_latest_when_timeline_newest_first(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            _review_requested("Bob", "2024-01-03T10:00:00Z"),
        ],
    )

    assert len(events) == 1
    assert events[0].payload["requested_at"] == "2024-01-05T10:00:00Z"


def test_pr_review_requested_flows_from_adapter_to_reviewer_dm(monkeypatch, tmp_path) -> None:
    from unittest.mock import MagicMock

    from ghdcbot.adapters.storage.sqlite import SqliteStorage
    from ghdcbot.config.models import NotificationConfig
    from ghdcbot.core.modes import MutationPolicy, RunMode
    from ghdcbot.engine.orchestrator import _send_notifications_for_new_events

    adapter = _adapter_with_repo(
        monkeypatch,
        [_open_pr_with_reviewers(["Bob"])],
        timelines={30: [_review_requested("Bob", "2024-01-05T10:00:00Z")]},
    )
    events = list(adapter.list_contributions(datetime.fromisoformat("2024-01-01T00:00:00Z")))

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "discord-bob", "bob", "code", datetime.fromisoformat("2099-01-01T00:00:00Z")
    )
    storage.mark_identity_verified("discord-bob", "bob")
    discord_writer = MagicMock()
    discord_writer.send_dm.return_value = True
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)

    _send_notifications_for_new_events(
        events, storage, discord_writer, policy, NotificationConfig(), "owner"
    )

    assert discord_writer.send_dm.call_count == 1
    assert discord_writer.send_dm.call_args.args[0] == "discord-bob"
    assert "PR Review Requested" in discord_writer.send_dm.call_args.args[1]


def test_pr_review_requested_emitted_when_pr_list_snapshot_is_stale(monkeypatch) -> None:
    # PR list was read before the request; only the timeline knows about it.
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers([]),
        [_review_requested("Bob", "2024-01-05T10:00:00Z")],
    )

    assert len(events) == 1
    assert events[0].github_user == "Bob"


def test_pr_review_requested_skipped_after_reviewer_submits_review(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            _reviewed("bob", "2024-01-06T10:00:00Z"),
        ],
    )

    assert events == []


def test_pr_review_requested_again_after_review_is_emitted(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-03T10:00:00Z"),
            _reviewed("Bob", "2024-01-04T10:00:00Z"),
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
        ],
    )

    assert len(events) == 1
    assert events[0].payload["requested_at"] == "2024-01-05T10:00:00Z"


def test_pr_review_requested_kept_when_another_user_reviews(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            _reviewed("carol", "2024-01-06T10:00:00Z"),
        ],
    )

    assert len(events) == 1
    assert events[0].github_user == "Bob"


def test_pr_review_requested_survives_malformed_timeline_items(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            {"event": "reviewed", "user": None, "submitted_at": "2024-01-06T10:00:00Z"},
            {"event": "review_request_removed", "created_at": "2024-01-06T10:00:00Z", "requested_reviewer": "bob"},
            _reviewed("bob", "not-a-date"),
            {"event": "reviewed", "user": {"login": "bob"}, "submitted_at": 20240106},
            _review_request_removed("bob", "yesterday"),
        ],
    )

    assert len(events) == 1
    assert events[0].payload["requested_at"] == "2024-01-05T10:00:00Z"


def test_pr_review_requested_cancelled_by_removal_in_same_second(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            _review_request_removed("Bob", "2024-01-05T10:00:00Z"),
        ],
    )

    assert events == []


def test_pr_review_requested_again_in_same_second_as_removal(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-03T10:00:00Z"),
            _review_request_removed("Bob", "2024-01-05T10:00:00Z"),
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
        ],
    )

    assert len(events) == 1
    assert events[0].payload["requested_at"] == "2024-01-05T10:00:00Z"


def test_pr_review_requested_uses_timeline_reopen_over_stale_pr_state(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"], state="closed"),
        [
            {"event": "closed", "created_at": "2024-01-03T10:00:00Z", "actor": {"login": "alice"}},
            {"event": "reopened", "created_at": "2024-01-04T10:00:00Z", "actor": {"login": "alice"}},
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
        ],
    )

    assert len(events) == 1


def test_pr_review_requested_dropped_when_timeline_shows_pr_closed(monkeypatch) -> None:
    events = _review_requested_events(
        monkeypatch,
        _open_pr_with_reviewers(["Bob"]),
        [
            _review_requested("Bob", "2024-01-05T10:00:00Z"),
            {"event": "closed", "created_at": "2024-01-06T10:00:00Z", "actor": {"login": "alice"}},
        ],
    )

    assert events == []


def _two_page_timeline_adapter(monkeypatch, second_page: httpx.Response) -> GitHubRestAdapter:
    from ghdcbot.adapters.github import rest as rest_module

    monkeypatch.setattr(rest_module.time, "sleep", lambda _seconds: None)
    timeline_path = "/repos/owner/repo/issues/30/timeline"

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/owner/repo/pulls":
            return httpx.Response(200, json=[_open_pr_with_reviewers(["Bob"])])
        if request.url.path == timeline_path:
            if request.url.params.get("page", "1") == "1":
                return httpx.Response(
                    200,
                    json=[_review_requested("Bob", "2024-01-05T10:00:00Z")],
                    headers={"Link": f'<https://api.github.com{timeline_path}?page=2>; rel="next"'},
                )
            return second_page
        return httpx.Response(200, json=[])

    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    monkeypatch.setattr(
        adapter,
        "_list_repos",
        lambda: [{"name": "repo", "owner": {"login": "owner"}, "full_name": "owner/repo"}],
    )
    adapter._client = httpx.Client(
        base_url="https://api.github.com", transport=httpx.MockTransport(handle)
    )
    return adapter


def test_pr_review_requested_skipped_when_timeline_read_is_cut_short(monkeypatch) -> None:
    adapter = _two_page_timeline_adapter(monkeypatch, httpx.Response(403, json={"message": "nope"}))

    events = list(adapter.list_contributions(datetime.fromisoformat("2024-01-01T00:00:00Z")))

    assert [e for e in events if e.event_type == "pr_review_requested"] == []
    assert "repo" in adapter.sync_incomplete_repos


def test_pr_review_requested_emitted_when_timeline_has_two_full_pages(monkeypatch) -> None:
    adapter = _two_page_timeline_adapter(monkeypatch, httpx.Response(200, json=[]))

    events = list(adapter.list_contributions(datetime.fromisoformat("2024-01-01T00:00:00Z")))

    assert len([e for e in events if e.event_type == "pr_review_requested"]) == 1


@pytest.mark.parametrize(
    ("review_state", "expected_count"),
    [
        ("commented", 1),
        ("COMMENTED", 1),
        ("approved", 0),
        ("changes_requested", 0),
        ("dismissed", 0),
    ],
)
def test_pr_review_requested_only_suppressed_by_verdict_reviews(
    review_state: str,
    expected_count: int,
) -> None:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://github.com")
    pr = {
        "number": 10,
        "state": "open",
        "title": "Feat",
        "user": {"login": "author"},
        "html_url": "https://github.com",
    }
    adapter._fetch_issue_timeline = lambda owner, repo, num: [  # type: ignore[method-assign]
        {
            "event": "review_requested",
            "requested_reviewer": {"login": "reviewer", "type": "User"},
            "review_requester": {"login": "author", "type": "User"},
            "created_at": "2026-12-29T10:00:00Z",
        },
        {
            "event": "reviewed",
            "state": review_state,
            "user": {"login": "reviewer", "type": "User"},
            "submitted_at": "2026-12-29T10:05:00Z",
        },
    ]
    events = list(
        adapter._pull_request_timeline_lifecycle_events(
            "org",
            "repo",
            pr,
            since=datetime.fromisoformat("2026-12-28T00:00:00+00:00"),
        )
    )
    review_req_events = [e for e in events if e.event_type == "pr_review_requested"]
    assert len(review_req_events) == expected_count


def test_issue_reopened_tracks_assignees_case_insensitively() -> None:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://github.com")
    since = datetime.fromisoformat("2026-12-28T00:00:00+00:00")
    issue = {
        "number": 42,
        "title": "Test issue",
        "html_url": "https://github.com/org/repo/issues/42",
        "user": {"login": "author"},
    }
    timeline = [
        {
            "event": "assigned",
            "created_at": "2026-12-28T10:00:00Z",
            "assignee": {"login": "Alice"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "unassigned",
            "created_at": "2026-12-28T11:00:00Z",
            "assignee": {"login": "alice"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "assigned",
            "created_at": "2026-12-28T12:00:00Z",
            "assignee": {"login": "Bob"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "assigned",
            "created_at": "2026-12-28T12:30:00Z",
            "assignee": {"login": "bob"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "closed",
            "created_at": "2026-12-28T13:00:00Z",
            "actor": {"login": "maintainer"},
        },
        {
            "event": "reopened",
            "created_at": "2026-12-29T00:00:00Z",
            "actor": {"login": "maintainer"},
        },
    ]
    events = list(adapter._issue_reopened_events("org", "repo", issue, since, timeline))
    assert len(events) == 1
    assert events[0].event_type == "issue_reopened"
    assert events[0].github_user == "bob"
    assert events[0].payload.get("assignee") == "bob"


def test_issue_reopened_ignores_non_string_login_and_skips_dm_for_later_assignee() -> None:
    from ghdcbot.config.models import IdentityMapping, NotificationConfig
    from ghdcbot.core.modes import MutationPolicy, RunMode
    from ghdcbot.engine.notifications import send_notification_for_event

    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://github.com")
    since = datetime.fromisoformat("2026-12-28T00:00:00+00:00")
    issue = {
        "number": 43,
        "title": "Test issue",
        "html_url": "https://github.com/org/repo/issues/43",
        "user": {"login": "author"},
        "assignee": {"login": "Bob"},
        "assignees": [{"login": "Bob"}],
    }
    timeline = [
        {
            "event": "assigned",
            "created_at": "2026-12-28T10:00:00Z",
            "assignee": {"login": "Alice"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "unassigned",
            "created_at": "2026-12-28T10:30:00Z",
            "assignee": {"login": 123},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "unassigned",
            "created_at": "2026-12-28T11:00:00Z",
            "assignee": {"login": "alice"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "closed",
            "created_at": "2026-12-28T12:00:00Z",
            "actor": {"login": "maintainer"},
        },
        {
            "event": "reopened",
            "created_at": "2026-12-28T13:00:00Z",
            "actor": {"login": "maintainer"},
        },
        {
            "event": "assigned",
            "created_at": "2026-12-28T14:00:00Z",
            "assignee": {"login": "Bob"},
            "actor": {"login": "maintainer"},
        },
        {
            "event": "closed",
            "created_at": "2026-12-28T15:00:00Z",
            "actor": {"login": "maintainer"},
        },
        {
            "event": "reopened",
            "created_at": "2026-12-28T16:00:00Z",
            "actor": {"login": "maintainer"},
        },
    ]
    events = list(adapter._issue_reopened_events("org", "repo", issue, since, timeline))
    assert len(events) == 2
    assert events[0].payload.get("channel_only") is True
    assert events[1].payload.get("channel_only") is None
    assert events[1].payload.get("assignee") == "Bob"

    class _FakeStorage:
        def list_verified_identity_mappings(self):
            return [IdentityMapping(github_user="Bob", discord_user_id="disc-bob")]

        def was_notification_sent(self, key: str) -> bool:
            return False

        def mark_notification_sent(self, *args, **kwargs) -> None:
            pass

        def append_audit_event(self, *args, **kwargs) -> None:
            pass

    class _FakeDiscord:
        def __init__(self) -> None:
            self.dms: list[tuple[str, str]] = []

        def send_dm(self, user_id: str, content: str) -> bool:
            self.dms.append((user_id, content))
            return True

    discord = _FakeDiscord()
    storage = _FakeStorage()
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)
    cfg = NotificationConfig(enabled=True, issue_reopened=True)

    assert send_notification_for_event(events[0], storage, discord, policy, cfg, "org") is False
    assert send_notification_for_event(events[1], storage, discord, policy, cfg, "org") is True
    assert len(discord.dms) == 1
    assert discord.dms[0][0] == "disc-bob"
