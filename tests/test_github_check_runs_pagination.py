from __future__ import annotations

import httpx

from ghdcbot.adapters.github.rest import GitHubRestAdapter, PartialCheckRuns
from ghdcbot.engine.pr_context import determine_mentor_signal, fetch_pr_context
from ghdcbot.engine.pr_status import fetch_pr_health


class _MockPaginatedClient:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(
        self, method: str, path: str, params: dict | None = None, **kwargs: object
    ) -> httpx.Response:
        self.calls.append((method, path, params))
        return self._responses.pop(0)


def _adapter_with_responses(responses: list[httpx.Response]) -> tuple[GitHubRestAdapter, _MockPaginatedClient]:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    client = _MockPaginatedClient(responses)
    adapter._client = client
    return adapter, client


def test_get_pull_request_check_runs_paginates_all_pages() -> None:
    page1_runs = [{"id": i, "status": "completed", "conclusion": "success"} for i in range(100)]
    page2_runs = [{"id": 100, "status": "completed", "conclusion": "failure"}]
    adapter, client = _adapter_with_responses(
        [
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page1_runs},
                headers={
                    "X-RateLimit-Remaining": "100",
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc/check-runs?per_page=100&page=2>; rel="next"',
                },
            ),
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page2_runs},
                headers={"X-RateLimit-Remaining": "99"},
            ),
        ]
    )

    runs = adapter.get_pull_request_check_runs("org", "repo", "abc")

    assert len(runs) == 101
    assert runs[-1]["conclusion"] == "failure"
    assert [c[2] for c in client.calls] == [
        {"per_page": 100, "page": 1},
        {"per_page": 100, "page": 2},
    ]


def test_get_pull_request_check_runs_marks_incomplete_on_page_2_failure() -> None:
    page1_runs = [{"id": i, "status": "completed", "conclusion": "success"} for i in range(100)]
    adapter, _ = _adapter_with_responses(
        [
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page1_runs},
                headers={
                    "X-RateLimit-Remaining": "100",
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc/check-runs?per_page=100&page=2>; rel="next"',
                },
            ),
            httpx.Response(500, headers={"X-RateLimit-Remaining": "99"}),
        ]
    )

    runs = adapter.get_pull_request_check_runs("org", "repo", "abc")

    # Incomplete pagination must be distinguishable from a genuine empty check list.
    assert isinstance(runs, PartialCheckRuns)
    assert getattr(runs, "is_incomplete", False) is True


def test_get_pull_request_check_runs_marks_incomplete_on_malformed_json() -> None:
    page1_runs = [{"id": i, "status": "completed", "conclusion": "success"} for i in range(100)]
    adapter, _ = _adapter_with_responses(
        [
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page1_runs},
                headers={
                    "X-RateLimit-Remaining": "100",
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc/check-runs?per_page=100&page=2>; rel="next"',
                },
            ),
            httpx.Response(200, content=b"{", headers={"X-RateLimit-Remaining": "99"}),
        ]
    )

    runs = adapter.get_pull_request_check_runs("org", "repo", "abc")

    assert isinstance(runs, PartialCheckRuns)
    assert getattr(runs, "is_incomplete", False) is True


def test_get_pull_request_check_runs_returns_none_on_page_1_failure() -> None:
    adapter, _ = _adapter_with_responses(
        [httpx.Response(500, headers={"X-RateLimit-Remaining": "99"})]
    )

    assert adapter.get_pull_request_check_runs("org", "repo", "abc") is None


def test_fetch_pr_health_and_context_detect_failure_on_page_2() -> None:
    pr_payload = {
        "number": 42,
        "title": "Large matrix PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "alice"},
        "head": {"sha": "abc123"},
        "html_url": "https://github.com/org/repo/pull/42",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    page1_runs = [{"id": i, "status": "completed", "conclusion": "success"} for i in range(100)]
    page2_runs = [{"id": 100, "status": "completed", "conclusion": "failure"}]

    def _responses(*, reviews_first: bool):
        reviews_resp = httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"})
        comments_resp = httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"})
        check_resps = [
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page1_runs},
                headers={
                    "X-RateLimit-Remaining": "100",
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc123/check-runs?per_page=100&page=2>; rel="next"',
                },
            ),
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page2_runs},
                headers={"X-RateLimit-Remaining": "99"},
            ),
        ]
        pr_resp = httpx.Response(200, json=pr_payload, headers={"X-RateLimit-Remaining": "100"})
        if reviews_first:
            return [pr_resp, reviews_resp, *check_resps]
        return [pr_resp, *check_resps, reviews_resp, comments_resp]

    # 1. fetch_pr_health (fetches check runs before reviews)
    adapter_health, _ = _adapter_with_responses(_responses(reviews_first=False))
    health = fetch_pr_health(adapter_health, "org", "repo", 42)
    assert health is not None
    assert health.ci_status == "failing"
    assert health.health_indicator == "blocked"

    # 2. fetch_pr_context (fetches reviews before check runs)
    adapter_ctx, _ = _adapter_with_responses(_responses(reviews_first=True))
    _, _, ci_status, _ = fetch_pr_context(adapter_ctx, "org", "repo", 42)
    assert ci_status == "failing"


def test_incomplete_pagination_preserves_page1_failure_and_blocks_safe_to_merge() -> None:
    pr_payload = {
        "number": 42,
        "title": "Approved PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "alice"},
        "head": {"sha": "abc123"},
        "html_url": "https://github.com/org/repo/pull/42",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    approved_reviews = [{"user": {"login": "maintainer"}, "state": "APPROVED"}]
    page1_failing = [{"id": 1, "status": "completed", "conclusion": "failure"}]
    page1_passing = [{"id": 1, "status": "completed", "conclusion": "success"}]

    def _responses(
        page1_runs: list[dict],
        page2_response: httpx.Response,
        *,
        reviews_first: bool,
    ) -> list[httpx.Response]:
        pr_resp = httpx.Response(200, json=pr_payload, headers={"X-RateLimit-Remaining": "100"})
        reviews_resp = httpx.Response(200, json=approved_reviews, headers={"X-RateLimit-Remaining": "100"})
        comments_resp = httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"})
        check_resps = [
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page1_runs},
                headers={
                    "X-RateLimit-Remaining": "100",
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc123/check-runs?per_page=100&page=2>; rel="next"',
                },
            ),
            page2_response,
        ]
        if reviews_first:
            return [pr_resp, reviews_resp, *check_resps]
        return [pr_resp, *check_resps, reviews_resp, comments_resp]

    # Page 1 failure + page 2 malformed JSON still blocks merge readiness
    adapter_fail_health, _ = _adapter_with_responses(
        _responses(
            page1_failing,
            httpx.Response(200, content=b"{", headers={"X-RateLimit-Remaining": "99"}),
            reviews_first=False,
        )
    )
    health_fail = fetch_pr_health(adapter_fail_health, "org", "repo", 42)
    assert health_fail is not None
    assert health_fail.ci_status == "failing"
    assert health_fail.health_indicator == "blocked"

    adapter_fail_ctx, _ = _adapter_with_responses(
        _responses(
            page1_failing,
            httpx.Response(200, content=b"{", headers={"X-RateLimit-Remaining": "99"}),
            reviews_first=True,
        )
    )
    pr, reviews, ci_status, _ = fetch_pr_context(adapter_fail_ctx, "org", "repo", 42)
    assert ci_status == "failing"
    assert determine_mentor_signal(pr, reviews, ci_status, True) == "Blocked by CI"

    # Page 1 passing + page 2 HTTP 500 must not report safe_to_merge / Ready to merge
    adapter_inc_health, _ = _adapter_with_responses(
        _responses(
            page1_passing,
            httpx.Response(500, headers={"X-RateLimit-Remaining": "99"}),
            reviews_first=False,
        )
    )
    health_inc = fetch_pr_health(adapter_inc_health, "org", "repo", 42)
    assert health_inc is not None
    assert health_inc.ci_status == "unknown"
    assert health_inc.ci_incomplete is True
    assert health_inc.health_indicator == "needs_attention"

    adapter_inc_ctx, _ = _adapter_with_responses(
        _responses(
            page1_passing,
            httpx.Response(500, headers={"X-RateLimit-Remaining": "99"}),
            reviews_first=True,
        )
    )
    pr_inc, reviews_inc, ci_inc, _ = fetch_pr_context(adapter_inc_ctx, "org", "repo", 42)
    assert ci_inc == "incomplete"
    assert determine_mentor_signal(pr_inc, reviews_inc, ci_inc, True) != "Ready to merge"

    # Genuine empty check list preserves existing safe_to_merge behavior
    adapter_empty, _ = _adapter_with_responses(
        [
            httpx.Response(200, json=pr_payload, headers={"X-RateLimit-Remaining": "100"}),
            httpx.Response(
                200,
                json={"total_count": 0, "check_runs": []},
                headers={"X-RateLimit-Remaining": "100"},
            ),
            httpx.Response(200, json=approved_reviews, headers={"X-RateLimit-Remaining": "100"}),
            httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"}),
        ]
    )
    health_empty = fetch_pr_health(adapter_empty, "org", "repo", 42)
    assert health_empty is not None
    assert health_empty.ci_status == "unknown"
    assert health_empty.ci_incomplete is False
    assert health_empty.health_indicator == "safe_to_merge"


def test_determine_mentor_signal_incomplete_ci_preserves_contributor_blockers() -> None:
    pr_open = {"state": "open", "draft": False, "mergeable": True}
    pr_conflict = {"state": "open", "draft": False, "mergeable": False}

    # Incomplete CI with CHANGES_REQUESTED still reports Waiting on contributor
    assert (
        determine_mentor_signal(
            pr_open,
            [{"user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"}],
            "incomplete",
            True,
        )
        == "Waiting on contributor"
    )

    # Incomplete CI with merge conflicts (mergeable=False) still reports Waiting on contributor
    assert (
        determine_mentor_signal(
            pr_conflict,
            [{"user": {"login": "reviewer"}, "state": "APPROVED"}],
            "incomplete",
            False,
        )
        == "Waiting on contributor"
    )

    # Incomplete CI when approved and mergeable does not report Ready to merge
    assert (
        determine_mentor_signal(
            pr_open,
            [{"user": {"login": "reviewer"}, "state": "APPROVED"}],
            "incomplete",
            True,
        )
        == "Waiting on reviewer"
    )


def test_pending_page1_not_masked_by_success_on_page2() -> None:
    pr_payload = {
        "number": 42,
        "title": "Approved PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "alice"},
        "head": {"sha": "abc123"},
        "html_url": "https://github.com/org/repo/pull/42",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    approved_reviews = [{"user": {"login": "maintainer"}, "state": "APPROVED"}]
    page1_pending = [{"id": 1, "status": "in_progress", "conclusion": None}]
    page2_success = [{"id": 2, "status": "completed", "conclusion": "success"}]

    def _responses(*, reviews_first: bool) -> list[httpx.Response]:
        pr_resp = httpx.Response(200, json=pr_payload, headers={"X-RateLimit-Remaining": "100"})
        reviews_resp = httpx.Response(200, json=approved_reviews, headers={"X-RateLimit-Remaining": "100"})
        comments_resp = httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"})
        check_resps = [
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page1_pending},
                headers={
                    "X-RateLimit-Remaining": "100",
                    "Link": '<https://api.github.com/repos/org/repo/commits/abc123/check-runs?per_page=100&page=2>; rel="next"',
                },
            ),
            httpx.Response(
                200,
                json={"total_count": 101, "check_runs": page2_success},
                headers={"X-RateLimit-Remaining": "99"},
            ),
        ]
        if reviews_first:
            return [pr_resp, reviews_resp, *check_resps]
        return [pr_resp, *check_resps, reviews_resp, comments_resp]

    adapter_health, _ = _adapter_with_responses(_responses(reviews_first=False))
    health = fetch_pr_health(adapter_health, "org", "repo", 42)
    assert health is not None
    assert health.ci_status == "pending"
    assert health.health_indicator == "needs_attention"

    adapter_ctx, _ = _adapter_with_responses(_responses(reviews_first=True))
    pr_ctx, reviews_ctx, ci_status, _ = fetch_pr_context(adapter_ctx, "org", "repo", 42)
    assert ci_status == "pending"
    assert determine_mentor_signal(pr_ctx, reviews_ctx, ci_status, True) != "Ready to merge"
    assert determine_mentor_signal(pr_ctx, reviews_ctx, ci_status, True) == "Waiting on reviewer"
