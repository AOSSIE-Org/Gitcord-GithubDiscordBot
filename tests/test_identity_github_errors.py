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
from ghdcbot.engine.identity_linking import IdentityLinkService, verification_error_message

CODE = "ABC123XYZ9"


def _reader(handler) -> GitHubIdentityReader:
    reader = GitHubIdentityReader(token="t", api_base="https://api.github.com")
    reader._client = httpx.Client(
        base_url="https://api.github.com", transport=httpx.MockTransport(handler)
    )
    return reader


def _code_absent(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/users/octocat":
        return httpx.Response(200, json={"bio": "no code here"})
    if request.url.path == "/users/octocat/gists":
        return httpx.Response(200, json=[])
    return None


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(404, json={}), ERROR_USER_NOT_FOUND),
        (httpx.Response(429, json={}), ERROR_RATE_LIMITED),
        (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), ERROR_RATE_LIMITED),
        (httpx.Response(403, headers={"retry-after": "60"}), ERROR_RATE_LIMITED),
        (
            httpx.Response(403, json={"message": "API rate limit exceeded for 1.2.3.4"}),
            ERROR_RATE_LIMITED,
        ),
        (httpx.Response(403, json={"message": "Forbidden"}), ERROR_UNAVAILABLE),
        (httpx.Response(503, json={}), ERROR_UNAVAILABLE),
        (httpx.Response(401, json={}), ERROR_UNAVAILABLE),
    ],
)
def test_http_failures_are_classified(response: httpx.Response, expected: str) -> None:
    match = _reader(lambda req: response).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == expected


def test_network_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == ERROR_UNAVAILABLE


def test_code_absent_after_successful_check_has_no_error() -> None:
    match = _reader(_code_absent).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error is None


def test_code_in_bio_is_found() -> None:
    reader = _reader(lambda req: httpx.Response(200, json={"bio": f"hi {CODE}"}))
    match = reader.search_verification_code("octocat", CODE)
    assert match.found is True
    assert match.location == "bio"


def test_gists_listing_rate_limited_is_not_code_not_found() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        return httpx.Response(429, json={})

    assert _reader(handler).search_verification_code("octocat", CODE).error == ERROR_RATE_LIMITED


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


def test_rate_limit_mid_scan_stops_further_requests() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": str(i), "description": ""} for i in range(20)])
        return httpx.Response(429)

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.error == ERROR_RATE_LIMITED
    assert len(paths) == 3  # user, gist list, first gist detail only


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(404, json={}), ERROR_USER_NOT_FOUND),
        (httpx.Response(429, json={}), ERROR_RATE_LIMITED),
        (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), ERROR_RATE_LIMITED),
        (httpx.Response(503, json={}), ERROR_UNAVAILABLE),
    ],
)
def test_service_reports_error_and_audit_event(
    tmp_path: Path, response: httpx.Response, expected: str
) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_reader(lambda req: response))
    svc.create_claim("d1", "octocat")

    assert svc.verify_claim("d1", "octocat") == (False, expected)

    events = [e["event_type"] for e in storage.list_audit_events()]
    assert "identity_verification_error" in events
    assert "identity_verification_not_found" not in events


def test_service_genuine_mismatch_keeps_not_found_audit_event(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_reader(_code_absent))
    svc.create_claim("d1", "octocat")

    assert svc.verify_claim("d1", "octocat") == (False, None)

    events = [e["event_type"] for e in storage.list_audit_events()]
    assert "identity_verification_not_found" in events
    assert "identity_verification_error" not in events


def test_verification_error_message_only_for_github_failures() -> None:
    assert "not found" in verification_error_message(ERROR_USER_NOT_FOUND, "octocat")
    assert "rate-limiting" in verification_error_message(ERROR_RATE_LIMITED, "octocat")
    assert "Could not reach GitHub" in verification_error_message(ERROR_UNAVAILABLE, "octocat")
    assert verification_error_message("", "octocat") is None
    assert verification_error_message("expired", "octocat") is None


def _two_file_gist_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/users/octocat":
        return httpx.Response(200, json={"bio": ""})
    if path == "/users/octocat/gists":
        return httpx.Response(200, json=[{"id": "g1", "description": ""}])
    if path == "/gists/g1":
        files = {
            "a.txt": {"raw_url": "https://gist.test/raw/a"},
            "b.txt": {"raw_url": "https://gist.test/raw/b"},
        }
        return httpx.Response(200, json={"files": files})
    return httpx.Response(404)


def _patch_raw_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    """Route the raw gist file downloads (a separate httpx.Client) through a mock transport."""
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda *args, **kwargs: real_client(transport=httpx.MockTransport(handler))
    )


@pytest.mark.parametrize("first_file_failure", ["http_503", "network_error"])
def test_raw_failure_on_one_file_still_checks_sibling_files(
    monkeypatch: pytest.MonkeyPatch, first_file_failure: str
) -> None:
    def raw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/raw/a":
            if first_file_failure == "network_error":
                raise httpx.ConnectError("boom", request=request)
            return httpx.Response(503)
        return httpx.Response(200, text=f"token: {CODE}")

    reader = _reader(_two_file_gist_handler)
    _patch_raw_client(monkeypatch, raw_handler)

    match = reader.search_verification_code("octocat", CODE)

    assert match.found is True
    assert match.location == "gist:g1:b.txt"
    assert match.error is None


def test_raw_failure_without_any_match_is_error_not_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    def raw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/raw/a":
            return httpx.Response(503)
        return httpx.Response(200, text="nothing here")

    reader = _reader(_two_file_gist_handler)
    _patch_raw_client(monkeypatch, raw_handler)

    match = reader.search_verification_code("octocat", CODE)

    assert match.found is False
    assert match.error == ERROR_UNAVAILABLE


def test_description_match_in_later_gist_survives_rate_limit_on_earlier_gist() -> None:
    """A 429 while fetching gist g1 must not hide g2's matching description."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(
                200,
                json=[
                    {"id": "g1", "description": "nothing here"},
                    {"id": "g2", "description": f"verify {CODE}"},
                ],
            )
        return httpx.Response(429)

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is True
    assert match.location == "gist:g2:description"


def test_gists_payload_not_a_list_is_unavailable_not_code_missing() -> None:
    """Valid JSON that is not a list must not be treated as 'code not found'."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        return httpx.Response(200, json={"message": "unexpected"})

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == ERROR_UNAVAILABLE


def test_gists_list_with_only_malformed_entries_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        return httpx.Response(200, json=[None])

    match = _reader(handler).search_verification_code("octocat", CODE)
    assert match.found is False
    assert match.error == ERROR_UNAVAILABLE
