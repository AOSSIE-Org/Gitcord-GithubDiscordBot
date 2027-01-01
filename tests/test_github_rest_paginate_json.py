"""Tests for JSON/list guards in GitHubRestAdapter pagination and repo listing."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.rest import GitHubPaginationError, GitHubRestAdapter


def _make_response(status_code: int, payload: object = None, json_exc: Exception | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {}
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = payload
    return resp


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("bad attr")],
)
def test_paginate_marks_incomplete_on_invalid_json_when_not_raising(
    json_exc: Exception,
) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._ingesting_repo = "Gitcord"
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]
    assert list(adapter._paginate("/repos/AOSSIE-Org/Gitcord/issues", {})) == []
    assert "Gitcord" in adapter._sync_incomplete_repos


@pytest.mark.parametrize(
    "json_exc",
    [ValueError("bad json"), TypeError("bad type"), AttributeError("bad attr")],
)
def test_paginate_raises_pagination_error_on_invalid_json_when_strict(
    json_exc: Exception,
) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=json_exc))  # type: ignore[method-assign]
    with pytest.raises(GitHubPaginationError, match="invalid JSON"):
        list(adapter._paginate("/repos/AOSSIE-Org/Gitcord/issues", {}, raise_on_error=True))


def test_paginate_from_page_marks_repo_listing_incomplete_on_invalid_json() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=ValueError("bad")))  # type: ignore[method-assign]
    assert list(adapter._paginate_from_page("/orgs/AOSSIE-Org/repos", {}, start_page=2)) == []
    assert adapter._repo_listing_incomplete is True


def test_paginate_from_page_raises_pagination_error_on_invalid_json_when_strict() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request = MagicMock(return_value=_make_response(200, json_exc=ValueError("bad")))  # type: ignore[method-assign]
    with pytest.raises(GitHubPaginationError, match="invalid JSON"):
        list(
            adapter._paginate_from_page(
                "/orgs/AOSSIE-Org/repos", {}, start_page=2, raise_on_error=True
            )
        )


@pytest.mark.parametrize("payload", [{"message": "oops"}, None, "not-a-list"])
def test_list_repos_from_path_marks_incomplete_on_non_list_or_invalid_json(
    payload: object,
) -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request_with_status = MagicMock(return_value=_make_response(200, payload=payload))  # type: ignore[method-assign]
    repos, status = adapter._list_repos_from_path("/orgs/AOSSIE-Org/repos")
    assert repos == []
    assert status == 200
    assert adapter._repo_listing_incomplete is True


def test_list_repos_from_path_marks_incomplete_on_invalid_json() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request_with_status = MagicMock(  # type: ignore[method-assign]
        return_value=_make_response(200, json_exc=ValueError("bad"))
    )
    repos, status = adapter._list_repos_from_path("/orgs/AOSSIE-Org/repos")
    assert repos == []
    assert status == 200
    assert adapter._repo_listing_incomplete is True


def test_list_all_org_repo_names_raises_on_invalid_json_and_non_list() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    adapter._request_with_status = MagicMock(  # type: ignore[method-assign]
        return_value=_make_response(200, json_exc=ValueError("bad"))
    )
    with pytest.raises(RuntimeError, match="Could not list repositories"):
        adapter.list_all_org_repo_names()

    adapter._request_with_status = MagicMock(  # type: ignore[method-assign]
        return_value=_make_response(200, payload={"message": "not-a-list"})
    )
    with pytest.raises(RuntimeError, match="Could not list repositories"):
        adapter.list_all_org_repo_names()


def test_list_all_org_repo_names_raises_on_incomplete_second_page_and_ignores_stale_flag() -> None:
    adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
    page1 = _make_response(200, payload=[{"name": "Agora", "archived": False}])
    page1.headers = {"Link": '<https://api.github.com/orgs/AOSSIE-Org/repos?page=2>; rel="next"'}
    page2_bad = _make_response(200, json_exc=ValueError("bad page 2"))
    adapter._request_with_status = MagicMock(return_value=page1)  # type: ignore[method-assign]
    adapter._request = MagicMock(return_value=page2_bad)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Could not list repositories"):
        adapter.list_all_org_repo_names()

    # A subsequent complete call succeeds even though _repo_listing_incomplete was set earlier.
    clean_page1 = _make_response(200, payload=[{"name": "Agora", "archived": False}])
    clean_page1.headers = {}
    adapter._request_with_status = MagicMock(return_value=clean_page1)  # type: ignore[method-assign]
    assert adapter.list_all_org_repo_names() == ["Agora"]
