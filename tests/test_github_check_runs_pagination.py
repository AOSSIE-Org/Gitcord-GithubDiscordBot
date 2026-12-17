from __future__ import annotations

import httpx

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.engine.pr_context import fetch_pr_context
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


def test_get_pull_request_check_runs_returns_empty_on_page_2_failure() -> None:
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

    # Incomplete pagination must not return partial passing checks as complete CI.
    assert runs == []


def test_get_pull_request_check_runs_returns_empty_on_malformed_json() -> None:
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

    assert runs == []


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

    def _responses():
        return [
            httpx.Response(200, json=pr_payload, headers={"X-RateLimit-Remaining": "100"}),
            httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"}),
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

    # 1. fetch_pr_health
    adapter_health, _ = _adapter_with_responses(_responses())
    health = fetch_pr_health(adapter_health, "org", "repo", 42)
    assert health is not None
    assert health.ci_status == "failing"
    assert health.health_indicator == "blocked"

    # 2. fetch_pr_context
    adapter_ctx, _ = _adapter_with_responses(_responses())
    _, _, ci_status, _ = fetch_pr_context(adapter_ctx, "org", "repo", 42)
    assert ci_status == "failing"
