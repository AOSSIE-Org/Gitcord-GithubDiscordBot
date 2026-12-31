from unittest.mock import Mock

import httpx
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter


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
        "closedByPullRequestsReferences": {"nodes": prs, "pageInfo": {"hasNextPage": False}},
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


def test_recent_comments_bound_and_repository_filter():
    comments = [{"body": str(n)} for n in range(11)]
    node = {**_issue(3, []), "comments": {"nodes": comments}}
    other = {**node, "number": 4, "repository": {"nameWithOwner": "org/other"}}
    adapter = _adapter({"data": {"nodes": [node, other, None]}})
    assert adapter.recent_issue_comments("org", "project", list("abcdef")) == {3: comments[-10:]}
    adapter._client.post.assert_called_once()
    request = adapter._client.post.call_args.kwargs["json"]
    assert request["variables"]["ids"] == list("abcde")
    assert "comments(last: 10)" in request["query"]


def test_comment_timeout_keeps_results_available():
    adapter = _adapter(None)
    adapter._client.post.side_effect = httpx.ReadTimeout("timeout")
    assert adapter.recent_issue_comments("org", "project", ["A"]) == {}


@pytest.mark.parametrize("more", [True, False])
def test_cross_repo_page_only_confirms_no_local_pr_when_complete(more):
    issue = _issue(5, [_pr(n, "org/other") for n in range(1, 4)])
    issue["closedByPullRequestsReferences"]["pageInfo"] = {"hasNextPage": more}
    adapter = _adapter({"data": {"nodes": [issue]}})
    result = adapter.linked_open_prs("org", "project", ["A"])
    assert result == ({} if more else {5: []})
    adapter._client.post.assert_called_once()
    assert "hasNextPage" in adapter._client.post.call_args.kwargs["json"]["query"]


def test_confirmed_open_pr_still_excludes_issue_when_more_links_exist():
    issue = _issue(5, [_pr(8), _pr(9, "org/other"), _pr(10, "org/other")])
    issue["closedByPullRequestsReferences"]["pageInfo"] = {"hasNextPage": True}
    adapter = _adapter({"data": {"nodes": [issue]}})
    assert adapter.linked_open_prs("org", "project", ["A"]) == {5: [_pr(8)]}
