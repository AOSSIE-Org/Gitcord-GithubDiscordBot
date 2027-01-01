"""Tests for invalid JSON and malformed payload guards in GitHubRestAdapter search and permission methods."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.rest import GitHubPaginationError, GitHubRestAdapter


def _make_response(status_code: int, *, payload: object = None, json_exc: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = payload
    return resp


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("missing json")],
)
def test_search_pull_requests_for_author_raises_on_invalid_json(json_exc: Exception) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]

    with pytest.raises(GitHubPaginationError, match="unreadable JSON"):
        adapter.list_open_pull_requests_for_author("alice")


@pytest.mark.parametrize("payload", [[], None, "oops", 123, {"items": None}, {"items": {"bad": 1}}])
def test_search_pull_requests_for_author_raises_on_non_dict_or_non_list_items(
    payload: object,
) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]

    with pytest.raises(GitHubPaginationError):
        adapter.list_open_pull_requests_for_author("alice")


def test_search_pull_requests_for_author_returns_empty_list_on_valid_empty_items() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload={"items": []}))  # type: ignore[method-assign]

    assert adapter.list_open_pull_requests_for_author("alice") == []


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("missing json")],
)
def test_get_author_prs_for_inactivity_returns_none_on_invalid_json(json_exc: Exception) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]

    assert adapter.get_author_prs_for_inactivity("alice", repo="Gitcord") is None


@pytest.mark.parametrize(
    "payload",
    [[], None, "oops", 123, {"items": None}, {"items": {"bad": 1}}, {"items": [None]}],
)
def test_get_author_prs_for_inactivity_returns_none_on_non_dict(payload: object) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]

    assert adapter.get_author_prs_for_inactivity("alice", repo="Gitcord") is None


def test_get_author_prs_for_inactivity_returns_empty_list_on_empty_search() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload={"items": []}))  # type: ignore[method-assign]

    assert adapter.get_author_prs_for_inactivity("alice", repo="Gitcord") == []


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("missing json")],
)
def test_check_user_permission_returns_none_on_invalid_json(json_exc: Exception) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]

    assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "alice") is None


@pytest.mark.parametrize("payload", [[], None, "oops", {"user": {"permissions": ["admin"]}}])
def test_check_user_permission_returns_none_on_malformed_payload(payload: object) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]

    assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "alice") is None


def test_check_user_permission_returns_permission_on_valid_dict() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload={"permission": "Maintain"}))  # type: ignore[method-assign]

    assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "alice") == "maintain"
