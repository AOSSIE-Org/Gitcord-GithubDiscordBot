"""Tests for JSON/dict guards in GitHubRestAdapter.get_pull_request and get_issue."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter


def _make_response(status_code: int, payload: object = None, json_exc: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = payload
    return resp


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("bad attr")],
)
def test_get_pull_request_returns_none_on_invalid_json(json_exc: Exception) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]
    assert adapter.get_pull_request("AOSSIE-Org", "Gitcord", 1) is None


@pytest.mark.parametrize("payload", [[], None, "pr", 123])
def test_get_pull_request_returns_none_on_non_dict_payload(payload: object) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    assert adapter.get_pull_request("AOSSIE-Org", "Gitcord", 1) is None


def test_get_pull_request_returns_dict_on_valid_payload() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    expected = {"number": 1, "title": "Fix"}
    adapter._request = MagicMock(return_value=_make_response(200, payload=expected))  # type: ignore[method-assign]
    assert adapter.get_pull_request("AOSSIE-Org", "Gitcord", 1) == expected


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("bad attr")],
)
def test_get_issue_returns_none_on_invalid_json(json_exc: Exception) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]
    assert adapter.get_issue("AOSSIE-Org", "Gitcord", 2) is None


@pytest.mark.parametrize("payload", [[], None, "issue", 456])
def test_get_issue_returns_none_on_non_dict_payload(payload: object) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    assert adapter.get_issue("AOSSIE-Org", "Gitcord", 2) is None


def test_get_issue_returns_dict_on_valid_payload() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    expected = {"number": 2, "title": "Issue"}
    adapter._request = MagicMock(return_value=_make_response(200, payload=expected))  # type: ignore[method-assign]
    assert adapter.get_issue("AOSSIE-Org", "Gitcord", 2) == expected
