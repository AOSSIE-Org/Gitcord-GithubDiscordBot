from __future__ import annotations

from datetime import datetime, timezone

import httpx

from ghdcbot.adapters.github.rest import (
    GitHubRestAdapter,
    _check_pr_ci_status,
    _detect_reverted_pr,
)


class _SequenceMockClient:
    def __init__(self, outcomes: list[httpx.Response | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.call_count = 0

    def request(
        self, method: str, path: str, params: dict | None = None, **kwargs: object
    ) -> httpx.Response:
        self.call_count += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def post(
        self, path: str, json: dict | None = None, **kwargs: object
    ) -> httpx.Response:
        self.call_count += 1
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _adapter_with_client(client: _SequenceMockClient) -> GitHubRestAdapter:
    adapter = GitHubRestAdapter(token="t", org="org", api_base="https://api.github.com")
    adapter._client = client
    return adapter


def _ok_response() -> httpx.Response:
    return httpx.Response(200, json=[], headers={"X-RateLimit-Remaining": "100"})


def _status_response(status_code: int) -> httpx.Response:
    return httpx.Response(status_code, headers={"X-RateLimit-Remaining": "100"})


def _retry_records(caplog):
    return [r for r in caplog.records if getattr(r, "event", None) == "github_request_retry"]


def _failed_records(caplog):
    return [r for r in caplog.records if getattr(r, "event", None) == "github_request_failed"]


def test_retry_503_twice_then_200(monkeypatch, caplog) -> None:
    client = _SequenceMockClient(
        [
            _status_response(503),
            _status_response(503),
            _ok_response(),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/Gitcord/issues", {})

    assert response is not None
    assert response.status_code == 200
    assert client.call_count == 3
    assert len(_retry_records(caplog)) == 2
    assert _retry_records(caplog)[0].attempt == 2
    assert _retry_records(caplog)[1].attempt == 3


def test_retry_timeout_twice_then_200(monkeypatch, caplog) -> None:
    client = _SequenceMockClient(
        [
            httpx.TimeoutException("timeout"),
            httpx.TimeoutException("timeout"),
            _ok_response(),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/Gitcord/issues", {})

    assert response is not None
    assert response.status_code == 200
    assert client.call_count == 3
    assert len(_retry_records(caplog)) == 2
    assert _retry_records(caplog)[0].reason == "Timeout"


def test_404_no_retry(caplog) -> None:
    client = _SequenceMockClient([_status_response(404)])
    adapter = _adapter_with_client(client)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/Gitcord/issues/999", {})

    assert response is None
    assert client.call_count == 1
    assert _retry_records(caplog) == []
    assert _failed_records(caplog) == []


def test_401_no_retry(caplog) -> None:
    client = _SequenceMockClient([_status_response(401)])
    adapter = _adapter_with_client(client)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/Gitcord/issues", {})

    assert response is None
    assert client.call_count == 1
    assert _retry_records(caplog) == []
    assert _failed_records(caplog) == []


def test_503_exhausts_max_attempts(monkeypatch, caplog) -> None:
    client = _SequenceMockClient(
        [
            _status_response(503),
            _status_response(503),
            _status_response(503),
            _status_response(503),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/Gitcord/issues", {})

    assert response is None
    assert client.call_count == 4
    assert len(_retry_records(caplog)) == 3
    assert len(_failed_records(caplog)) == 1
    assert _failed_records(caplog)[0].attempts == 4
    assert "503" in _failed_records(caplog)[0].reason


def test_permission_403_no_retry(caplog) -> None:
    client = _SequenceMockClient(
        [
            httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "4521"},
                text="Forbidden",
            )
        ]
    )
    adapter = _adapter_with_client(client)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/private-repo/issues", {})

    assert response is None
    assert client.call_count == 1
    assert _retry_records(caplog) == []


def test_rate_limit_403_missing_reset_no_transient_retry(caplog) -> None:
    client = _SequenceMockClient(
        [
            httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0"},
                text="rate limit",
            )
        ]
    )
    adapter = _adapter_with_client(client)
    caplog.set_level("WARNING")

    response = adapter._request("GET", "/repos/AOSSIE/Gitcord/issues", {})

    assert response is None
    assert client.call_count == 1
    assert _retry_records(caplog) == []
    assert any(
        getattr(r, "event", None) == "github_rate_limit_missing_reset" for r in caplog.records
    )


def test_create_issue_comment_connect_timeout_returns_false(caplog) -> None:
    client = _SequenceMockClient([httpx.ConnectTimeout("Connection timed out")])
    adapter = _adapter_with_client(client)
    caplog.set_level("WARNING")

    result = adapter.create_issue_comment("AOSSIE", "Gitcord", 42, "Checkin reminder")

    assert result is False
    assert client.call_count == 1
    assert any("connect timed out (not sent)" in r.message for r in caplog.records)


def test_create_issue_comment_read_timeout_returns_true(caplog) -> None:
    client = _SequenceMockClient([httpx.ReadTimeout("Read timed out")])
    adapter = _adapter_with_client(client)
    caplog.set_level("WARNING")

    result = adapter.create_issue_comment("AOSSIE", "Gitcord", 42, "Checkin reminder")

    assert result is True
    assert client.call_count == 1
    assert any("outcome uncertain; treating as success" in r.message for r in caplog.records)


def _rate_limit_429() -> httpx.Response:
    return httpx.Response(
        429,
        headers={"Retry-After": "1", "X-RateLimit-Remaining": "0"},
    )


def test_fetch_issue_difficulty_labels_uses_request_pipeline(monkeypatch) -> None:
    client = _SequenceMockClient(
        [
            _rate_limit_429(),
            httpx.Response(
                200,
                json={"labels": [{"name": "Difficulty: Hard"}, {"name": "bug"}]},
                headers={"X-RateLimit-Remaining": "99"},
            ),
            _status_response(404),
            _status_response(403),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)

    labels = adapter._fetch_issue_difficulty_labels("AOSSIE", "Gitcord", [10, 11, 12])

    assert labels == ["difficulty: hard", "bug"]
    assert client.call_count == 4
    assert adapter._sync_request_count == 4


def test_detect_reverted_pr_commits_uses_request_pipeline(monkeypatch) -> None:
    client = _SequenceMockClient(
        [
            _rate_limit_429(),
            httpx.Response(
                200,
                json=[{"commit": {"message": "Revert #42 after regression"}}],
                headers={"X-RateLimit-Remaining": "99"},
            ),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)

    reverted = _detect_reverted_pr(
        {"number": 99, "title": "Follow-up fix", "body": ""},
        "AOSSIE",
        "Gitcord",
        adapter._request,
    )

    assert reverted == 42
    assert client.call_count == 2
    assert adapter._sync_request_count == 2


def test_check_pr_ci_status_uses_request_pipeline(monkeypatch) -> None:
    client = _SequenceMockClient(
        [
            _status_response(503),
            httpx.Response(
                200,
                json={"check_runs": [{"conclusion": "success"}]},
                headers={"X-RateLimit-Remaining": "99"},
            ),
            _rate_limit_429(),
            httpx.Response(
                200,
                json={"state": "failure"},
                headers={"X-RateLimit-Remaining": "98"},
            ),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)

    failed = _check_pr_ci_status(
        {"number": 7, "merged_at": "2026-11-20T12:00:00Z", "merge_commit_sha": "abc123"},
        "AOSSIE",
        "Gitcord",
        adapter._request,
    )

    assert failed is True
    assert client.call_count == 4
    assert adapter._sync_request_count == 4


def test_ingest_reverted_pr_lookup_uses_request_pipeline(monkeypatch) -> None:
    since = datetime(2026, 11, 1, tzinfo=timezone.utc)
    reverting_pr = {
        "number": 50,
        "title": "Revert #42",
        "body": "",
        "user": {"login": "alice"},
        "created_at": "2026-11-10T10:00:00Z",
        "updated_at": "2026-11-10T10:00:00Z",
        "merged_at": None,
    }
    client = _SequenceMockClient(
        [
            _rate_limit_429(),
            httpx.Response(
                200,
                json={
                    "number": 42,
                    "merged_at": "2026-11-05T08:00:00Z",
                    "user": {"login": "bob"},
                },
                headers={"X-RateLimit-Remaining": "99"},
            ),
        ]
    )
    adapter = _adapter_with_client(client)
    monkeypatch.setattr("ghdcbot.adapters.github.rest.time.sleep", lambda _s: None)
    monkeypatch.setattr(adapter, "_paginate", lambda *_args, **_kwargs: iter([[reverting_pr]]))
    monkeypatch.setattr(adapter, "_pull_request_reviews", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        adapter, "_pull_request_timeline_lifecycle_events", lambda *_args, **_kwargs: []
    )

    events, _, _, _ = adapter._collect_pull_request_events("AOSSIE", "Gitcord", since)

    reverted_events = [e for e in events if e.event_type == "pr_reverted"]
    assert len(reverted_events) == 1
    assert reverted_events[0].github_user == "bob"
    assert reverted_events[0].payload["pr_number"] == 42
    assert reverted_events[0].payload["reverted_by_pr"] == 50
    assert client.call_count == 2
    assert adapter._sync_request_count == 2
