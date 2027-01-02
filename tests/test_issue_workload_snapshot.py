"""Verify workload completeness against paginated, mocked GitHub responses."""

from unittest.mock import MagicMock

import httpx
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.config.models import RepoFilterConfig


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr("ghdcbot.config.loader._ACTIVE_CONFIG", None)
    with GitHubRestAdapter(org="org", token="fake", api_base="https://api.github.com") as reader:
        yield reader


def response(payload, *, next_page=False, status=200):
    headers = {"Link": '<https://api.github.com/next?page=2>; rel="next"'} if next_page else {}
    return httpx.Response(status, json=payload, headers=headers)


def repo(name):
    return {"name": name, "owner": {"login": "org"}}


def test_complete_snapshot_paginates_filters_repos_and_excludes_prs(adapter, monkeypatch):
    monkeypatch.setattr(
        "ghdcbot.adapters.github.rest._load_repo_filter",
        lambda: RepoFilterConfig(mode="allow", names=["r"]),
    )
    adapter._request_with_status = MagicMock(return_value=response([repo("r"), repo("excluded")]))
    adapter._request = MagicMock(
        side_effect=[
            response(
                [
                    {"number": 1, "assignees": [{"login": "Alice"}]},
                    {"number": 2, "pull_request": {}, "assignees": [{"login": "bob"}]},
                ],
                next_page=True,
            ),
            response([{"number": 3, "assignees": []}]),
        ]
    )
    issues, incomplete, failed = adapter.list_open_issues_with_status()
    assert [i["number"] for i in issues] == [1, 3]
    assert issues[0]["assignees"] == [{"login": "Alice"}]
    assert incomplete is False
    assert failed == frozenset()
    assert adapter.get_successful_issue_listing_repos() == {"r"}
    assert adapter.get_failed_issue_listing_repos() == set()
    adapter._request_with_status.assert_called_once()
    assert adapter._request.call_count == 2
    assert all(c.args[1] == "/repos/org/r/issues" for c in adapter._request.call_args_list)


@pytest.mark.parametrize("failure", ["http", "invalid_json", "non_array", "transport"])
def test_partial_issue_pages_preserve_results_and_mark_snapshot_incomplete(adapter, failure):
    adapter._request_with_status = MagicMock(return_value=response([repo("r"), repo("healthy")]))
    bad_page = {
        "http": response({}, status=500),
        "invalid_json": httpx.Response(200, content=b"not json"),
        "non_array": response({"message": "unexpected"}),
        "transport": None,
    }[failure]
    adapter._request = MagicMock(
        side_effect=[
            response([{"number": 1}], next_page=True),
            bad_page,
            response([{"number": 2}]),
        ]
    )
    issues, incomplete, failed = adapter.list_open_issues_with_status()
    assert [(i["repo"], i["number"]) for i in issues] == [("r", 1), ("healthy", 2)]
    assert incomplete is True
    assert failed == frozenset({"r"})
    assert adapter.get_successful_issue_listing_repos() == {"healthy"}
    assert adapter.get_failed_issue_listing_repos() == {"r"}


def test_discovery_failure_marks_partial_snapshot_and_next_call_recovers(adapter):
    adapter._request_with_status = MagicMock(return_value=response([repo("r")], next_page=True))
    adapter._request = MagicMock(
        side_effect=[
            response({}, status=500),
            response([{"number": 1}]),
        ]
    )
    issues, incomplete, failed = adapter.list_open_issues_with_status()
    assert len(issues) == 1
    assert incomplete is True
    assert failed == frozenset({"*"})

    # A previous failure or concurrent PR scan must not taint this call's result.
    adapter._repo_listing_incomplete = True
    adapter._pr_listing_incomplete = True
    adapter._failed_issue_listing_repos = {"stale"}
    adapter._request_with_status = MagicMock(return_value=response([repo("r")]))
    adapter._request = MagicMock(return_value=response([{"number": 1}]))
    issues, incomplete, failed = adapter.list_open_issues_with_status()
    assert len(issues) == 1
    assert incomplete is False
    assert failed == frozenset()
    assert adapter.get_failed_issue_listing_repos() == set()
    assert adapter._repo_listing_incomplete is True
    assert adapter._pr_listing_incomplete is True


def test_empty_org_is_a_complete_snapshot(adapter):
    adapter._request_with_status = MagicMock(return_value=response([]))
    adapter._request = MagicMock()
    assert adapter.list_open_issues_with_status() == ([], False, frozenset())
    adapter._request.assert_not_called()


def test_discovery_http_failure_is_not_an_empty_success(adapter):
    adapter._request_with_status = MagicMock(return_value=response({}, status=500))
    assert adapter.list_open_issues_with_status() == ([], True, frozenset({"*"}))


def test_legacy_listing_still_tracks_failed_and_successful_repos(adapter):
    adapter._list_repos = MagicMock(return_value=[repo("r"), repo("healthy")])
    adapter._request = MagicMock(side_effect=[response({}, status=500), response([{"number": 1}])])
    assert [i["repo"] for i in adapter.list_open_issues()] == ["healthy"]
    assert adapter.get_successful_issue_listing_repos() == {"healthy"}
    assert adapter.get_failed_issue_listing_repos() == {"r"}
