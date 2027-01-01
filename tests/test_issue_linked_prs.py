from unittest.mock import Mock

import httpx
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.engine.issue_list import format_single_issue_entry


def _adapter(response):
    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._api_base = "https://api.github.com"
    adapter._client = Mock()
    adapter._logger = Mock()
    adapter._client.post.return_value.json.return_value = response
    return adapter


def _pr(number, repo="org/project", state="OPEN"):
    return {
        "number": number,
        "repository": {"nameWithOwner": repo},
        "url": f"https://github.com/{repo}/pull/{number}",
        "author": {"login": "alice"},
        "state": state,
    }


def _issue(number, prs):
    return {
        "number": number,
        "repository": {"nameWithOwner": "Org/Project"},
        "closedByPullRequestsReferences": {"nodes": prs},
    }


def test_batch_keeps_only_open_prs_from_selected_repository():
    nodes = [
        _issue(5, [_pr(6, "org/other"), _pr(7, state="CLOSED"), _pr(8)]),
        None,
        _issue(1, []),
    ]
    adapter = _adapter({"data": {"nodes": nodes}})
    ids = ["A", "B", "C"]
    result = adapter.linked_open_prs("org", "project", ids)
    assert result == {1: [], 5: [_pr(8)]}
    adapter._client.post.assert_called_once()
    args = adapter._client.post.call_args
    assert args.args[0] == "https://api.github.com/graphql"
    assert args.kwargs["json"]["variables"] == {"ids": ids}


@pytest.mark.parametrize("payload", [None, {"errors": [{}]}, {"data": {"nodes": None}}])
def test_missing_graphql_results_preserve_plain_output(payload):
    assert _adapter(payload).linked_open_prs("org", "project", ["A"]) == {}


def test_timeout_and_enterprise_endpoint():
    adapter = _adapter(None)
    adapter._api_base = "https://git.example.org/api/v3/"
    adapter._client.post.side_effect = httpx.ReadTimeout("timeout")
    assert adapter.linked_open_prs("org", "project", ["A"]) == {}
    assert adapter._client.post.call_args.args[0] == "https://git.example.org/api/graphql"


def test_linked_pr_line_is_bounded_and_tolerates_missing_author():
    issue = {"number": 1, "title": "Example"}
    plain = format_single_issue_entry(issue, "org", "project")
    assert len(plain) == 2
    issue["linked_prs"] = [_pr(2), {**_pr(3), "author": None}, _pr(4), _pr(5)]
    lines = format_single_issue_entry(issue, "org", "project")
    assert lines[:2] == plain
    assert "[#2](<https://github.com/org/project/pull/2>) by alice" in lines[2]
    assert "[#3]" in lines[2] and "[#4]" in lines[2]
    assert "[#5]" not in lines[2]
