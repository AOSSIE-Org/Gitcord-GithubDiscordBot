"""Tests for GitHubIdentityReader defensive JSON and payload-type handling."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.identity import GitHubIdentityReader


def _resp(status_code: int = 200, *, json_value=None, json_exc: Exception | None = None) -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    if json_exc is not None:
        r.json.side_effect = json_exc
    else:
        r.json.return_value = json_value
    return r


def test_search_verification_code_raises_unavailable_on_unreadable_json() -> None:
    client = MagicMock()
    client.request.side_effect = [
        _resp(200, json_exc=ValueError("bad json in bio")),
        _resp(200, json_exc=ValueError("bad json in gists")),
    ]
    reader = GitHubIdentityReader(token="fake")
    reader._client = client

    with pytest.raises(RuntimeError, match="unreadable payload"):
        reader.search_verification_code("alice", "CODE123")


def test_search_verification_code_raises_when_gist_entry_unreadable_and_no_match() -> None:
    client = MagicMock()
    client.request.side_effect = [
        _resp(200, json_value={"bio": "no code here"}),
        _resp(200, json_value=["not-a-dict", {"id": "g1", "description": "no match"}]),
        _resp(200, json_value={"files": {}}),
    ]
    reader = GitHubIdentityReader(token="fake")
    reader._client = client

    with pytest.raises(RuntimeError, match="unreadable payload"):
        reader.search_verification_code("alice", "CODE123")


def test_search_verification_code_keeps_searching_readable_gists_and_returns_match() -> None:
    client = MagicMock()
    client.request.side_effect = [
        _resp(200, json_value=["unexpected-list"]),  # _fetch_bio non-dict (unreadable)
        _resp(
            200,
            json_value=[
                "not-a-dict",
                {"id": "g1", "description": "no match"},
                {"id": "g2", "description": "has CODE123 here"},
            ],
        ),
        _resp(200, json_exc=ValueError("bad gist detail json")),  # g1 detail
    ]
    reader = GitHubIdentityReader(token="fake")
    reader._client = client

    match = reader.search_verification_code("alice", "CODE123")
    assert match.found is True
    assert match.location == "gist:g2:description"
