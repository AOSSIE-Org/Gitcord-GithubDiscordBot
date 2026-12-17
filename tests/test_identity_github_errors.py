from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ghdcbot.adapters.github.identity import (
    ERROR_RATE_LIMITED,
    ERROR_UNAVAILABLE,
    ERROR_USER_NOT_FOUND,
    GitHubIdentityReader,
)
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.engine.identity_linking import (
    VERIFY_RATE_LIMITED,
    VERIFY_UNAVAILABLE,
    VERIFY_USER_NOT_FOUND,
    IdentityLinkService,
)

CODE = "ABC123XYZ9"


def _reader(handler) -> GitHubIdentityReader:
    reader = GitHubIdentityReader(token="t", api_base="https://api.github.com")
    reader._client = httpx.Client(
        base_url="https://api.github.com", transport=httpx.MockTransport(handler)
    )
    return reader


def _ok_user(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/users/octocat":
        return httpx.Response(200, json={"bio": "no code here"})
    if request.url.path == "/users/octocat/gists":
        return httpx.Response(200, json=[])
    return None


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (404, ERROR_USER_NOT_FOUND),
        (403, ERROR_RATE_LIMITED),
        (429, ERROR_RATE_LIMITED),
        (503, ERROR_UNAVAILABLE),
        (401, ERROR_UNAVAILABLE),
    ],
)
def test_http_failures_are_classified(status: int, expected: str) -> None:
    reader = _reader(lambda req: httpx.Response(status, json={}))
    match = reader.search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == expected


def test_network_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == ERROR_UNAVAILABLE


def test_code_absent_after_successful_check_has_no_error() -> None:
    match = _reader(lambda req: _ok_user(req)).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error is None


def test_code_in_bio_is_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"bio": f"hi {CODE}"})

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is True and match.location == "bio"


def test_gists_listing_rate_limited_is_not_code_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        return httpx.Response(429, json={})

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.error == ERROR_RATE_LIMITED


def test_gist_detail_failure_without_match_is_error_not_absent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": "g1", "description": ""}])
        return httpx.Response(503)

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == ERROR_UNAVAILABLE


def test_deleted_gist_404_is_skipped_not_user_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": "g1", "description": ""}])
        return httpx.Response(404)

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error is None


@pytest.mark.parametrize(
    ("status", "expected_status"),
    [
        (404, VERIFY_USER_NOT_FOUND),
        (403, VERIFY_RATE_LIMITED),
        (429, VERIFY_RATE_LIMITED),
        (503, VERIFY_UNAVAILABLE),
    ],
)
def test_service_reports_distinct_status_and_audit_event(
    tmp_path: Path, status: int, expected_status: str
) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    reader = _reader(lambda req: httpx.Response(status, json={}))
    svc = IdentityLinkService(storage=storage, github_identity=reader)
    svc.create_claim("d1", "octocat")

    ok, location = svc.verify_claim("d1", "octocat")

    assert ok is False
    assert location == expected_status
    events = [e["event_type"] for e in storage.list_audit_events()]
    assert "identity_verification_error" in events
    assert "identity_verification_not_found" not in events


def test_service_genuine_mismatch_keeps_not_found_audit_event(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_reader(lambda r: _ok_user(r)))
    svc.create_claim("d1", "octocat")

    assert svc.verify_claim("d1", "octocat") == (False, None)
    events = [e["event_type"] for e in storage.list_audit_events()]
    assert "identity_verification_not_found" in events
    assert "identity_verification_error" not in events
