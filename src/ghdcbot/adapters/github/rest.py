from __future__ import annotations

import logging
import random
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client, token_mint_deadline
from ghdcbot.config.loader import get_active_config
from ghdcbot.config.models import RepoFilterConfig
from ghdcbot.core.models import ContributionEvent


@dataclass(frozen=True)
class RateLimitStatus:
    remaining: int | None
    reset_at: datetime | None


class ReviewThreadList(list):
    """List of review threads with pagination completeness metadata."""

    def __init__(
        self, iterable=(), *, truncated: bool = False, incomplete: bool = False
    ) -> None:
        super().__init__(iterable)
        is_inc = bool(truncated or incomplete)
        self.truncated = is_inc
        self.incomplete = is_inc


class ReviewList(list):
    """List of pull request reviews with pagination completeness metadata."""

    def __init__(
        self, iterable=(), *, incomplete: bool = False, truncated: bool = False
    ) -> None:
        super().__init__(iterable)
        is_inc = bool(incomplete or truncated)
        self.incomplete = is_inc
        self.truncated = is_inc


class ReviewRequestList(list):
    """List of review request PRs with search completeness status."""

    def __init__(self, iterable: Iterable[dict] = (), *, incomplete: bool = False) -> None:
        super().__init__(iterable)
        self.incomplete = incomplete


_GITHUB_RETRY_MAX_ATTEMPTS = 4
_GITHUB_RETRY_BACKOFF_SECONDS = (1.0, 2.0, 4.0)
_GITHUB_TRANSIENT_STATUS_CODES = frozenset({502, 503, 504})
_GITHUB_MAX_RATE_LIMIT_RECOVERIES = 10
_GITHUB_MIN_RATE_LIMIT_SLEEP_SECONDS = 1.0
_GITHUB_DEFAULT_429_RETRY_AFTER_SECONDS = 60.0
_GRAPHQL_MAX_REVIEW_THREADS_PAGES = 10
_GRAPHQL_MAX_THREAD_COMMENTS_PAGES = 5


def _github_retry_sleep_seconds(failed_attempt: int) -> float:
    """Backoff before the next attempt after failed_attempt (1-indexed)."""
    if 1 <= failed_attempt <= len(_GITHUB_RETRY_BACKOFF_SECONDS):
        base = _GITHUB_RETRY_BACKOFF_SECONDS[failed_attempt - 1]
    else:
        base = _GITHUB_RETRY_BACKOFF_SECONDS[-1]
    return base + random.uniform(0, 0.5)


def _is_rate_limit_exhausted(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    rate_limit = _parse_rate_limit(response.headers)
    if rate_limit.remaining == 0:
        return True
    # Secondary rate limits often keep remaining > 0 but send Retry-After.
    return bool(str(response.headers.get("Retry-After") or "").strip())


def _rate_limit_reset_timestamp(headers: dict) -> int | None:
    reset = headers.get("X-RateLimit-Reset")
    if reset is None:
        return None
    reset_str = str(reset).strip()
    if not reset_str.isdigit():
        return None
    return int(reset_str)


def _rate_limit_sleep_seconds(
    headers: dict, *, status_code: int | None = None
) -> float | None:
    retry_after = headers.get("Retry-After")
    if retry_after is not None:
        retry_str = str(retry_after).strip()
        try:
            return max(float(retry_str), _GITHUB_MIN_RATE_LIMIT_SLEEP_SECONDS)
        except ValueError:
            pass
    reset_ts = _rate_limit_reset_timestamp(headers)
    if reset_ts is not None:
        sleep_seconds = reset_ts - time.time()
        if sleep_seconds < 0:
            sleep_seconds = 0.0
        return max(sleep_seconds, _GITHUB_MIN_RATE_LIMIT_SLEEP_SECONDS)
    if status_code == 429:
        return _GITHUB_DEFAULT_429_RETRY_AFTER_SECONDS
    return None


_GITHUB_SEARCH_MAX_PAGES = 5


def _build_author_pr_search_queries(query: str) -> list[str]:
    """Return Search API queries for author PR listing.

    Repo allow/deny lists are applied to results in Python. Embedding ``repo:`` OR
    groups in the query is unreliable on GitHub's issue search (parenthesized
    ``repo:a OR repo:b`` often returns empty or incomplete hits), and truncating
    long allowlists silently drops repos such as Gitcord.
    """
    return [query]


def _append_repo_search_qualifiers(
    query: str,
    *,
    org: str,
    allowed_names: set[str] | None,
    denied_names: set[str],
) -> str:
    """Backward-compatible no-op; allow/deny filtering happens on search results."""
    _ = (org, allowed_names, denied_names)
    return query


class GitHubPaginationError(RuntimeError):
    """Raised when GitHub pagination encounters an HTTP or network error."""


class GitHubReadError(RuntimeError):
    """Raised when a strict read-only GitHub API call fails or hits rate limits."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.rate_limited = rate_limited


class PartialCheckRuns(list):
    """List subclass marking check runs from an incomplete paginated fetch."""

    is_incomplete: bool = True


class GitHubRestAdapter:
    def __init__(self, token: str | Callable[[], str], org: str, api_base: str) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._org = org
        self._token = token
        self._api_base = api_base
        self._last_repo_count: int | None = None
        self._sync_cached_repos: list[dict] | None = None
        self._sync_request_count = 0
        self._sync_repos_processed = 0
        # Repos whose event discovery hit a fetch failure during the current sync. The
        # orchestrator must not advance the sync cursor past these repos' events.
        self._sync_incomplete_repos: set[str] = set()
        # Page reads that failed; callers compare it before and after a fetch to see if it was cut short.
        self._ingestion_failure_count = 0
        # True when the org repo listing was cut short, so some repos were never ingested.
        self._repo_listing_incomplete = False
        self._repo_names_lock = threading.Lock()
        self._repo_listing_lock = threading.RLock()
        self._strict_rl_lock = threading.Lock()
        self._pr_listing_incomplete = False
        self._ingesting_repo: str | None = None
        self._successful_issue_listing_repos: set[str] = set()
        self._failed_issue_listing_repos: set[str] = set()
        self._deadline_local = threading.local()
        self._client = build_github_httpx_client(token, api_base=api_base, timeout=30.0)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GitHubRestAdapter":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def sync_request_count(self) -> int:
        return self._sync_request_count

    @property
    def sync_repos_processed(self) -> int:
        return self._sync_repos_processed

    @property
    def sync_incomplete_repos(self) -> frozenset[str]:
        """Repo names whose last ``list_contributions`` run could not read every page."""
        return frozenset(self._sync_incomplete_repos)

    @property
    def sync_repo_listing_incomplete(self) -> bool:
        """Whether the repo listing for the last sync could not be read in full."""
        return self._repo_listing_incomplete

    @property
    def pr_listing_incomplete(self) -> bool:
        """Whether the last open PR listing could not be read in full."""
        return bool(getattr(self, "_pr_listing_incomplete", False))

    def peek_repos_for_sync(self) -> int:
        self._ensure_sync_repos_cached()
        return len(self._sync_cached_repos or [])

    def _ensure_sync_repos_cached(self) -> None:
        if self._sync_cached_repos is None:
            self._repo_listing_incomplete = False
            self._sync_cached_repos = list(self._list_repos())

    def _reset_sync_tracking(self) -> None:
        self._sync_request_count = 0
        self._sync_repos_processed = 0
        self._sync_incomplete_repos = set()

    def _increment_sync_request_count(self) -> None:
        self._sync_request_count += 1

    def _get_deadline_local(self) -> threading.local:
        local = getattr(self, "_deadline_local", None)
        if local is None:
            local = threading.local()
            self._deadline_local = local
        return local

    @contextmanager
    def request_deadline(self, timeout_seconds: float | None) -> Iterator[None]:
        if timeout_seconds is None:
            yield
            return
        local = self._get_deadline_local()
        prev = getattr(local, "deadline", None)
        new_deadline = time.monotonic() + max(0.0, timeout_seconds)
        local.deadline = new_deadline if prev is None else min(prev, new_deadline)
        try:
            with token_mint_deadline(timeout_seconds):
                yield
        finally:
            local.deadline = prev

    def _remaining_deadline_seconds(self) -> float | None:
        local = getattr(self, "_deadline_local", None)
        deadline = getattr(local, "deadline", None) if local is not None else None
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def _sleep_within_deadline(self, sleep_seconds: float, path: str) -> bool:
        remaining = self._remaining_deadline_seconds()
        if remaining is not None and sleep_seconds > remaining:
            self._logger.warning(
                "GitHub request aborted: retry sleep exceeds command deadline",
                extra={"path": path, "sleep_seconds": sleep_seconds, "remaining_seconds": remaining},
            )
            return False
        time.sleep(sleep_seconds)
        return True

    def list_contributions(
        self,
        since: datetime,
        repo_since: Mapping[str, datetime] | None = None,
    ) -> Iterable[ContributionEvent]:
        """Yield contribution events since ``since``.

        ``repo_since`` maps a repo name to an earlier timestamp to re-read that repo from,
        used to retry repos whose previous ingestion was incomplete. Repos that could not
        be fully read this run are reported via ``sync_incomplete_repos``.
        """
        self._reset_sync_tracking()
        self._ensure_sync_repos_cached()
        repos = self._sync_cached_repos or []
        self._logger.info(
            "Starting GitHub ingestion",
            extra={"org": self._org, "since": since.isoformat(), "repos_total": len(repos)},
        )
        try:
            held = repo_since or {}
            for repo in repos:
                repo_start = min(since, held.get(repo["name"], since))
                yield from self._ingest_repo(repo, repo_start)
                self._sync_repos_processed += 1
        finally:
            self._sync_cached_repos = None

    def list_open_issues(self) -> Iterable[dict]:
        self._successful_issue_listing_repos = set()
        self._failed_issue_listing_repos = set()
        for repo in self._list_repos():
            yield from self._list_repo_open_issues(repo)

    def get_successful_issue_listing_repos(self) -> set[str]:
        """Return repository names whose open issues were listed successfully."""
        return set(getattr(self, "_successful_issue_listing_repos", set()))

    def get_failed_issue_listing_repos(self) -> set[str]:
        """Return repository names whose open issues listing failed."""
        return set(getattr(self, "_failed_issue_listing_repos", set()))

    def invalidate_repo_cache(self) -> None:
        """Explicitly invalidate the repository cache (e.g. after config changes)."""
        self._repo_names_cache = None

    def list_org_repo_names(self) -> list[str]:
        """Return a list of repo names in the org (for slash command autocomplete)."""
        lock = getattr(self, "_repo_names_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._repo_names_lock = lock

        if not lock.acquire(blocking=False):
            cached = getattr(self, "_repo_names_cache", None)
            if cached is not None:
                return list(cached[1])
            return []

        try:
            now = time.monotonic()

            # Check cache
            if hasattr(self, "_repo_names_cache") and self._repo_names_cache is not None:
                cache_time, cached_names = self._repo_names_cache
                if now - cache_time < getattr(self, "_repo_names_cache_ttl", 60.0):
                    return cached_names

            repos, current_incomplete = self._list_repos_with_status(sticky=True)
            names = [r["name"] for r in repos if isinstance(r, dict) and "name" in r]

            # Save to cache only when this repo discovery call succeeded in full
            if not current_incomplete:
                self._repo_names_cache_ttl = 60.0
                self._repo_names_cache = (now, names)
            return names
        finally:
            lock.release()

    def list_all_org_repo_names(self) -> list[str]:
        """Return every non-archived org repo name, ignoring the repos allow/deny filter.

        Used by /pr-channel, which must be able to connect repos not yet on the allowlist.
        Raises RuntimeError when GitHub does not return a complete repo list.
        """
        repos, status, incomplete = self._list_repos_from_path_with_status(
            f"/orgs/{self._org}/repos"
        )
        if status != 200 or incomplete:
            raise RuntimeError(f"Could not list repositories for {self._org} (status {status})")
        return [
            str(r["name"])
            for r in repos
            if isinstance(r, dict) and r.get("name") and not r.get("archived")
        ]

    def _list_repos_with_status(self, *, sticky: bool = False) -> tuple[list[dict], bool]:
        """List configured repositories and return (repos, incomplete) using call-local state."""
        if "_list_repos" in self.__dict__:
            return list(self._list_repos()), False

        def _fetch_path(path: str) -> tuple[list[dict], int | None, bool]:
            if "_list_repos_from_path" in self.__dict__:
                r_list, r_status = self._list_repos_from_path(path)
                return r_list, r_status, False
            return self._list_repos_from_path_with_status(path)

        repos, status, incomplete = _fetch_path(f"/orgs/{self._org}/repos")
        if status == 200 and not repos:
            self._logger.info("Organization has no repositories yet", extra={"org": self._org})
        user_fallback = _load_user_fallback()
        if user_fallback and status in {401, 403}:
            self._logger.info("Falling back to user repositories (not an org member)")
            repos, _, incomplete = _fetch_path("/user/repos")
        self._last_repo_count = len(repos)
        if not repos:
            self._logger.warning("No repositories discovered", extra={"org": self._org})

        filtered = _apply_repo_filter(repos, _load_repo_filter(), self._logger)
        if not filtered:
            self._logger.warning(
                "All repositories filtered out; skipping ingestion",
                extra={"org": self._org},
            )
        if sticky and incomplete:
            lock = getattr(self, "_repo_listing_lock", None)
            if lock is None:
                lock = threading.RLock()
                self._repo_listing_lock = lock
            with lock:
                self._repo_listing_incomplete = True
        return list(filtered), incomplete

    def list_open_pull_requests_with_status(
        self, *, repo: str | None = None
    ) -> tuple[list[dict], bool, frozenset[str]]:
        """List open PRs and return (prs, incomplete, incomplete_repos) using request-local state."""
        repos, repo_discovery_incomplete = self._list_repos_with_status()
        if repo is not None:
            clean_repo = repo.strip().lower()
            matching = [
                r
                for r in repos
                if str(r.get("name") or "").strip().lower() == clean_repo
            ]
            if not matching:
                if repo_discovery_incomplete:
                    return [], True, frozenset({"*"})
                return [], False, frozenset()
            all_prs: list[dict] = []
            incomplete = False
            for target_repo in matching:
                repo_prs, repo_incomplete = self._list_repo_open_prs_with_status(target_repo)
                all_prs.extend(repo_prs)
                if repo_incomplete:
                    incomplete = True
            return (
                all_prs,
                incomplete,
                frozenset({clean_repo}) if incomplete else frozenset(),
            )

        incomplete = False
        incomplete_repos: set[str] = set()
        if repo_discovery_incomplete:
            incomplete = True
            incomplete_repos.add("*")
        all_prs = []
        for target_repo in repos:
            repo_prs, repo_incomplete = self._list_repo_open_prs_with_status(target_repo)
            all_prs.extend(repo_prs)
            if repo_incomplete:
                incomplete = True
                repo_name = str(target_repo.get("name") or "").strip().lower()
                if repo_name:
                    incomplete_repos.add(repo_name)
        return all_prs, incomplete, frozenset(incomplete_repos)

    def list_open_pull_requests(self) -> Iterable[dict]:
        prs, incomplete, _ = self.list_open_pull_requests_with_status()
        self._pr_listing_incomplete = incomplete
        return prs

    def list_open_pull_requests_for_author(self, github_user: str) -> list[dict]:
        """List open PRs by one author via Search API (avoids scanning every repo).

        Results are limited to the configured org and filtered by the active repo
        allowlist/denylist when present. Shape matches ``list_open_pull_requests``.
        """
        return self._search_pull_requests_for_author(
            github_user,
            query_extra="is:open",
            include_status=False,
            log_label="open PRs",
        )

    def list_pull_requests_for_author(
        self, github_user: str, *, repo: str | None = None
    ) -> list[dict]:
        """List recent PRs (open/merged/closed) for one author via Search API.

        Newest-updated first. Each item includes ``status``: open | merged | closed.
        Scoped to the configured org and active repo allowlist/denylist.
        When ``repo`` is set, search is limited to that repository name.
        """
        return self._search_pull_requests_for_author(
            github_user,
            query_extra="",
            include_status=True,
            log_label="PRs",
            sort="updated",
            order="desc",
            repo=repo,
        )

    def list_review_requests_for_user(
        self,
        github_user: str,
        *,
        repo: str | None = None,
        timeout_seconds: float | None = None,
    ) -> ReviewRequestList:
        """List open PRs requesting review from github_user via GitHub Search API.

        Results are limited to the configured org and filtered by active repo
        allowlist/denylist. When ``repo`` is set, search is limited to that repository.
        When ``timeout_seconds`` is set, requests and retry/rate-limit waits abort if
        the deadline would be exceeded.
        """
        with self.request_deadline(timeout_seconds):
            return self._list_review_requests_for_user_impl(github_user, repo=repo)

    def _list_review_requests_for_user_impl(
        self, github_user: str, *, repo: str | None = None
    ) -> ReviewRequestList:
        user = (github_user or "").strip()
        if not user:
            return ReviewRequestList([])

        repo_filter = _load_repo_filter()
        allowed_names: set[str] | None = None
        denied_names: set[str] = set()
        if repo_filter is not None:
            names = {name.strip() for name in repo_filter.names if name and name.strip()}
            if repo_filter.mode == "allow":
                allowed_names = names
            else:
                denied_names = names

        allowed_lower = (
            {n.lower() for n in allowed_names} if allowed_names is not None else None
        )
        denied_lower = {n.lower() for n in denied_names}

        repo_name = (repo or "").strip()
        if repo_name:
            if repo_name in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", repo_name):
                return ReviewRequestList([])
            if allowed_lower is not None and repo_name.lower() not in allowed_lower:
                return ReviewRequestList([])
            if repo_name.lower() in denied_lower:
                return ReviewRequestList([])
            scope = f"repo:{self._org}/{repo_name}"
        else:
            scope = f"org:{self._org}"

        query = f"is:pr is:open review-requested:{user} {scope}"
        queries = _build_author_pr_search_queries(query)

        results: list[dict] = []
        seen: set[tuple[str, object]] = set()

        def _execute_search(q: str) -> tuple[list[dict], bool]:
            page = 1
            items_found: list[dict] = []
            capped = False
            while page <= _GITHUB_SEARCH_MAX_PAGES:
                params: dict[str, str | int] = {
                    "q": q,
                    "sort": "created",
                    "order": "asc",
                    "per_page": 100,
                    "page": page,
                }
                response = self._request("GET", "/search/issues", params=params)
                if response is None or response.status_code != 200:
                    status_code = response.status_code if response is not None else "no_response"
                    self._logger.warning(
                        "GitHub search failed for review requests",
                        extra={
                            "status_code": status_code,
                            "github_user": user,
                            "org": self._org,
                        },
                    )
                    raise RuntimeError(f"GitHub search failed for review requests (status: {status_code})")
                payload = response.json() if isinstance(response.json(), dict) else {}
                raw_total_count = payload.get("total_count")
                total_count = (
                    int(raw_total_count)
                    if not isinstance(raw_total_count, bool)
                    and isinstance(raw_total_count, (int, float))
                    else 0
                )
                incomplete_results = bool(payload.get("incomplete_results", False))
                if incomplete_results:
                    capped = True
                items = payload.get("items")
                if not isinstance(items, list) or not items:
                    break
                items_found.extend(items)
                if page == _GITHUB_SEARCH_MAX_PAGES:
                    if total_count > 0:
                        if total_count > len(items_found):
                            capped = True
                    elif len(items) == 100:
                        capped = True
                if len(items) < 100:
                    break
                page += 1
            return items_found, capped

        def _ingest_items(items: list[dict]) -> None:
            for item in items:
                if not isinstance(item, dict):
                    continue
                r_name = _repo_name_from_search_issue(item, self._org)
                if not r_name:
                    continue
                repo_key = r_name.lower()
                if allowed_lower is not None and repo_key not in allowed_lower:
                    continue
                if repo_key in denied_lower:
                    continue
                dedupe_key = (r_name, item.get("number"))
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                pr_user = item.get("user") if isinstance(item.get("user"), dict) else {}
                pr_num = item.get("number")
                row: dict = {
                    "repo": r_name,
                    "number": pr_num,
                    "author": pr_user.get("login") or "unknown",
                    "title": item.get("title") or "No title",
                    "html_url": item.get("html_url") or "",
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                    "draft": bool(item.get("draft")),
                    "requested_at": item.get("requested_at"),
                }
                results.append(row)

        search_capped = False
        for q in queries:
            q_items, q_capped = _execute_search(q)
            _ingest_items(q_items)
            if q_capped:
                search_capped = True

        # If broad org search capped and allowed repos are configured, re-run narrower
        # searches per allowed repository so that allowed repos aren't drowned out.
        if search_capped and not repo_name and allowed_names:
            results.clear()
            seen.clear()
            search_capped = False
            for target_repo in sorted(allowed_names):
                target_clean = target_repo.strip()
                if not target_clean or target_clean.lower() in denied_lower:
                    continue
                repo_query = f"is:pr is:open review-requested:{user} repo:{self._org}/{target_clean}"
                repo_queries = _build_author_pr_search_queries(repo_query)
                for rq in repo_queries:
                    rq_items, rq_capped = _execute_search(rq)
                    _ingest_items(rq_items)
                    if rq_capped:
                        search_capped = True

        # Hydrate requested_at only for the final selected PRs to avoid wasted/duplicate timeline calls.
        local = self._get_deadline_local()
        prev_cache = getattr(local, "team_membership_cache", None)
        local.team_membership_cache = {}
        hydrated_results: list[dict] = []
        has_custom_fetcher = "_fetch_active_review_requested_at" in self.__dict__
        try:
            for row in results:
                if not row.get("requested_at") and isinstance(row.get("number"), int):
                    if has_custom_fetcher:
                        req_at = self._fetch_active_review_requested_at(
                            self._org, row["repo"], row["number"], user
                        )
                        removed = False
                    else:
                        req_at, removed = self._resolve_active_review_request_status(
                            self._org, row["repo"], row["number"], user
                        )
                    if removed:
                        continue
                    row["requested_at"] = req_at or row.get("created_at")
                elif not row.get("requested_at"):
                    row["requested_at"] = row.get("created_at")
                hydrated_results.append(row)
        finally:
            local.team_membership_cache = prev_cache

        def _sort_key(r: dict) -> datetime:
            val = r.get("requested_at") or r.get("created_at")
            parsed = _parse_iso8601(val) if isinstance(val, str) else None
            return parsed or datetime.max.replace(tzinfo=UTC)

        hydrated_results.sort(key=_sort_key)
        return ReviewRequestList(hydrated_results, incomplete=search_capped)

    def _is_user_in_team(self, org: str, team_slug: str, user: str) -> bool | None:
        """Return True if active member, False if confirmed non-member (404/inactive), None on error."""
        slug = (team_slug or "").strip()
        login = (user or "").strip()
        if not org or not slug or not login:
            return False
        try:
            response = self._request(
                "GET", f"/orgs/{org}/teams/{slug}/memberships/{login}", allow_404=True
            )
            if response is None:
                return None
            if response.status_code == 404:
                return False
            if response.status_code != 200:
                return None
            payload = response.json()
            return isinstance(payload, dict) and payload.get("state") == "active"
        except Exception:  # noqa: BLE001
            return None

    def _fetch_active_review_requested_at(
        self, owner: str, repo: str, pr_number: int, user: str
    ) -> str | None:
        """Find the oldest active review_requested timestamp for user (or a matching requested_team) on a PR."""
        ts, _ = self._resolve_active_review_request_status(owner, repo, pr_number, user)
        return ts

    def _resolve_active_review_request_status(
        self, owner: str, repo: str, pr_number: int, user: str
    ) -> tuple[str | None, bool]:
        """Return (oldest_active_timestamp, affirmatively_removed) for user on a PR."""
        target = user.strip().lower()
        try:
            events = self._fetch_issue_timeline(owner, repo, pr_number, raise_on_error=True)
            active_requests: dict[str, str] = {}
            saw_matching_event = False
            local = self._get_deadline_local()
            shared_cache = getattr(local, "team_membership_cache", None)
            cache: dict[str, bool | None] = shared_cache if shared_cache is not None else {}

            def _parse_ts(ts: str) -> datetime:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

            for ev in events:
                event_type = ev.get("event")
                if event_type not in {"review_requested", "review_request_removed"}:
                    continue
                key: str | None = None
                reviewer = ev.get("requested_reviewer")
                if isinstance(reviewer, dict):
                    if (reviewer.get("login") or "").strip().lower() == target:
                        key = "user"
                elif isinstance(ev.get("requested_team"), dict):
                    slug = (ev["requested_team"].get("slug") or "").strip()
                    if slug:
                        cache_key = slug.lower()
                        if cache_key not in cache:
                            cache[cache_key] = self._is_user_in_team(owner, slug, user)
                        membership = cache[cache_key]
                        if membership is None:
                            # Inconclusive team lookup: fall back to PR created_at rather than risking stale direct timestamp
                            return None, False
                        if membership:
                            key = f"team:{cache_key}"
                if key is None:
                    continue
                saw_matching_event = True
                if event_type == "review_request_removed":
                    active_requests.pop(key, None)
                    continue
                created_at = ev.get("created_at")
                if isinstance(created_at, str) and created_at.strip():
                    ts_val = created_at.strip()
                    existing = active_requests.get(key)
                    if existing is None or _parse_ts(ts_val) > _parse_ts(existing):
                        active_requests[key] = ts_val

            if not active_requests:
                return None, saw_matching_event
            return min(active_requests.values(), key=_parse_ts), False
        except Exception:  # noqa: BLE001
            return None, False

    def _search_pull_requests_for_author(
        self,
        github_user: str,
        *,
        query_extra: str,
        include_status: bool,
        log_label: str,
        sort: str | None = None,
        order: str | None = None,
        repo: str | None = None,
    ) -> list[dict]:
        author = (github_user or "").strip()
        if not author:
            return []

        repo_filter = _load_repo_filter()
        allowed_names: set[str] | None = None
        denied_names: set[str] = set()
        if repo_filter is not None:
            names = {name.strip() for name in repo_filter.names if name and name.strip()}
            if repo_filter.mode == "allow":
                allowed_names = names
            else:
                denied_names = names

        allowed_lower = (
            {n.lower() for n in allowed_names} if allowed_names is not None else None
        )
        denied_lower = {n.lower() for n in denied_names}

        repo_name = (repo or "").strip()
        if repo_name:
            if allowed_lower is not None and repo_name.lower() not in allowed_lower:
                return []
            if repo_name.lower() in denied_lower:
                return []
            scope = f"repo:{self._org}/{repo_name}"
        else:
            scope = f"org:{self._org}"

        extra = (query_extra or "").strip()
        base_query = f"is:pr author:{author} {scope}"
        if extra:
            base_query = f"is:pr {extra} author:{author} {scope}"
        # Org/repo-scoped search; allow/deny still applied below per result.
        queries = _build_author_pr_search_queries(base_query)

        results: list[dict] = []
        seen: set[tuple[str, object]] = set()
        for query in queries:
            page = 1
            while page <= _GITHUB_SEARCH_MAX_PAGES:
                params: dict[str, str | int] = {"q": query, "per_page": 100, "page": page}
                if sort:
                    params["sort"] = sort
                if order:
                    params["order"] = order
                response = self._request(
                    "GET",
                    "/search/issues",
                    params=params,
                )
                if response is None or response.status_code != 200:
                    if response is not None:
                        self._logger.warning(
                            "GitHub search failed",
                            extra={
                                "status_code": response.status_code,
                                "github_user": author,
                                "org": self._org,
                                "log_label": log_label,
                            },
                        )
                    break
                payload = self._parse_json_dict(
                    response,
                    context="GitHub search",
                    extra={"github_user": author, "org": self._org, "log_label": log_label},
                )
                if payload is None:
                    raise GitHubPaginationError(
                        f"GitHub search returned unreadable JSON for {author}"
                    )
                items = payload.get("items")
                if not isinstance(items, list):
                    raise GitHubPaginationError(
                        f"GitHub search returned non-list items for {author}"
                    )
                if not items:
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    repo_name = _repo_name_from_search_issue(item, self._org)
                    if not repo_name:
                        continue
                    repo_key = repo_name.lower()
                    if allowed_lower is not None and repo_key not in allowed_lower:
                        continue
                    if repo_key in denied_lower:
                        continue
                    dedupe_key = (repo_name, item.get("number"))
                    if dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    user = item.get("user") if isinstance(item.get("user"), dict) else {}
                    row: dict = {
                        "repo": repo_name,
                        "number": item.get("number"),
                        "author": user.get("login") or author,
                        "title": item.get("title"),
                        "html_url": item.get("html_url"),
                        "created_at": item.get("created_at"),
                        "updated_at": item.get("updated_at"),
                    }
                    if include_status:
                        row["status"] = _pr_status_from_search_issue(item)
                    results.append(row)
                if len(items) < 100:
                    break
                page += 1
        return results

    def get_author_prs_for_inactivity(
        self, github_user: str, *, repo: str
    ) -> list[dict] | None:
        """Fetch PRs by author in a repo with title and body for inactivity checks.

        Returns list[dict] with 'number', 'title', 'body', 'created_at', 'updated_at',
        or None if GitHub search fails (to prevent false-positive inactivity flags).
        """
        author = (github_user or "").strip()
        repo_name = (repo or "").strip()
        if not author or not repo_name:
            return []

        query = f"is:pr author:{author} repo:{self._org}/{repo_name}"
        page = 1
        results: list[dict] = []
        seen: set[int] = set()

        while page <= _GITHUB_SEARCH_MAX_PAGES:
            params: dict[str, str | int] = {
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": 100,
                "page": page,
            }
            response = self._request("GET", "/search/issues", params=params)
            if response is None or response.status_code != 200:
                if response is not None:
                    self._logger.warning(
                        "GitHub search failed for author PRs in inactivity check",
                        extra={
                            "status_code": response.status_code,
                            "github_user": author,
                            "repo": repo_name,
                            "org": self._org,
                        },
                    )
                return None
            payload = self._parse_json_dict(
                response,
                context="GitHub search for author PRs in inactivity check",
                extra={"github_user": author, "repo": repo_name, "org": self._org},
            )
            if payload is None:
                return None
            items = payload.get("items")
            if not isinstance(items, list):
                return None
            if not items:
                break
            dict_items = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                dict_items += 1
                pr_num = item.get("number")
                if pr_num is None or pr_num in seen:
                    continue
                seen.add(pr_num)
                user = item.get("user") if isinstance(item.get("user"), dict) else {}
                results.append({
                    "repo": repo_name,
                    "number": pr_num,
                    "author": user.get("login") or author,
                    "title": item.get("title") or "",
                    "body": item.get("body") or "",
                    "html_url": item.get("html_url"),
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                })
            if dict_items == 0:
                return None
            if len(items) < 100:
                break
            page += 1
        return results

    def check_user_permission(self, owner: str | None, repo: str, username: str) -> str | None:
        """Check a user's permission level in a repository.

        Returns 'admin', 'maintain', 'write', 'triage', 'read', 'none', or None on error.
        """
        user = (username or "").strip()
        repo_name = (repo or "").strip()
        if not user or not repo_name:
            return None
        org = owner or self._org
        response = self._request(
            "GET",
            f"/repos/{org}/{repo_name}/collaborators/{user}/permission",
            params=None,
            allow_404=True,
        )
        if response is None:
            return None
        if response.status_code == 200:
            payload = self._parse_json_dict(
                response,
                context="GitHub permission lookup",
                extra={"org": org, "repo": repo_name, "github_user": user},
            )
            if payload is not None:
                perm = payload.get("permission")
                if isinstance(perm, str):
                    return perm.lower()
                user_info = payload.get("user")
                if isinstance(user_info, dict):
                    perms = user_info.get("permissions")
                    if isinstance(perms, dict):
                        for p in ("admin", "maintain", "push", "triage", "pull"):
                            if perms.get(p):
                                if p == "push":
                                    return "write"
                                if p == "pull":
                                    return "read"
                                return p
        elif response.status_code == 404:
            return "none"
        return None

    def _parse_json_dict(
        self,
        response: httpx.Response,
        *,
        context: str,
        extra: dict | None = None,
    ) -> dict | None:
        """Decode response JSON and ensure it is a dict, logging a warning otherwise."""
        log_extra = dict(extra or {})
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            self._logger.warning(
                f"{context} returned invalid JSON",
                extra={**log_extra, "error": str(exc)},
            )
            return None
        if not isinstance(payload, dict):
            self._logger.warning(
                f"{context} returned non-dict payload",
                extra={**log_extra, "payload_type": type(payload).__name__},
            )
            return None
        return payload

    def has_write_access(self, owner: str | None, repo: str, username: str) -> bool | None:
        """Check if user has write/maintainer access to repository.

        Returns True for admin/maintain/write, False for confirmed non-write
        (read/triage/none, 404, or empty inputs), and None when inconclusive
        (API errors or unexpected failures).
        """
        user = (username or "").strip()
        repo_name = (repo or "").strip()
        org = (owner or self._org or "").strip()
        if not user or not repo_name or not org:
            return False
        try:
            perm = self.check_user_permission(org, repo_name, user)
        except Exception as exc:  # noqa: BLE001 - treat all API transport/lookup errors as inconclusive
            self._logger.warning(
                "Failed to check repository write access",
                extra={"owner": org, "repo": repo_name, "username": user, "error": str(exc)},
            )
            return None

        if perm in {"admin", "maintain", "write"}:
            return True
        if perm in {"triage", "read", "none"}:
            return False
        return None


    def create_issue(
        self, owner: str, repo: str, title: str, body: str = "", labels: list[str] | None = None
    ) -> dict | None:
        """Create a new GitHub issue via REST API.

        Returns the created issue dict (with number, html_url, etc.) on success, None on failure.
        """
        path = f"/repos/{owner}/{repo}/issues"
        payload = {"title": title, "body": body}
        if labels:
            payload["labels"] = labels
            
        try:
            response = self._client.post(path, json=payload)
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub request failed",
                extra={"path": path, "error": str(exc)},
            )
            return None

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "GitHub rate limit nearly exhausted",
                extra={
                    "path": path,
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat() if rate_limit.reset_at else None,
                },
            )

        if response.status_code == 201:
            try:
                issue = response.json()
                self._logger.info(
                    "Issue created successfully",
                    extra={
                        "owner": owner,
                        "repo": repo,
                        "issue_number": issue.get("number"),
                    },
                )
                return issue
            except Exception:
                self._logger.warning(
                    "Issue created successfully (could not parse response)",
                    extra={"owner": owner, "repo": repo, "title": title},
                )
                return None
        else:
            error_body = ""
            try:
                error_body = (response.text or "")[:500]
            except Exception:
                pass
            self._logger.warning(
                "Issue creation failed (GitHub API non-201)",
                extra={
                    "owner": owner,
                    "repo": repo,
                    "title": title,
                    "status_code": response.status_code,
                    "error_response": error_body,
                },
            )
            return None

    def assign_issue(self, owner: str, repo: str, issue_number: int, assignee: str) -> bool:
        """Assign a GitHub issue to a user.

        Args:
            owner: Repository owner
            repo: Repository name
            issue_number: Issue number
            assignee: GitHub username to assign

        Returns:
            True if assignment succeeded, False otherwise.
        """
        # Log exact assignee being sent to GitHub
        self._logger.info(
            "Assigning issue to GitHub user",
            extra={
                "owner": owner,
                "repo": repo,
                "issue_number": issue_number,
                "assignee_exact": assignee,
                "assignee_length": len(assignee),
                "assignee_repr": repr(assignee),
            },
        )
        try:
            response = self._client.post(
                f"/repos/{owner}/{repo}/issues/{issue_number}/assignees",
                json={"assignees": [assignee]},
            )
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub request failed",
                extra={"path": f"/repos/{owner}/{repo}/issues/{issue_number}/assignees", "error": str(exc)},
            )
            return False

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "GitHub rate limit nearly exhausted",
                extra={
                    "path": f"/repos/{owner}/{repo}/issues/{issue_number}/assignees",
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat() if rate_limit.reset_at else None,
                },
            )

        if response.status_code in {200, 201}:
            # Log GitHub's response to see what assignees were actually set
            try:
                response_data = response.json()
                actual_assignees = response_data.get("assignees", [])
                assignee_logins = [
                    a.get("login", "") for a in actual_assignees if isinstance(a, dict) and a.get("login")
                ]
                assignee_logins_lower = [login.lower() for login in assignee_logins]
                if assignee.lower() not in assignee_logins_lower:
                    self._logger.warning(
                        "Assignee was silently ignored by GitHub (user may not be a collaborator or lack repository access)",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "issue_number": issue_number,
                            "requested_assignee": assignee,
                            "actual_assignees_from_github": assignee_logins,
                        },
                    )
                    return False

                self._logger.info(
                    "Issue assigned successfully",
                    extra={
                        "owner": owner,
                        "repo": repo,
                        "issue_number": issue_number,
                        "requested_assignee": assignee,
                        "actual_assignees_from_github": assignee_logins,
                        "response_assignee_count": len(assignee_logins),
                    },
                )
                return True
            except (ValueError, TypeError, AttributeError) as exc:
                self._logger.warning(
                    "Issue assignment response could not be verified",
                    extra={
                        "owner": owner,
                        "repo": repo,
                        "issue_number": issue_number,
                        "assignee": assignee,
                        "error": str(exc),
                    },
                )
                return False
        else:
            error_body = ""
            try:
                error_body = (response.text or "")[:500]
            except Exception:
                pass
            self._logger.warning(
                "Issue assignment failed (GitHub API non-2xx)",
                extra={
                    "owner": owner,
                    "repo": repo,
                    "issue_number": issue_number,
                    "assignee": assignee,
                    "status_code": response.status_code,
                    "error_response": error_body,
                },
            )
            return False

    def unassign_issue(self, owner: str, repo: str, issue_number: int, assignee: str) -> bool:
        """Unassign a GitHub issue from a user.

        Args:
            owner: Repository owner
            repo: Repository name
            issue_number: Issue number
            assignee: GitHub username to unassign

        Returns:
            True if unassignment succeeded, False otherwise.
        """
        try:
            response = self._client.request(
                "DELETE",
                f"/repos/{owner}/{repo}/issues/{issue_number}/assignees",
                json={"assignees": [assignee]},
            )
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub request failed",
                extra={"path": f"/repos/{owner}/{repo}/issues/{issue_number}/assignees", "error": str(exc)},
            )
            return False

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "GitHub rate limit nearly exhausted",
                extra={
                    "path": f"/repos/{owner}/{repo}/issues/{issue_number}/assignees",
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat() if rate_limit.reset_at else None,
                },
            )

        if response.status_code in {200, 201}:
            try:
                response_data = response.json()
                if not isinstance(response_data, dict) or "assignees" not in response_data:
                    self._logger.warning(
                        "Issue unassignment response missing 'assignees' field",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "issue_number": issue_number,
                            "assignee": assignee,
                        },
                    )
                    return False

                actual_assignees = response_data["assignees"]
                if not isinstance(actual_assignees, list):
                    self._logger.warning(
                        "Issue unassignment response 'assignees' field is not a list",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "issue_number": issue_number,
                            "assignee": assignee,
                        },
                    )
                    return False

                assignee_logins = []
                for a in actual_assignees:
                    if not isinstance(a, dict) or not isinstance(a.get("login"), str) or not a["login"]:
                        self._logger.warning(
                            "Issue unassignment response contains invalid assignee entry",
                            extra={
                                "owner": owner,
                                "repo": repo,
                                "issue_number": issue_number,
                                "assignee": assignee,
                            },
                        )
                        return False
                    assignee_logins.append(a["login"])

                assignee_logins_lower = [login.lower() for login in assignee_logins]
                if assignee.lower() in assignee_logins_lower:
                    self._logger.warning(
                        "Assignee removal was silently ignored by GitHub",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "issue_number": issue_number,
                            "requested_unassignee": assignee,
                            "actual_assignees_from_github": assignee_logins,
                        },
                    )
                    return False

                self._logger.info(
                    "Issue unassigned successfully",
                    extra={
                        "owner": owner,
                        "repo": repo,
                        "issue_number": issue_number,
                        "unassigned_user": assignee,
                        "remaining_assignees_from_github": assignee_logins,
                    },
                )
                return True
            except (ValueError, TypeError, AttributeError) as exc:
                self._logger.warning(
                    "Issue unassignment response could not be verified",
                    extra={
                        "owner": owner,
                        "repo": repo,
                        "issue_number": issue_number,
                        "assignee": assignee,
                        "error": str(exc),
                    },
                )
                return False
        else:
            error_body = getattr(response, "text", "") or ""
            if isinstance(error_body, str):
                error_body = error_body[:500]
            else:
                error_body = ""
            self._logger.warning(
                "Issue unassignment failed (GitHub API non-2xx)",
                extra={
                    "owner": owner,
                    "repo": repo,
                    "issue_number": issue_number,
                    "assignee": assignee,
                    "status_code": response.status_code,
                    "error_response": error_body,
                },
            )
            return False

    def request_review(self, repo: str, pr_number: int, reviewer: str) -> None:
        """Request a review on a pull request from the given reviewer (GitHub login)."""
        owner = self._org
        self._logger.info(
            "Requesting PR review",
            extra={"owner": owner, "repo": repo, "pr_number": pr_number, "reviewer": reviewer},
        )
        path = f"/repos/{owner}/{repo}/pulls/{pr_number}/requested_reviewers"
        payload = {"reviewers": [reviewer]}
        try:
            response = self._client.post(path, json=payload)
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub review request failed (network)",
                extra={"path": path, "error": str(exc)},
            )
            return
        if response.status_code in {200, 201}:
            self._logger.info(
                "PR review requested successfully",
                extra={"owner": owner, "repo": repo, "pr_number": pr_number, "reviewer": reviewer},
            )
            return
        error_body = (response.text or "")[:500]
        self._logger.warning(
            "GitHub review request failed (API)",
            extra={
                "owner": owner,
                "repo": repo,
                "pr_number": pr_number,
                "reviewer": reviewer,
                "status_code": response.status_code,
                "error_response": error_body,
            },
        )

    def create_issue_comment(
        self, owner: str, repo: str, issue_number: int, body: str
    ) -> bool:
        """Post a comment on an issue or pull request (Issues Comments API).

        Returns True if the comment was created (201).

        Uses a single non-retrying POST: retries after an accepted-but-unread
        response would duplicate comments. Timeouts are treated as success so
        callers keep their SQLite dedupe claim for uncertain outcomes, except
        ConnectTimeout which indicates the request was not sent.
        """
        path = f"/repos/{owner}/{repo}/issues/{issue_number}/comments"
        try:
            self._increment_sync_request_count()
            response = self._client.post(path, json={"body": body})
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                self._logger.warning(
                    "GitHub create comment connect timed out (not sent)",
                    extra={"path": path, "error": str(exc)},
                )
                return False
            # GitHub may have accepted the comment; do not retry or report failure.
            self._logger.warning(
                "GitHub create comment timed out (outcome uncertain; treating as success)",
                extra={"path": path, "error": str(exc)},
            )
            return True
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub create comment failed (network)",
                extra={"path": path, "error": str(exc)},
            )
            return False

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "GitHub rate limit nearly exhausted",
                extra={
                    "path": path,
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat() if rate_limit.reset_at else None,
                },
            )

        if response.status_code in {200, 201}:
            self._logger.info(
                "GitHub comment created",
                extra={"owner": owner, "repo": repo, "issue_number": issue_number},
            )
            return True
        self._logger.warning(
            "GitHub create comment failed (API)",
            extra={
                "owner": owner,
                "repo": repo,
                "issue_number": issue_number,
                "status_code": response.status_code,
                "error_response": (response.text or "")[:300],
            },
        )
        return False

    def list_repo_open_issues(
        self,
        owner: str,
        repo: str,
        limit: int = 100,
        per_page: int = 100,
        labels: str | None = None,
        unassigned: bool = False,
    ) -> list[dict] | None:
        """Fetch open issues for a repository, excluding pull requests.

        :param owner: Repository owner/org.
        :param repo: Repository name.
        :param limit: Maximum number of open issues to collect across pages.
        :param per_page: Page size for each GitHub API request (clamped to 1..100).
        :param labels: Comma-separated label names; GitHub returns only issues with all of them.
        :param unassigned: When true, only issues with no assignee (assignee=none).
        :return: List of issue dicts, newest first, or None on fetch error.
        """
        if limit <= 0:
            return []

        issues: list[dict] = []
        page_size = max(1, min(per_page, 100))
        params = {"state": "open", "sort": "created", "direction": "desc", "per_page": page_size}
        if labels:
            params["labels"] = labels
        if unassigned:
            params["assignee"] = "none"
        try:
            pages = self._paginate(
                f"/repos/{owner}/{repo}/issues",
                params=params,
                raise_on_error=True,
            )
            if pages is None:
                return None
            for page in pages:
                if page is None:
                    return None
                for item in page:
                    if "pull_request" in item:
                        continue
                    issues.append(item)
                    if len(issues) >= limit:
                        return issues
        except GitHubPaginationError:
            return None

        return issues

    def _parse_json_dict(
        self,
        response: httpx.Response,
        *,
        context: str,
        extra: dict | None = None,
    ) -> dict | None:
        try:
            data = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            self._logger.warning(
                f"Invalid JSON in GitHub {context} response",
                extra={**(extra or {}), "error": str(exc)},
            )
            return None
        if not isinstance(data, dict):
            self._logger.warning(
                f"Unexpected non-dict payload in GitHub {context} response",
                extra={**(extra or {}), "payload_type": type(data).__name__},
            )
            return None
        return data

    def get_pull_request(self, owner: str, repo: str, pr_number: int) -> dict | None:
        """Fetch a single pull request by number.

        Returns PR dict or None if not found/accessible.
        """
        response = self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}", params={})
        if response and response.status_code == 200:
            return self._parse_json_dict(
                response,
                context="pull request",
                extra={"owner": owner, "repo": repo, "pr_number": pr_number},
            )
        return None

    def get_pull_request_reviews(
        self, owner: str, repo: str, pr_number: int
    ) -> ReviewList | None:
        """Fetch reviews for a pull request.

        Returns list of review dicts, or None if the request failed or was incomplete.
        """
        try:
            reviews = ReviewList()
            for page in self._paginate(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
                params={"per_page": 100},
                raise_on_error=True,
            ):
                reviews.extend(page)
            return reviews
        except GitHubPaginationError as exc:
            self._logger.warning(
                "Failed to fetch pull request reviews",
                extra={"owner": owner, "repo": repo, "pr_number": pr_number, "error": str(exc)},
            )
            return None
        except Exception as exc:
            self._logger.warning(
                "Unexpected error fetching pull request reviews",
                extra={"owner": owner, "repo": repo, "pr_number": pr_number, "error": str(exc)},
            )
            return None

    def get_pr_timeline_snapshot(self, repo: str, pr_number: int) -> dict | None:
        """Read the PR, its issue timeline and its commits for the PR channel timeline.

        Returns None when any part cannot be read completely, so callers never render a
        partial history.
        """
        owner = self._org
        pr = self.get_pull_request(owner, repo, pr_number)
        if not pr:
            return None
        try:
            timeline = [
                item
                for page in self._paginate(
                    f"/repos/{owner}/{repo}/issues/{pr_number}/timeline",
                    params={"per_page": 100},
                    raise_on_error=True,
                )
                for item in page
            ]
            commits = [
                item
                for page in self._paginate(
                    f"/repos/{owner}/{repo}/pulls/{pr_number}/commits",
                    params={"per_page": 100},
                    raise_on_error=True,
                )
                for item in page
            ]
        except GitHubPaginationError:
            self._logger.warning(
                "Could not read full PR timeline",
                extra={"repo": f"{owner}/{repo}", "pr_number": pr_number},
            )
            return None
        return {"pr": pr, "timeline": timeline, "commits": commits}

    def get_pull_request_review_comments(
        self, owner: str, repo: str, pr_number: int
    ) -> list[dict] | None:
        """Fetch inline review comments for a pull request.

        Returns list of comment dicts (each has user.login, created_at, id, body, etc.).
        Returns None on error.
        """
        try:
            comments: list[dict] = []
            for page in self._paginate(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/comments",
                params={"per_page": 100},
                raise_on_error=True,
            ):
                comments.extend(page)
            return comments
        except GitHubPaginationError as exc:
            self._logger.warning(
                "Failed to fetch PR review comments",
                extra={"repo": f"{owner}/{repo}", "pr_number": pr_number, "error": str(exc)},
            )
            return None

    def get_issue_comments(
        self, owner: str, repo: str, issue_number: int
    ) -> list[dict] | None:
        """Fetch comments for an issue.

        Returns list of comment dicts (each has user.login, created_at, id, body, etc.).
        Returns None on error.
        """
        try:
            comments: list[dict] = []
            for page in self._paginate(
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                params={"per_page": 100},
                raise_on_error=True,
            ):
                comments.extend(page)
            return comments
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(
                "Failed to fetch issue comments",
                extra={"owner": owner, "repo": repo, "issue": issue_number, "error": str(exc)},
            )
            return None

    def get_pull_request_review_threads(
        self, owner: str, repo: str, pr_number: int
    ) -> list[dict] | None:
        """Fetch review threads via GraphQL to check resolved/unresolved status.

        Returns list of thread dicts: [{'is_resolved': bool, 'is_outdated': bool, 'authors': list[str]}]
        Returns None on error or if GraphQL is unsupported, signaling callers to fall back to REST.
        """
        threads_query = """
        query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              reviewThreads(first: 100, after: $cursor) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  id
                  isResolved
                  isOutdated
                  comments(first: 100) {
                    pageInfo {
                      hasNextPage
                      endCursor
                    }
                    nodes {
                      fullDatabaseId
                      author {
                        login
                      }
                    }
                  }
                }
              }
            }
          }
        }
        """
        comments_query = """
        query($threadId: ID!, $cursor: String) {
          node(id: $threadId) {
            ... on PullRequestReviewThread {
              comments(first: 100, after: $cursor) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  fullDatabaseId
                  author {
                    login
                  }
                }
              }
            }
          }
        }
        """
        try:
            base = (getattr(self, "_api_base", None) or "https://api.github.com").rstrip("/")
            if base == "https://api.github.com":
                graphql_url = "https://api.github.com/graphql"
            elif base.endswith("/api/v3"):
                graphql_url = f"{base[:-7]}/api/graphql"
            else:
                graphql_url = f"{base}/graphql"

            results = ReviewThreadList()
            threads_cursor = None
            has_next_threads = True
            threads_pages = 0
            is_truncated = False

            while has_next_threads and threads_pages < _GRAPHQL_MAX_REVIEW_THREADS_PAGES:
                threads_pages += 1
                response = self._client.post(
                    graphql_url,
                    json={
                        "query": threads_query,
                        "variables": {
                            "owner": owner,
                            "name": repo,
                            "number": pr_number,
                            "cursor": threads_cursor,
                        },
                    },
                    timeout=15.0,
                )
                if response.status_code != 200:
                    self._logger.debug(
                        "GraphQL reviewThreads request failed with non-200 status",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "pr_number": pr_number,
                            "status_code": response.status_code,
                        },
                    )
                    return None

                data = response.json()
                if (
                    not isinstance(data, dict)
                    or "data" not in data
                    or not data["data"]
                    or bool(data.get("errors"))
                ):
                    self._logger.debug(
                        "GraphQL reviewThreads response missing data or contains query errors",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "pr_number": pr_number,
                            "errors": data.get("errors") if isinstance(data, dict) else None,
                        },
                    )
                    return None

                repo_data = data["data"].get("repository")
                if not repo_data or not isinstance(repo_data, dict):
                    return None
                pr_data = repo_data.get("pullRequest")
                if not pr_data or not isinstance(pr_data, dict):
                    return None
                review_threads_data = pr_data.get("reviewThreads")
                if review_threads_data is None or not isinstance(review_threads_data, dict):
                    return None
                raw_threads = review_threads_data.get("nodes")
                if raw_threads is None or not isinstance(raw_threads, list):
                    return None

                for t in raw_threads:
                    if not isinstance(t, dict):
                        continue
                    comments_data = t.get("comments") or {}
                    c_nodes = comments_data.get("nodes") or []
                    authors = [
                        ((c.get("author") or {}).get("login") or "").strip().lower()
                        for c in c_nodes
                        if isinstance(c, dict) and c.get("author")
                    ]
                    comment_ids: list[int] = []
                    for c in c_nodes:
                        if isinstance(c, dict):
                            raw_id = (
                                c.get("fullDatabaseId")
                                if c.get("fullDatabaseId") is not None
                                else c.get("databaseId")
                            )
                            if raw_id is not None:
                                try:
                                    comment_ids.append(int(raw_id))
                                except (ValueError, TypeError):
                                    pass

                    thread_id = t.get("id")
                    comments_page_info = comments_data.get("pageInfo") if isinstance(comments_data, dict) else None
                    if not isinstance(comments_page_info, dict):
                        is_truncated = True
                        has_next_comments = False
                        comments_cursor = None
                    else:
                        has_next_comments = bool(comments_page_info.get("hasNextPage"))
                        comments_cursor = comments_page_info.get("endCursor")
                    comments_pages = 1

                    if has_next_comments and (not thread_id or not comments_cursor):
                        is_truncated = True
                        has_next_comments = False

                    while (
                        has_next_comments
                        and thread_id
                        and comments_cursor
                        and comments_pages < _GRAPHQL_MAX_THREAD_COMMENTS_PAGES
                    ):
                        comments_pages += 1
                        comm_resp = self._client.post(
                            graphql_url,
                            json={
                                "query": comments_query,
                                "variables": {
                                    "threadId": thread_id,
                                    "cursor": comments_cursor,
                                },
                            },
                            timeout=15.0,
                        )
                        if comm_resp.status_code != 200:
                            return None
                        comm_data = comm_resp.json()
                        if (
                            not isinstance(comm_data, dict)
                            or "data" not in comm_data
                            or not comm_data["data"]
                            or bool(comm_data.get("errors"))
                        ):
                            return None
                        node_data = comm_data["data"].get("node")
                        if not node_data or not isinstance(node_data, dict):
                            return None
                        more_comments_data = node_data.get("comments")
                        if more_comments_data is None or not isinstance(more_comments_data, dict):
                            return None
                        more_nodes = more_comments_data.get("nodes")
                        if more_nodes is None or not isinstance(more_nodes, list):
                            return None
                        for c in more_nodes:
                            if isinstance(c, dict):
                                if c.get("author"):
                                    authors.append(
                                        ((c.get("author") or {}).get("login") or "").strip().lower()
                                    )
                                raw_id = (
                                    c.get("fullDatabaseId")
                                    if c.get("fullDatabaseId") is not None
                                    else c.get("databaseId")
                                )
                                if raw_id is not None:
                                    try:
                                        comment_ids.append(int(raw_id))
                                    except (ValueError, TypeError):
                                        pass
                        more_page_info = more_comments_data.get("pageInfo")
                        if not isinstance(more_page_info, dict):
                            is_truncated = True
                            has_next_comments = False
                            break
                        has_next_comments = bool(more_page_info.get("hasNextPage"))
                        next_comm_cursor = more_page_info.get("endCursor")
                        if has_next_comments and (
                            not next_comm_cursor or next_comm_cursor == comments_cursor
                        ):
                            is_truncated = True
                            break
                        comments_cursor = next_comm_cursor

                    if has_next_comments and comments_pages >= _GRAPHQL_MAX_THREAD_COMMENTS_PAGES:
                        is_truncated = True

                    results.append(
                        {
                            "is_resolved": bool(t.get("isResolved")),
                            "is_outdated": bool(t.get("isOutdated")),
                            "authors": authors,
                            "comment_ids": comment_ids,
                        }
                    )

                page_info = review_threads_data.get("pageInfo")
                if not isinstance(page_info, dict):
                    is_truncated = True
                    break
                has_next_threads = bool(page_info.get("hasNextPage"))
                next_threads_cursor = page_info.get("endCursor")
                if has_next_threads and (
                    not next_threads_cursor or next_threads_cursor == threads_cursor
                ):
                    is_truncated = True
                    break
                threads_cursor = next_threads_cursor

            if has_next_threads and threads_pages >= _GRAPHQL_MAX_REVIEW_THREADS_PAGES:
                is_truncated = True

            results.truncated = is_truncated
            results.incomplete = is_truncated
            return results
        except Exception as exc:
            self._logger.debug(
                "GraphQL reviewThreads query failed, falling back to REST comments",
                extra={"owner": owner, "repo": repo, "pr_number": pr_number, "error": str(exc)},
            )
        return None

    def get_pull_request_check_runs(
        self, owner: str, repo: str, head_sha: str
    ) -> list[dict] | None:
        """Fetch all check runs for a commit (used for CI status).

        Returns a list of check run dicts on complete success (``[]`` when none exist).
        On error or incomplete pagination, returns ``None`` if no runs were collected
        yet, or ``PartialCheckRuns`` containing any already-fetched runs so callers
        can preserve known failures without treating the result as complete.
        Note: Requires 'checks:read' permission for private repos.
        """
        check_runs: list[dict] = []
        path = f"/repos/{owner}/{repo}/commits/{head_sha}/check-runs"
        page = 1

        def _incomplete_result() -> list[dict] | None:
            return PartialCheckRuns(check_runs) if check_runs else None

        while True:
            # Use check-runs endpoint (requires checks:read scope)
            response = self._request(
                "GET",
                path,
                params={"per_page": 100, "page": page},
            )
            if response is None or response.status_code != 200:
                if page > 1:
                    self._logger.warning(
                        "Check runs pagination failed; returning incomplete result",
                        extra={
                            "owner": owner,
                            "repo": repo,
                            "head_sha": head_sha,
                            "page": page,
                            "status_code": response.status_code if response else None,
                        },
                    )
                return _incomplete_result()
            try:
                data = response.json()
            except ValueError:
                return _incomplete_result()
            if not isinstance(data, dict):
                return _incomplete_result()
            page_runs = data.get("check_runs")
            if not isinstance(page_runs, list):
                return _incomplete_result()
            check_runs.extend(page_runs)
            if not page_runs or not _has_next_page(response.headers.get("Link")):
                break
            page += 1
        return check_runs

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict | None:
        """Fetch a single issue by number.

        Returns issue dict or None if not found/accessible.
        Note: GitHub API uses /issues/{number} for both issues and PRs.
        """
        response = self._request("GET", f"/repos/{owner}/{repo}/issues/{issue_number}", params={})
        if response and response.status_code == 200:
            return self._parse_json_dict(
                response,
                context="issue",
                extra={"owner": owner, "repo": repo, "issue_number": issue_number},
            )
        return None

    def _ingest_repo(self, repo: dict, since: datetime) -> Iterable[ContributionEvent]:
        repo_name = repo["name"]
        owner = repo["owner"]["login"]
        full_name = repo["full_name"]
        started = time.monotonic()
        self._logger.info(
            "Repository ingestion started",
            extra={"event": "repo_ingestion_started", "repo": full_name},
        )

        self._ingesting_repo = repo_name
        try:
            issue_events, issue_numbers, issue_authors = self._collect_issue_events(
                owner, repo_name, since
            )
            pr_events, pr_numbers, pr_opened_count, pr_authors = self._collect_pull_request_events(
                owner, repo_name, since
            )
            # Ingest comments (returns both events and raw comments for reuse)
            issue_comment_events, issue_comments_by_number = self._ingest_issue_comments(
                owner, repo_name, issue_numbers, since
            )
            pr_comment_events, pr_comments_by_number = self._ingest_pr_comments(
                owner, repo_name, pr_numbers, since
            )
            # Emit helpful_comment events for non-author comments (authors from collectors, pre-fetched comments)
            helpful_comment_events = list(
                self._ingest_helpful_comments(
                    owner, repo_name, issue_comments_by_number, pr_comments_by_number, since,
                    issue_authors=issue_authors, pr_authors=pr_authors,
                )
            )
        finally:
            self._ingesting_repo = None
        repo_events = (
            issue_events
            + issue_comment_events
            + pr_events
            + pr_comment_events
            + helpful_comment_events
        )
        self._logger.info(
            "Repository ingestion completed",
            extra={
                "event": "repo_ingestion_completed",
                "repo": full_name,
                "events": len(repo_events),
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        yield from issue_events
        yield from issue_comment_events
        yield from pr_events
        yield from pr_comment_events
        yield from helpful_comment_events

    def _list_repos(self) -> Sequence[dict]:
        repos, incomplete = self._list_repos_with_status()
        self._repo_listing_incomplete = incomplete
        return repos

    def _collect_issue_events(
        self, owner: str, repo: str, since: datetime
    ) -> tuple[list[ContributionEvent], list[int], dict[int, str]]:
        issue_events: list[ContributionEvent] = []
        issue_numbers: list[int] = []
        issue_authors: dict[int, str] = {}
        params = {"state": "all", "since": since.isoformat(), "per_page": 100}
        for page in self._paginate(f"/repos/{owner}/{repo}/issues", params=params):
            for issue in page:
                if "pull_request" in issue:
                    continue
                num = issue["number"]
                issue_numbers.append(num)
                author = (issue.get("user") or {}).get("login")
                if author:
                    issue_authors[num] = author
                issue_events.extend(self._issue_events(owner, repo, issue, since))
        return issue_events, issue_numbers, issue_authors

    def _collect_pull_request_events(
        self, owner: str, repo: str, since: datetime
    ) -> tuple[list[ContributionEvent], list[int], int, dict[int, str]]:
        pr_events: list[ContributionEvent] = []
        pr_numbers: list[int] = []
        pr_authors: dict[int, str] = {}
        pr_opened_count = 0
        params = {"state": "all", "sort": "updated", "direction": "desc", "per_page": 100}
        for page in self._paginate(f"/repos/{owner}/{repo}/pulls", params=params):
            for pr in page:
                updated_at = _parse_iso8601(pr.get("updated_at"))
                if updated_at and updated_at < since:
                    return pr_events, pr_numbers, pr_opened_count, pr_authors
                num = pr["number"]
                pr_numbers.append(num)
                author = (pr.get("user") or {}).get("login")
                if author:
                    pr_authors[num] = author
                created_at = _parse_iso8601(pr.get("created_at"))
                if created_at and created_at >= since:
                    pr_author = pr.get("user") or {}
                    pr_author_login = pr_author.get("login") or "<deleted>"
                    linked_issue_numbers = _extract_linked_issue_numbers(pr.get("body") or "")
                    pr_opened_payload: dict = {
                        "pr_number": pr["number"],
                        "title": pr.get("title"),
                        "created_at": pr.get("created_at"),
                    }
                    if linked_issue_numbers:
                        pr_opened_payload["linked_issue_numbers"] = linked_issue_numbers
                    pr_events.append(
                        ContributionEvent(
                            github_user=pr_author_login,
                            event_type="pr_opened",
                            repo=repo,
                            created_at=created_at,
                            payload=pr_opened_payload,
                        )
                    )
                    pr_opened_count += 1
                merged_at = _parse_iso8601(pr.get("merged_at"))
                if merged_at and merged_at >= since:
                    author = (pr.get("user") or {}).get("login") or "<deleted>"
                    # Extract linked issue numbers and fetch difficulty labels
                    pr_body = pr.get("body") or ""
                    linked_issue_numbers = _extract_linked_issue_numbers(pr_body)
                    difficulty_labels = []
                    if linked_issue_numbers:
                        difficulty_labels = self._fetch_issue_difficulty_labels(
                            owner, repo, linked_issue_numbers
                        )
                    # Check CI status
                    ci_failed = _check_pr_ci_status(pr, owner, repo, self._request)
                    base_branch = ((pr.get("base") or {}).get("ref") or "").strip()
                    payload = {
                        "pr_number": pr["number"],
                        "title": pr.get("title"),
                        "merged_at": pr.get("merged_at"),
                    }
                    # List-PRs omits merged_by; only GET /pulls/{n} includes it.
                    merged_by = ((pr.get("merged_by") or {}).get("login") or "").strip()
                    if not merged_by:
                        detail = self.get_pull_request(owner, repo, int(pr["number"]))
                        if isinstance(detail, dict):
                            merged_by = (
                                (detail.get("merged_by") or {}).get("login") or ""
                            ).strip()
                    if merged_by:
                        payload["merged_by"] = merged_by
                    if base_branch:
                        payload["base_branch"] = base_branch
                    if difficulty_labels:
                        payload["difficulty_labels"] = difficulty_labels
                    if ci_failed:
                        payload["ci_failed"] = True
                    pr_events.append(
                        ContributionEvent(
                            github_user=author,
                            event_type="pr_merged",
                            repo=repo,
                            created_at=merged_at,
                            payload=payload,
                        )
                    )
                    # Emit pr_merged_with_failed_ci if CI failed
                    if ci_failed:
                        pr_events.append(
                            ContributionEvent(
                                github_user=author,
                                event_type="pr_merged_with_failed_ci",
                                repo=repo,
                                created_at=merged_at,
                                payload={
                                    "pr_number": pr["number"],
                                    "merged_at": pr.get("merged_at"),
                                },
                            )
                        )
                # Check if this PR reverts another PR (whether merged or not)
                reverted_pr_number = _detect_reverted_pr(pr, owner, repo, self._request)
                if reverted_pr_number:
                    # Fetch the reverted PR to check if it was merged
                    try:
                        revert_response = self._request(
                            "GET",
                            f"/repos/{owner}/{repo}/pulls/{reverted_pr_number}",
                            allow_404=True,
                        )
                        if revert_response is not None and revert_response.status_code == 200:
                            reverted_pr = revert_response.json()
                            reverted_merged_at = _parse_iso8601(reverted_pr.get("merged_at"))
                            if reverted_merged_at and reverted_merged_at >= since:
                                reverted_author = (reverted_pr.get("user") or {}).get("login") or "<deleted>"
                                # Emit pr_reverted event for the original author
                                pr_events.append(
                                    ContributionEvent(
                                        github_user=reverted_author,
                                        event_type="pr_reverted",
                                        repo=repo,
                                        created_at=reverted_merged_at,  # Use original merge time
                                        payload={
                                            "pr_number": reverted_pr_number,
                                            "reverted_by_pr": pr["number"],
                                            "reverted_at": pr.get("created_at"),
                                        },
                                    )
                                )
                    except Exception as exc:  # noqa: BLE001
                        # Network errors, etc. - skip revert detection but log for debugging
                        self._logger.debug(
                            "Failed to fetch reverted PR for revert detection",
                            exc_info=True,
                            extra={
                                "owner": owner,
                                "repo": repo,
                                "reverted_pr_number": reverted_pr_number,
                                "reverting_pr_number": pr["number"],
                                "error": str(exc),
                            },
                        )
                pr_author_for_reviews = pr_authors.get(pr["number"])
                pr_events.extend(
                    self._pull_request_reviews(owner, repo, pr["number"], since, pr_author=pr_author_for_reviews)
                )
                pr_events.extend(
                    self._pull_request_timeline_lifecycle_events(
                        owner, repo, pr, pr_author=pr_author_for_reviews, since=since
                    )
                )
        return pr_events, pr_numbers, pr_opened_count, pr_authors

    def _fetch_issue_difficulty_labels(
        self, owner: str, repo: str, issue_numbers: list[int]
    ) -> list[str]:
        """Fetch labels from linked issues and return difficulty labels only.

        Returns list of difficulty label names (case-normalized) found in any linked issue.
        If an issue doesn't exist or API call fails, it's silently skipped.
        """
        difficulty_labels = []
        for issue_number in issue_numbers:
            try:
                response = self._request(
                    "GET",
                    f"/repos/{owner}/{repo}/issues/{issue_number}",
                    allow_404=True,
                )
                if response is None:
                    continue
                if response.status_code == 200:
                    issue = response.json()
                    labels = issue.get("labels", [])
                    for label in labels:
                        label_name = label.get("name", "").lower() if isinstance(label, dict) else str(label).lower()
                        if label_name:
                            difficulty_labels.append(label_name)
                elif response.status_code == 404:
                    # Issue doesn't exist or is a PR (which is fine, skip it)
                    continue
                # Other errors: log but don't fail
                elif response.status_code not in (200, 404):
                    self._logger.debug(
                        "Failed to fetch issue labels",
                        extra={
                            "repo": f"{owner}/{repo}",
                            "issue_number": issue_number,
                            "status": response.status_code,
                        },
                    )
            except Exception:  # noqa: BLE001
                # Network errors, etc. - skip this issue
                self._logger.debug(
                    "Error fetching issue labels",
                    extra={"repo": f"{owner}/{repo}", "issue_number": issue_number},
                    exc_info=True,
                )
        return difficulty_labels

    def _pull_request_reviews(
        self, owner: str, repo: str, pr_number: int, since: datetime, pr_author: str | None = None
    ) -> Iterable[ContributionEvent]:
        params = {"per_page": 100}
        for page in self._paginate(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews", params=params
        ):
            for review in page:
                submitted_at = _parse_iso8601(review.get("submitted_at"))
                if not submitted_at or submitted_at < since:
                    continue
                user = review.get("user")
                if not user:
                    continue
                reviewer = user.get("login")
                if not reviewer:
                    continue
                payload = {
                    "pr_number": pr_number,
                    "review_id": review.get("id"),
                    "state": review.get("state"),
                    "submitted_at": review.get("submitted_at"),
                    "commit_id": review.get("commit_id"),
                }
                if pr_author:
                    payload["pr_author"] = pr_author
                yield ContributionEvent(
                    github_user=reviewer,
                    event_type="pr_reviewed",
                    repo=repo,
                    created_at=submitted_at,
                    payload=payload,
                )

    def _pull_request_timeline_lifecycle_events(
        self, owner: str, repo: str, pr: dict, pr_author: str | None = None, since: datetime | None = None
    ) -> Iterable[ContributionEvent]:
        """Emit pr_closed, pr_reopened and pr_review_requested events from a single PR timeline fetch.

        pr_review_requested is emitted once per reviewer (latest request in the window), only
        while the request is still pending and the PR is open. Both are decided from the
        timeline, not from the PR dict (which can be older): open or closed comes from the
        closed and reopened items, falling back to the PR dict's state; review_request_removed
        items cancel a request in timeline order, so a removal in the same second still counts;
        a reviewed item for that reviewer submitted after the request ends it too. If the
        timeline read was cut short, no review requests are emitted (the repo is retried on
        the next sync). Team requests are skipped because there is no single user to DM. Bot
        reviewers are skipped.
        """
        if not since:
            return
        pr_number = pr.get("number")
        if not pr_number:
            return
        try:
            failures_before = self._ingestion_failure_count
            timeline_events = self._fetch_issue_timeline(owner, repo, pr_number)
            timeline_complete = self._ingestion_failure_count == failures_before
            author = pr_author or (pr.get("user") or {}).get("login")
            if not author:
                author = "<deleted>"
            merged_at = _parse_iso8601(pr.get("merged_at"))
            # The PR dict can be older than the timeline, so replay closed/reopened in order.
            pr_is_open = pr.get("state") == "open"
            for item in timeline_events:
                if item.get("event") == "closed":
                    pr_is_open = False
                elif item.get("event") == "reopened":
                    pr_is_open = True
            # Latest review each reviewer submitted. Reviewed items have submitted_at and no
            # created_at, so they cannot be replayed in timeline order with the other items.
            reviewed_at: dict[str, datetime] = {}
            for item in timeline_events:
                if item.get("event") != "reviewed":
                    continue
                state = str(item.get("state") or "").strip().lower()
                if state not in {"approved", "changes_requested", "dismissed"}:
                    continue
                user, submitted_raw = item.get("user"), item.get("submitted_at")
                if not isinstance(user, dict) or not isinstance(submitted_raw, str):
                    continue
                login = (user.get("login") or "").strip().lower()
                submitted_at = _parse_iso8601(submitted_raw)
                if not login or not submitted_at or submitted_at.tzinfo is None:
                    continue
                if login not in reviewed_at or submitted_at > reviewed_at[login]:
                    reviewed_at[login] = submitted_at
            latest_review_requests: dict[str, ContributionEvent] = {}

            for index, event in enumerate(timeline_events):
                event_type = event.get("event")
                created_at = _parse_iso8601(event.get("created_at"))
                if not created_at or created_at < since:
                    continue

                if event_type == "closed":
                    if not _should_emit_pr_closed_for_timeline_close(
                        timeline_events, index, merged_at
                    ):
                        continue
                    payload = {
                        "pr_number": pr_number,
                        "pr_title": pr.get("title"),
                        "title": pr.get("title"),
                        "pr_author": author,
                        "repository": repo,
                        "html_url": pr.get("html_url"),
                        "closed_at": event.get("created_at"),
                    }
                    # Only a known closer: a missing actor must not look like the author closing it.
                    closed_by = ((event.get("actor") or {}).get("login") or "").strip()
                    if closed_by:
                        payload["closed_by"] = closed_by
                    yield ContributionEvent(
                        github_user=author,
                        event_type="pr_closed",
                        repo=repo,
                        created_at=created_at,
                        payload=payload,
                    )
                elif event_type == "reopened":
                    payload = {
                        "pr_number": pr_number,
                        "title": pr.get("title"),
                        "pr_title": pr.get("title"),
                        "pr_author": author,
                        "repository": repo,
                        "html_url": pr.get("html_url"),
                        "reopened_at": event.get("created_at"),
                    }
                    reopened_by = ((event.get("actor") or {}).get("login") or "").strip()
                    if reopened_by:
                        payload["reopened_by"] = reopened_by
                    yield ContributionEvent(
                        github_user=author,
                        event_type="pr_reopened",
                        repo=repo,
                        created_at=created_at,
                        payload=payload,
                    )
                elif event_type == "review_requested":
                    requested_reviewer = event.get("requested_reviewer")
                    if not isinstance(requested_reviewer, dict):
                        # A team review request has requested_team and no requested_reviewer:
                        # there is no single user to DM, so it is skipped on purpose.
                        requested_team = event.get("requested_team")
                        extra = {"repo": repo, "pr_number": pr_number}
                        if isinstance(requested_team, dict):
                            extra["requested_team"] = requested_team.get("slug")
                        self._logger.debug(
                            "Skipping review request: team request, no individual reviewer to DM",
                            extra=extra,
                        )
                        continue
                    reviewer = (requested_reviewer.get("login") or "").strip()
                    if not reviewer or _is_bot_user(requested_reviewer):
                        continue
                    last_review = reviewed_at.get(reviewer.lower())
                    if last_review and last_review > created_at:
                        continue
                    previous = latest_review_requests.get(reviewer.lower())
                    if previous and previous.created_at > created_at:
                        continue
                    payload = {
                        "pr_number": pr_number,
                        "title": pr.get("title"),
                        "pr_title": pr.get("title"),
                        "pr_author": author,
                        "repository": repo,
                        "html_url": pr.get("html_url"),
                        "requested_at": event.get("created_at"),
                    }
                    requested_by = (
                        (event.get("review_requester") or {}).get("login")
                        or (event.get("actor") or {}).get("login")
                        or ""
                    ).strip()
                    if requested_by:
                        payload["requested_by"] = requested_by
                    latest_review_requests[reviewer.lower()] = ContributionEvent(
                        github_user=reviewer,
                        event_type="pr_review_requested",
                        repo=repo,
                        created_at=created_at,
                        payload=payload,
                    )
                elif event_type == "review_request_removed":
                    # Applied in timeline order, so a removal in the same second cancels the request.
                    removed = event.get("requested_reviewer")
                    if isinstance(removed, dict):
                        latest_review_requests.pop((removed.get("login") or "").strip().lower(), None)
            if not timeline_complete:
                if latest_review_requests:
                    self._logger.debug(
                        "Skipping review requests: PR timeline read was cut short",
                        extra={
                            "repo": repo,
                            "pr_number": pr_number,
                            "reviewers": sorted(latest_review_requests),
                        },
                    )
            elif pr_is_open:
                yield from latest_review_requests.values()
        except Exception as e:
            self._logger.debug(
                "Failed to fetch PR timeline for lifecycle events",
                exc_info=True,
                extra={
                    "owner": owner,
                    "repo": repo,
                    "pr_number": pr_number,
                    "error": str(e),
                },
            )

    def _fetch_issue_timeline(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        *,
        raise_on_error: bool = False,
    ) -> list[dict]:
        params = {"per_page": 100}
        timeline_events: list[dict] = []
        for page in self._paginate(
            f"/repos/{owner}/{repo}/issues/{issue_number}/timeline",
            params=params,
            raise_on_error=raise_on_error,
        ):
            timeline_events.extend(page)
        return sorted(
            timeline_events,
            key=lambda item: (
                _parse_iso8601(item.get("created_at")) or datetime.min.replace(tzinfo=UTC)
            ),
        )

    def _ingest_issue_comments(
        self, owner: str, repo: str, issue_numbers: Sequence[int], since: datetime
    ) -> tuple[list[ContributionEvent], dict[int, list[dict]]]:
        """Ingest issue comments and return both events and raw comments for reuse.

        Returns:
            Tuple of (comment_events, comments_by_number) where comments_by_number
            maps issue_number -> list of comment dicts.
        """
        if not issue_numbers:
            return [], {}
        self._logger.info(
            "Ingesting issue comments",
            extra={"repo": f"{owner}/{repo}", "issues": len(issue_numbers)},
        )
        comment_events: list[ContributionEvent] = []
        comments_by_number: dict[int, list[dict]] = {}
        for issue_number in issue_numbers:
            params = {"per_page": 100}
            comments_list: list[dict] = []
            for page in self._paginate(
                f"/repos/{owner}/{repo}/issues/{issue_number}/comments", params=params
            ):
                comments_list.extend(page)
            comments_by_number[issue_number] = comments_list

            for comment in comments_list:
                created_at = _parse_iso8601(comment.get("created_at"))
                if not created_at or created_at < since:
                    continue
                user = comment.get("user") or {}
                if _is_bot_user(user):
                    continue
                login = user.get("login")
                if not login:
                    continue
                comment_events.append(
                    ContributionEvent(
                        github_user=login,
                        event_type="comment",
                        repo=repo,
                        created_at=created_at,
                        payload={
                            "issue_number": issue_number,
                            "comment_id": comment.get("id"),
                            "url": comment.get("html_url"),
                        },
                    )
                )
        if comment_events:
            self._logger.info(
                "Emitted comment events",
                extra={"repo": f"{owner}/{repo}", "count": len(comment_events), "source": "issue"},
            )
        return comment_events, comments_by_number

    def _ingest_pr_comments(
        self, owner: str, repo: str, pr_numbers: Sequence[int], since: datetime
    ) -> tuple[list[ContributionEvent], dict[int, list[dict]]]:
        """Ingest PR comments and return both events and raw comments for reuse.

        Returns:
            Tuple of (comment_events, comments_by_number) where comments_by_number
            maps pr_number -> list of comment dicts.
        """
        if not pr_numbers:
            return [], {}
        self._logger.info(
            "Ingesting PR comments",
            extra={"repo": f"{owner}/{repo}", "prs": len(pr_numbers)},
        )
        comment_events: list[ContributionEvent] = []
        comments_by_number: dict[int, list[dict]] = {}
        seen: set[tuple[str, int]] = set()
        for pr_number in pr_numbers:
            params = {"per_page": 100}
            comments_list: list[dict] = []
            paths = [
                f"/repos/{owner}/{repo}/pulls/{pr_number}/comments",
                f"/repos/{owner}/{repo}/issues/{pr_number}/comments",
            ]
            for path in paths:
                for page in self._paginate(path, params=params):
                    for comment in page:
                        comment_id = comment.get("id")
                        if comment_id is None:
                            continue
                        key = (repo, int(comment_id))
                        if key not in seen:
                            seen.add(key)
                            comments_list.append(comment)
            comments_by_number[pr_number] = comments_list

            for comment in comments_list:
                created_at = _parse_iso8601(comment.get("created_at"))
                if not created_at or created_at < since:
                    continue
                user = comment.get("user") or {}
                if _is_bot_user(user):
                    continue
                login = user.get("login")
                if not login:
                    continue
                comment_events.append(
                    ContributionEvent(
                        github_user=login,
                        event_type="comment",
                        repo=repo,
                        created_at=created_at,
                        payload={
                            "issue_number": pr_number,
                            "comment_id": comment.get("id"),
                            "url": comment.get("html_url"),
                        },
                    )
                )
        if comment_events:
            self._logger.info(
                "Emitted comment events",
                extra={"repo": f"{owner}/{repo}", "count": len(comment_events), "source": "pr"},
            )
        return comment_events, comments_by_number

    def _ingest_helpful_comments(
        self,
        owner: str,
        repo: str,
        issue_comments_by_number: dict[int, Iterable[dict]],
        pr_comments_by_number: dict[int, Iterable[dict]],
        since: datetime,
        *,
        issue_authors: dict[int, str] | None = None,
        pr_authors: dict[int, str] | None = None,
    ) -> Iterable[ContributionEvent]:
        """Emit helpful_comment events for non-author comments on issues and PRs.

        A comment is "helpful" if:
        - It's on an issue/PR
        - The commenter is not the issue/PR author
        - It's not a bot comment

        Bonus is capped per PR/issue (max 5 helpful comments count for bonus).

        issue_authors and pr_authors should be precomputed by callers (e.g. from
        _collect_issue_events / _collect_pull_request_events) to avoid N+1 API calls.

        issue_comments_by_number and pr_comments_by_number should contain pre-fetched
        comment iterables to avoid duplicate API pagination.
        """
        helpful_events: list[ContributionEvent] = []
        issue_authors = issue_authors or {}
        pr_authors = pr_authors or {}

        # Process issue comments
        for issue_number, comments in issue_comments_by_number.items():
            helpful_count = 0
            for comment in comments:
                created_at = _parse_iso8601(comment.get("created_at"))
                if not created_at or created_at < since:
                    continue
                user = comment.get("user") or {}
                if _is_bot_user(user):
                    continue
                commenter = user.get("login")
                if not commenter:
                    continue
                author = issue_authors.get(issue_number)
                if author and commenter != author and helpful_count < 5:
                    helpful_events.append(
                        ContributionEvent(
                            github_user=commenter,
                            event_type="helpful_comment",
                            repo=repo,
                            created_at=created_at,
                            payload={
                                "issue_number": issue_number,
                                "comment_id": comment.get("id"),
                                "target_type": "issue",
                            },
                        )
                    )
                    helpful_count += 1

        # Process PR comments
        for pr_number, comments in pr_comments_by_number.items():
            helpful_count = 0
            for comment in comments:
                created_at = _parse_iso8601(comment.get("created_at"))
                if not created_at or created_at < since:
                    continue
                user = comment.get("user") or {}
                if _is_bot_user(user):
                    continue
                commenter = user.get("login")
                if not commenter:
                    continue
                author = pr_authors.get(pr_number)
                if author and commenter != author and helpful_count < 5:
                    helpful_events.append(
                        ContributionEvent(
                            github_user=commenter,
                            event_type="helpful_comment",
                            repo=repo,
                            created_at=created_at,
                            payload={
                                "pr_number": pr_number,
                                "comment_id": comment.get("id"),
                                "target_type": "pull_request",
                            },
                        )
                    )
                    helpful_count += 1

        return helpful_events

    def _issue_events(
        self, owner: str, repo: str, issue: dict, since: datetime
    ) -> Iterable[ContributionEvent]:
        issue_user = issue.get("user") or {}
        issue_author = issue_user.get("login") or "unknown"
        created_at = _parse_iso8601(issue.get("created_at"))
        if created_at and created_at >= since:
            yield ContributionEvent(
                github_user=issue_author,
                event_type="issue_opened",
                repo=repo,
                created_at=created_at,
                payload=_issue_payload(issue),
            )
        closed_at = _parse_iso8601(issue.get("closed_at"))
        if closed_at and closed_at >= since:
            known_closer = ((issue.get("closed_by") or {}).get("login") or "").strip()
            closer = known_closer or issue_author
            closed_payload = _issue_payload(issue)
            if known_closer:
                closed_payload["closed_by"] = known_closer
            yield ContributionEvent(
                github_user=closer,
                event_type="issue_closed",
                repo=repo,
                created_at=closed_at,
                payload=closed_payload,
            )
        issue_number = issue.get("number")
        timeline_events = (
            self._issue_timeline_events(owner, repo, issue_number) if issue_number else []
        )
        yield from self._issue_assignment_events(owner, repo, issue, since, timeline_events)
        yield from self._issue_reopened_events(owner, repo, issue, since, timeline_events)

    def _issue_timeline_events(
        self, owner: str, repo: str, issue_number: int
    ) -> list[dict]:
        try:
            return self._fetch_issue_timeline(owner, repo, issue_number)
        except Exception as e:
            self._logger.debug(
                "Failed to fetch issue timeline",
                exc_info=True,
                extra={
                    "owner": owner,
                    "repo": repo,
                    "issue_number": issue_number,
                    "error": str(e),
                },
            )
            return []

    def _issue_assignment_events(
        self, owner: str, repo: str, issue: dict, since: datetime, timeline_events: list[dict]
    ) -> Iterable[ContributionEvent]:
        """Emit issue_assigned / issue_unassigned events from pre-fetched timeline data."""
        issue_number = issue.get("number")
        if not issue_number:
            return
        for event in timeline_events:
            event_name = event.get("event")
            if event_name not in {"assigned", "unassigned"}:
                continue
            created_at = _parse_iso8601(event.get("created_at"))
            if not created_at or created_at < since:
                continue
            assignee = event.get("assignee")
            if not assignee or not isinstance(assignee, dict):
                continue
            assignee_login = assignee.get("login")
            if not assignee_login:
                continue
            payload = _issue_payload(issue)
            actor = event.get("actor")
            if actor and isinstance(actor, dict):
                actor_login = actor.get("login")
                if actor_login:
                    if event_name == "assigned":
                        payload["assigned_by"] = actor_login
                    else:
                        payload["unassigned_by"] = actor_login
            if event_name == "unassigned" and event.get("created_at"):
                payload["unassigned_at"] = event.get("created_at")
            yield ContributionEvent(
                github_user=assignee_login,
                event_type="issue_assigned" if event_name == "assigned" else "issue_unassigned",
                repo=repo,
                created_at=created_at,
                payload=payload,
            )

    def _issue_reopened_events(
        self, owner: str, repo: str, issue: dict, since: datetime, timeline_events: list[dict]
    ) -> Iterable[ContributionEvent]:
        """Emit issue_reopened events from pre-fetched timeline data."""
        issue_number = issue.get("number")
        if not issue_number:
            return
        active_assignees: list[str] = []
        for event in timeline_events:
            event_type = event.get("event")
            assignee = event.get("assignee") if isinstance(event.get("assignee"), dict) else None
            assignee_login = assignee.get("login") if assignee else None

            if event_type == "assigned":
                if assignee_login and assignee_login not in active_assignees:
                    active_assignees.append(assignee_login)
                continue

            if event_type == "unassigned":
                if assignee_login:
                    active_assignees = [login for login in active_assignees if login != assignee_login]
                continue

            if event_type != "reopened":
                continue

            created_at = _parse_iso8601(event.get("created_at"))
            if not created_at or created_at < since:
                continue

            # Resolve assignees from timeline-derived state around reopen (not current issue snapshot).
            assignees_to_notify = list(active_assignees) if active_assignees else (
                [assignee_login] if assignee_login else []
            )
            if not assignees_to_notify:
                # Still emit one reopen for channel lifecycle; DM is skipped (no assignee).
                payload = _issue_payload(issue)
                payload["reopened_at"] = event.get("created_at")
                actor = event.get("actor") if isinstance(event.get("actor"), dict) else None
                known_actor = ((actor.get("login") if actor else None) or "").strip()
                actor_login = known_actor or "unknown"
                if known_actor:
                    payload["reopened_by"] = known_actor
                yield ContributionEvent(
                    github_user=actor_login,
                    event_type="issue_reopened",
                    repo=repo,
                    created_at=created_at,
                    payload=payload,
                )
                continue

            actor = event.get("actor") if isinstance(event.get("actor"), dict) else None
            reopened_by = (actor.get("login") if actor else None) or ""
            for resolved_assignee in assignees_to_notify:
                payload = _issue_payload(issue)
                payload["reopened_at"] = event.get("created_at")
                payload["assignee"] = resolved_assignee
                if reopened_by:
                    payload["reopened_by"] = reopened_by
                yield ContributionEvent(
                    github_user=resolved_assignee,
                    event_type="issue_reopened",
                    repo=repo,
                    created_at=created_at,
                    payload=payload,
                )

    def _list_repo_open_issues(self, repo: dict) -> Iterable[dict]:
        owner = repo["owner"]["login"]
        repo_name = repo["name"]
        params = {"state": "open", "per_page": 100}
        try:
            for page in self._paginate(
                f"/repos/{owner}/{repo_name}/issues", params=params, raise_on_error=True
            ):
                for issue in page:
                    if "pull_request" in issue:
                        continue
                    # Include assignees and metadata for planning and inactivity tracking
                    yield {
                        "repo": repo["name"],
                        "number": issue["number"],
                        "title": issue.get("title", ""),
                        "assignees": issue.get("assignees", []),
                        "created_at": issue.get("created_at"),
                        "updated_at": issue.get("updated_at"),
                        "html_url": issue.get("html_url"),
                    }
            if hasattr(self, "_successful_issue_listing_repos"):
                self._successful_issue_listing_repos.add(repo_name)
            if hasattr(self, "_failed_issue_listing_repos"):
                self._failed_issue_listing_repos.discard(repo_name)
        except Exception:
            self._logger.warning(
                "Failed to list open issues for repository",
                extra={"repo": repo_name, "owner": owner},
                exc_info=True,
            )
            if hasattr(self, "_successful_issue_listing_repos"):
                self._successful_issue_listing_repos.discard(repo_name)
            if hasattr(self, "_failed_issue_listing_repos"):
                self._failed_issue_listing_repos.add(repo_name)

    def _list_repo_open_prs_with_status(self, repo: dict) -> tuple[list[dict], bool]:
        owner = repo["owner"]["login"]
        repo_name = repo["name"]
        params = {"state": "open", "per_page": 100}
        prs: list[dict] = []
        incomplete = False
        try:
            try:
                pages = self._paginate(
                    f"/repos/{owner}/{repo_name}/pulls", params=params, raise_on_error=True
                )
            except TypeError as exc:
                if "raise_on_error" not in str(exc):
                    raise
                pages = self._paginate(f"/repos/{owner}/{repo_name}/pulls", params=params)
            for page in pages:
                for pr in page:
                    author = (pr.get("user") or {}).get("login") if pr.get("user") else None
                    requested_reviewers = [
                        r["login"]
                        for r in (pr.get("requested_reviewers") or [])
                        if isinstance(r, dict) and isinstance(r.get("login"), str) and r["login"].strip()
                    ]
                    requested_teams = [
                        t["slug"]
                        for t in (pr.get("requested_teams") or [])
                        if isinstance(t, dict) and isinstance(t.get("slug"), str) and t["slug"].strip()
                    ]
                    prs.append({
                        "repo": repo["name"],
                        "number": pr["number"],
                        "author": author,
                        "title": pr.get("title"),
                        "html_url": pr.get("html_url"),
                        "created_at": pr.get("created_at"),
                        "head_sha": (pr.get("head") or {}).get("sha"),
                        "draft": bool(pr.get("draft", False)),
                        "requested_reviewers": requested_reviewers,
                        "requested_teams": requested_teams,
                        "has_requested_teams": bool(pr.get("requested_teams")),
                    })
        except Exception:
            incomplete = True
            self._logger.warning(
                "Failed to list open pull requests for repository; workload snapshot incomplete",
                extra={"repo": repo_name, "owner": owner},
                exc_info=True,
            )
        return prs, incomplete

    def _list_repo_open_prs(self, repo: dict) -> Iterable[dict]:
        prs, incomplete = self._list_repo_open_prs_with_status(repo)
        if incomplete:
            self._pr_listing_incomplete = True
        return prs

    def _paginate(
        self,
        path: str,
        params: dict,
        *,
        raise_on_error: bool = False,
    ) -> Iterator[list]:
        page = 1
        while True:
            response = self._request("GET", path, params={**params, "page": page})
            if response is None:
                if raise_on_error:
                    raise GitHubPaginationError(f"GitHub request failed: {path}")
                self._mark_ingestion_incomplete(path)
                return
            if response.status_code != 200:
                if raise_on_error:
                    raise GitHubPaginationError(
                        f"GitHub request failed with status {response.status_code}: {path}"
                    )
                self._mark_ingestion_incomplete(path)
                self._logger.warning(
                    "GitHub request failed",
                    extra={"path": path, "status_code": response.status_code},
                )
                return
            data = self._parse_json_list(response, path=path, raise_on_error=raise_on_error)
            if data is None:
                self._mark_ingestion_incomplete(path)
                return
            if not data:
                return
            yield data
            if not _has_next_page(response.headers.get("Link")):
                return
            page += 1

    def _mark_ingestion_incomplete(self, path: str) -> None:
        """Record that a page read failed while a repo was being ingested."""
        self._ingestion_failure_count += 1
        repo_name = self._ingesting_repo
        if repo_name is None:
            return
        if repo_name not in self._sync_incomplete_repos:
            self._logger.warning(
                "Repository ingestion incomplete; its events will be retried next sync",
                extra={"event": "repo_ingestion_incomplete", "repo": repo_name, "path": path},
            )
        self._sync_incomplete_repos.add(repo_name)

    def _parse_json_list(
        self,
        response: httpx.Response,
        *,
        path: str,
        raise_on_error: bool = False,
    ) -> list | None:
        try:
            data = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            if raise_on_error:
                raise GitHubPaginationError(
                    f"GitHub request returned invalid JSON: {path}"
                ) from exc
            self._logger.warning(
                "Invalid JSON in GitHub paginated response",
                extra={"path": path, "error": str(exc)},
            )
            return None
        if not isinstance(data, list):
            if raise_on_error:
                raise GitHubPaginationError(f"GitHub request returned non-list data: {path}")
            self._logger.warning(
                "Unexpected non-list payload in GitHub paginated response",
                extra={"path": path, "payload_type": type(data).__name__},
            )
            return None
        return data

    def _list_repos_from_path_with_status(
        self, path: str
    ) -> tuple[list[dict], int | None, bool]:
        repos: list[dict] = []
        params = {"per_page": 100, "page": 1}
        response = self._request_with_status("GET", path, params=params)
        if response is None:
            return [], None, True
        if response.status_code != 200:
            return [], response.status_code, True
        data = self._parse_json_list(response, path=path, raise_on_error=False)
        if data is None:
            return [], response.status_code, True
        repos.extend(data)
        incomplete = False
        if _has_next_page(response.headers.get("Link")):
            pages, page_incomplete = self._paginate_from_page_with_status(
                path, {"per_page": 100}, start_page=2
            )
            for page in pages:
                repos.extend(page)
            if page_incomplete:
                incomplete = True
        return repos, response.status_code, incomplete

    def _list_repos_from_path(self, path: str) -> tuple[list[dict], int | None]:
        repos, status, incomplete = self._list_repos_from_path_with_status(path)
        if incomplete:
            self._repo_listing_incomplete = True
        return repos, status

    def _paginate_from_page_with_status(
        self,
        path: str,
        params: dict,
        start_page: int,
        *,
        raise_on_error: bool = False,
    ) -> tuple[list[list], bool]:
        pages: list[list] = []
        page = start_page
        while True:
            response = self._request("GET", path, params={**params, "page": page})
            if response is None:
                if raise_on_error:
                    raise GitHubPaginationError(f"GitHub request failed: {path}")
                return pages, True
            if response.status_code != 200:
                if raise_on_error:
                    raise GitHubPaginationError(
                        f"GitHub request failed with status {response.status_code}: {path}"
                    )
                self._logger.warning(
                    "GitHub request failed",
                    extra={"path": path, "status_code": response.status_code},
                )
                return pages, True
            data = self._parse_json_list(response, path=path, raise_on_error=raise_on_error)
            if data is None:
                return pages, True
            if not data:
                return pages, False
            pages.append(data)
            if not _has_next_page(response.headers.get("Link")):
                return pages, False
            page += 1

    def _paginate_from_page(
        self,
        path: str,
        params: dict,
        start_page: int,
        *,
        raise_on_error: bool = False,
    ) -> Iterator[list]:
        pages, incomplete = self._paginate_from_page_with_status(
            path, params, start_page, raise_on_error=raise_on_error
        )
        if incomplete:
            self._repo_listing_incomplete = True
        yield from pages

    def _execute_request_with_retries(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        *,
        json_body: dict | None = None,
        sleep_on_rate_limit: bool = True,
        min_remaining_reserve: int | None = None,
    ) -> httpx.Response | None:
        last_reason = "unknown"
        for attempt in range(1, _GITHUB_RETRY_MAX_ATTEMPTS + 1):
            response: httpx.Response | None = None
            transport_error: str | None = None

            rate_limit_recovery_count = 0
            while True:
                remaining = self._remaining_deadline_seconds()
                if remaining is not None and remaining <= 0:
                    self._logger.warning("GitHub request aborted: command deadline exceeded", extra={"path": path})
                    return None
                reserved = self._strict_acquire_reserve(min_remaining_reserve, path)
                attempt_response: httpx.Response | None = None
                try:
                    self._increment_sync_request_count()
                    if remaining is not None:
                        attempt_response = self._client.request(
                            method, path, params=params, json=json_body, timeout=min(15.0, remaining)
                        )
                    else:
                        attempt_response = self._client.request(
                            method, path, params=params, json=json_body
                        )
                    response = attempt_response
                    transport_error = None
                except httpx.TimeoutException:
                    transport_error = "Timeout"
                    break
                except httpx.ConnectError:
                    transport_error = "ConnectError"
                    break
                except httpx.HTTPError as exc:
                    self._logger.warning("GitHub request failed", extra={"path": path, "error": str(exc)})
                    return None
                finally:
                    self._strict_release_reserve(reserved, attempt_response)

                if response is not None and _is_rate_limit_exhausted(response):
                    if not sleep_on_rate_limit:
                        return response
                    if rate_limit_recovery_count >= _GITHUB_MAX_RATE_LIMIT_RECOVERIES:
                        reset_timestamp = _rate_limit_reset_timestamp(response.headers)
                        self._log_github_rate_limit_exhausted(
                            path,
                            0,
                            reset_timestamp,
                            0.0,
                        )
                        self._logger.warning(
                            "GitHub rate limit recovery cap exceeded",
                            extra={
                                "event": "github_rate_limit_recovery_exhausted",
                                "path": path,
                                "recoveries": rate_limit_recovery_count,
                                "max_recoveries": _GITHUB_MAX_RATE_LIMIT_RECOVERIES,
                            },
                        )
                        return None
                    sleep_seconds = _rate_limit_sleep_seconds(
                        response.headers, status_code=response.status_code
                    )
                    reset_timestamp = _rate_limit_reset_timestamp(response.headers)
                    if sleep_seconds is None:
                        self._log_github_rate_limit_missing_reset(
                            path, response.headers.get("X-RateLimit-Reset")
                        )
                        return None
                    rate_limit_recovery_count += 1
                    self._log_github_rate_limit_exhausted(
                        path, 0, reset_timestamp, sleep_seconds
                    )
                    if not self._sleep_within_deadline(sleep_seconds, path):
                        return None
                    self._log_github_rate_limit_recovered(path, attempt)
                    continue

                break

            if transport_error is not None:
                last_reason = transport_error
                if attempt >= _GITHUB_RETRY_MAX_ATTEMPTS:
                    self._log_github_request_failed(path, attempt, last_reason)
                    return None
                sleep_seconds = _github_retry_sleep_seconds(attempt)
                self._log_github_request_retry(
                    path, attempt + 1, _GITHUB_RETRY_MAX_ATTEMPTS, last_reason, sleep_seconds
                )
                if not self._sleep_within_deadline(sleep_seconds, path):
                    return None
                continue

            if response is None:
                return None

            if response.status_code in _GITHUB_TRANSIENT_STATUS_CODES:
                last_reason = f"{response.status_code} {response.reason_phrase}"
                if attempt >= _GITHUB_RETRY_MAX_ATTEMPTS:
                    self._log_github_request_failed(path, attempt, last_reason)
                    return None
                sleep_seconds = _github_retry_sleep_seconds(attempt)
                self._log_github_request_retry(
                    path, attempt + 1, _GITHUB_RETRY_MAX_ATTEMPTS, last_reason, sleep_seconds
                )
                if not self._sleep_within_deadline(sleep_seconds, path):
                    return None
                continue

            return response

        return None

    def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        *,
        json_body: dict | None = None,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        response = self._execute_request_with_retries(
            method, path, params, json_body=json_body
        )
        if response is None:
            return None

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "GitHub rate limit nearly exhausted",
                extra={
                    "path": path,
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat()
                    if rate_limit.reset_at
                    else None,
                },
            )

        if response.status_code == 401:
            self._log_permission_issue(path, response)
            return None
        if response.status_code == 403:
            self._log_permission_issue(path, response)
            return None
        if response.status_code == 404:
            if not allow_404:
                self._log_not_found(path, response)
                return None
            return response

        return response

    def _request_with_status(
        self, method: str, path: str, params: dict | None = None
    ) -> httpx.Response | None:
        response = self._execute_request_with_retries(method, path, params)
        if response is None:
            return None

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "GitHub rate limit nearly exhausted",
                extra={
                    "path": path,
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat()
                    if rate_limit.reset_at
                    else None,
                },
            )

        if response.status_code in {401, 403}:
            self._log_permission_issue(path, response)
        if response.status_code == 404:
            self._log_not_found(path, response)
        return response

    _STRICT_RL_INIT_LOCK = threading.Lock()

    def _strict_rate_limit_lock(self) -> threading.Lock:
        lock = getattr(self, "_strict_rl_lock", None)
        if lock is None:
            with self._STRICT_RL_INIT_LOCK:
                lock = getattr(self, "_strict_rl_lock", None)
                if lock is None:
                    lock = threading.Lock()
                    self._strict_rl_lock = lock
        return lock

    def _strict_acquire_reserve(self, min_remaining_reserve: int | None, path: str) -> bool:
        if min_remaining_reserve is None:
            return False
        lock = self._strict_rate_limit_lock()
        with lock:
            last_rem = getattr(self, "_strict_last_rate_limit_remaining", None)
            in_flight = getattr(self, "_strict_in_flight", 0)
            if last_rem is not None and (last_rem - in_flight) <= min_remaining_reserve:
                raise GitHubReadError(
                    f"GitHub rate limit reserve ({min_remaining_reserve}) reached before {path}",
                    rate_limited=True,
                )
            self._strict_in_flight = in_flight + 1
            return True

    def _strict_release_reserve(self, reserved: bool, response: httpx.Response | None) -> None:
        if response is not None:
            resource = (
                response.headers.get("X-RateLimit-Resource")
                or response.headers.get("x-ratelimit-resource")
                or ""
            ).strip().lower()
            if (resource and resource != "core") or (not reserved and resource != "core"):
                return
        lock = self._strict_rate_limit_lock()
        with lock:
            if reserved:
                self._strict_in_flight = max(0, getattr(self, "_strict_in_flight", 1) - 1)
            if response is None:
                if reserved:
                    prev_rem = getattr(self, "_strict_last_rate_limit_remaining", None)
                    if prev_rem is not None:
                        self._strict_last_rate_limit_remaining = max(0, prev_rem - 1)
            else:
                rl = _parse_rate_limit(response.headers)
                if rl.remaining is not None:
                    reset_ts = _rate_limit_reset_timestamp(response.headers)
                    prev_reset = getattr(self, "_strict_rate_limit_reset_epoch", None)
                    prev_rem = getattr(self, "_strict_last_rate_limit_remaining", None)
                    if reset_ts is not None and prev_reset is not None and reset_ts > prev_reset:
                        self._strict_rate_limit_reset_epoch = reset_ts
                        self._strict_last_rate_limit_remaining = rl.remaining
                    elif reset_ts is None or prev_reset is None or reset_ts == prev_reset:
                        if reset_ts is not None and prev_reset is None:
                            self._strict_rate_limit_reset_epoch = reset_ts
                        self._strict_last_rate_limit_remaining = (
                            rl.remaining if prev_rem is None else min(prev_rem, rl.remaining)
                        )

    def _request_strict_json(
        self,
        path: str,
        params: dict | None = None,
        *,
        min_remaining_reserve: int | None = None,
    ) -> tuple[Any, dict[str, str]]:
        """Execute a GET request without sleeping on rate limits; raise GitHubReadError on failure."""
        response = self._execute_request_with_retries(
            "GET",
            path,
            params,
            sleep_on_rate_limit=False,
            min_remaining_reserve=min_remaining_reserve,
        )
        if response is None:
            raise GitHubReadError(f"GitHub request failed or timed out for {path}")
        if _is_rate_limit_exhausted(response):
            raise GitHubReadError(
                f"GitHub rate limit exhausted for {path} (HTTP {response.status_code})",
                status_code=response.status_code,
                rate_limited=True,
            )
        if response.status_code in {401, 403, 404} or response.status_code >= 400:
            raise GitHubReadError(
                f"GitHub API error HTTP {response.status_code} for {path}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise GitHubReadError(f"Invalid JSON response for {path}") from exc
        headers = {str(k): str(v) for k, v in response.headers.items()}
        return data, headers

    def get_rate_limit_info(self) -> dict[str, int | None]:
        """Fetch core rate-limit quota via GET /rate_limit (does not consume quota)."""
        data, _ = self._request_strict_json("/rate_limit")
        if not isinstance(data, dict):
            raise GitHubReadError("Unexpected /rate_limit payload")
        resources = data.get("resources") if isinstance(data.get("resources"), dict) else {}
        core = resources.get("core") if isinstance(resources.get("core"), dict) else data.get("rate")
        if not isinstance(core, dict):
            return {"remaining": None, "limit": None, "reset": None}
        return {
            "remaining": int(core["remaining"]) if isinstance(core.get("remaining"), int) else None,
            "limit": int(core["limit"]) if isinstance(core.get("limit"), int) else None,
            "reset": int(core["reset"]) if isinstance(core.get("reset"), int) else None,
        }

    def get_repository_info(self, owner: str, repo: str) -> dict[str, Any]:
        """Fetch repository metadata (including ``default_branch``) strictly."""
        data, _ = self._request_strict_json(f"/repos/{owner}/{repo}")
        if not isinstance(data, dict):
            raise GitHubReadError(f"Unexpected repository payload for {owner}/{repo}")
        return data

    def get_branch_head_sha(self, owner: str, repo: str, branch: str) -> str:
        """Fetch current commit SHA of ``branch`` via Git Ref API."""
        encoded_branch = quote(branch, safe="")
        data, _ = self._request_strict_json(
            f"/repos/{owner}/{repo}/git/ref/heads/{encoded_branch}"
        )
        obj = data.get("object") if isinstance(data, dict) else None
        sha = obj.get("sha") if isinstance(obj, dict) else None
        if not isinstance(sha, str) or not sha:
            raise GitHubReadError(f"Missing head SHA for {owner}/{repo}@{branch}")
        return sha

    def list_repo_open_pull_requests(
        self, owner: str, repo: str, *, limit: int = 25
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch up to ``limit`` open PRs for one repo; return ``(prs, truncated)``."""
        per_page = min(limit + 1, 100)
        data, headers = self._request_strict_json(
            f"/repos/{owner}/{repo}/pulls",
            params={"state": "open", "per_page": per_page, "sort": "updated", "direction": "desc"},
        )
        if not isinstance(data, list):
            raise GitHubReadError(f"Unexpected open PRs payload for {owner}/{repo}")
        has_next = _has_next_page(headers.get("Link") or headers.get("link"))
        truncated = has_next or len(data) > limit
        return [item for item in data[:limit] if isinstance(item, dict)], truncated

    def get_pull_request_strict(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        min_remaining_reserve: int | None = 200,
    ) -> dict[str, Any]:
        """Fetch a single PR strictly (raises GitHubReadError on failure)."""
        data, _ = self._request_strict_json(
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            min_remaining_reserve=min_remaining_reserve,
        )
        if not isinstance(data, dict):
            raise GitHubReadError(f"Unexpected PR payload for {owner}/{repo}#{pr_number}")
        return data

    def get_pull_request_reviews_paginated(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        max_pages: int = 10,
        min_remaining_reserve: int | None = 200,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Paginate PR reviews; return ``(reviews, incomplete)``."""
        reviews: list[dict[str, Any]] = []
        incomplete = False
        for page in range(1, max_pages + 1):
            data, headers = self._request_strict_json(
                f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
                params={"per_page": 100, "page": page},
                min_remaining_reserve=min_remaining_reserve,
            )
            if not isinstance(data, list):
                return reviews, True
            reviews.extend(item for item in data if isinstance(item, dict))
            if not _has_next_page(headers.get("Link") or headers.get("link")):
                break
            if page == max_pages:
                incomplete = True
        return reviews, incomplete

    def get_pull_request_check_runs_paginated(
        self,
        owner: str,
        repo: str,
        head_sha: str,
        *,
        max_pages: int = 10,
        min_remaining_reserve: int | None = 200,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Paginate check runs for ``head_sha``; return ``(check_runs, incomplete)``."""
        runs: list[dict[str, Any]] = []
        incomplete = False
        for page in range(1, max_pages + 1):
            data, headers = self._request_strict_json(
                f"/repos/{owner}/{repo}/commits/{head_sha}/check-runs",
                params={"per_page": 100, "page": page},
                min_remaining_reserve=min_remaining_reserve,
            )
            if not isinstance(data, dict) or not isinstance(data.get("check_runs"), list):
                return runs, True
            batch = [item for item in data["check_runs"] if isinstance(item, dict)]
            runs.extend(batch)
            total_count = data.get("total_count")
            if not _has_next_page(headers.get("Link") or headers.get("link")) and (
                len(batch) < 100 or (isinstance(total_count, int) and len(runs) >= total_count)
            ):
                break
            if page == max_pages:
                incomplete = True
        return runs, incomplete

    def get_commit_status_paginated(
        self,
        owner: str,
        repo: str,
        head_sha: str,
        *,
        max_pages: int = 10,
        min_remaining_reserve: int | None = 200,
    ) -> tuple[str | None, int, bool]:
        """Paginate combined commit status; return ``(state, total_count, incomplete)``."""
        overall_state: str | None = None
        total_count = 0
        seen_statuses = 0
        incomplete = False
        for page in range(1, max_pages + 1):
            data, headers = self._request_strict_json(
                f"/repos/{owner}/{repo}/commits/{head_sha}/status",
                params={"per_page": 100, "page": page},
                min_remaining_reserve=min_remaining_reserve,
            )
            if not isinstance(data, dict):
                return overall_state, total_count, True
            if page == 1:
                raw_state = data.get("state")
                overall_state = str(raw_state).strip().lower() if raw_state else None
                raw_total = data.get("total_count")
                if isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0:
                    return overall_state, 0, True
                total_count = raw_total
                if total_count == 0:
                    return overall_state, 0, False
            batch = data.get("statuses") if isinstance(data.get("statuses"), list) else []
            seen_statuses += len(batch)
            if not _has_next_page(headers.get("Link") or headers.get("link")) and (seen_statuses >= total_count or len(batch) < 100):
                break
            if page == max_pages:
                incomplete = True
        return overall_state, total_count, incomplete

    def get_pull_request_files(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        limit: int = 100,
        min_remaining_reserve: int | None = 200,
    ) -> tuple[list[str], bool]:
        """Fetch up to ``limit`` changed filenames for a PR; return ``(filenames, truncated)``."""
        per_page = min(limit, 100)
        data, headers = self._request_strict_json(
            f"/repos/{owner}/{repo}/pulls/{pr_number}/files",
            params={"per_page": per_page, "page": 1},
            min_remaining_reserve=min_remaining_reserve,
        )
        if not isinstance(data, list):
            raise GitHubReadError(f"Unexpected files payload for {owner}/{repo}#{pr_number}")
        filenames = [
            str(item["filename"])
            for item in data[:limit]
            if isinstance(item, dict) and item.get("filename")
        ]
        truncated = _has_next_page(headers.get("Link") or headers.get("link")) or len(data) > limit
        return filenames, truncated

    def compare_commits(
        self,
        owner: str,
        repo: str,
        base: str,
        head: str,
        *,
        min_remaining_reserve: int | None = 200,
    ) -> dict[str, Any]:
        """Compare ``base...head`` via GitHub Compare API."""
        encoded_base = quote(base, safe="")
        encoded_head = quote(head, safe="")
        data, _ = self._request_strict_json(
            f"/repos/{owner}/{repo}/compare/{encoded_base}...{encoded_head}",
            min_remaining_reserve=min_remaining_reserve,
        )
        if not isinstance(data, dict):
            raise GitHubReadError(f"Unexpected compare payload for {owner}/{repo} {base}...{head}")
        return data

    def _log_github_request_retry(
        self,
        path: str,
        attempt: int,
        max_attempts: int,
        reason: str,
        sleep_seconds: float,
    ) -> None:
        self._logger.warning(
            "GitHub request retry",
            extra={
                "event": "github_request_retry",
                "path": path,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "reason": reason,
                "sleep_seconds": sleep_seconds,
            },
        )

    def _log_github_request_failed(self, path: str, attempts: int, reason: str) -> None:
        self._logger.warning(
            "GitHub request failed after retries",
            extra={
                "event": "github_request_failed",
                "path": path,
                "attempts": attempts,
                "reason": reason,
            },
        )

    def _log_github_rate_limit_exhausted(
        self,
        path: str,
        remaining: int,
        reset_timestamp: int | None,
        sleep_seconds: float,
    ) -> None:
        self._logger.warning(
            "GitHub rate limit exhausted",
            extra={
                "event": "github_rate_limit_exhausted",
                "path": path,
                "remaining": remaining,
                "reset_timestamp": reset_timestamp,
                "sleep_seconds": sleep_seconds,
            },
        )

    def _log_github_rate_limit_recovered(self, path: str, attempt: int) -> None:
        self._logger.warning(
            "GitHub rate limit recovered",
            extra={
                "event": "github_rate_limit_recovered",
                "path": path,
                "attempt": attempt,
            },
        )

    def _log_github_rate_limit_missing_reset(self, path: str, reset_header: str | None) -> None:
        self._logger.warning(
            "GitHub rate limit missing or malformed reset header",
            extra={
                "event": "github_rate_limit_missing_reset",
                "path": path,
                "reset_header": reset_header,
            },
        )

    def _log_permission_issue(self, path: str, response: httpx.Response) -> None:
        self._logger.warning(
            "GitHub permission or visibility issue",
            extra={
                "path": path,
                "status_code": response.status_code,
                "response_message": response.text[:200],
            },
        )

    def _log_not_found(self, path: str, response: httpx.Response) -> None:
        self._logger.warning(
            "GitHub resource not found",
            extra={
                "path": path,
                "status_code": response.status_code,
                "response_message": response.text[:200],
            },
        )


def _should_emit_pr_closed_for_timeline_close(
    timeline_events: list[dict], close_index: int, merged_at: datetime | None = None
) -> bool:
    """Skip pr_closed when the close corresponds to a merge rather than a real close.

    A merged PR emits both ``merged`` and ``closed`` timeline events at the same
    timestamp; their relative sort order is not guaranteed. Treat any close at or
    after the merge time as the merge-close (no pr_closed). Earlier closes (before
    the merge) are genuine close-without-merge events and still emit.
    """
    close_at = _parse_iso8601(timeline_events[close_index].get("created_at"))
    if merged_at and close_at and close_at >= merged_at:
        return False
    # Timeline order may be merged→closed; also scan the whole timeline for a
    # merge at the same timestamp as this close (not only events after it).
    for event in timeline_events:
        if event.get("event") != "merged":
            continue
        merged_evt_at = _parse_iso8601(event.get("created_at"))
        if close_at and merged_evt_at and close_at == merged_evt_at:
            return False
    for event in timeline_events[close_index + 1 :]:
        event_type = event.get("event")
        if event_type == "reopened":
            return True
        if event_type == "merged":
            return False
    return True


def _parse_rate_limit(headers: dict) -> RateLimitStatus:
    remaining = headers.get("X-RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset")
    remaining_val = int(remaining) if remaining and remaining.isdigit() else None
    reset_at = (
        datetime.fromtimestamp(int(reset), tz=timezone.utc) if reset and reset.isdigit() else None
    )
    return RateLimitStatus(remaining=remaining_val, reset_at=reset_at)


def _has_next_page(link_header: str | None) -> bool:
    if not link_header:
        return False
    return 'rel="next"' in link_header


def _parse_iso8601(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_bot_user(user: dict) -> bool:
    user_type = (user.get("type") or "").lower()
    login = (user.get("login") or "").lower()
    return user_type == "bot" or login.endswith("[bot]")


def _extract_linked_issue_numbers(pr_body: str) -> list[int]:
    """Extract issue numbers from PR body that are explicitly closed/fixed/resolved.

    Only matches closing-keyword patterns: closes #123, fixes #456, resolves #789.
    Does not match bare #number references to avoid unrelated issue lookups.
    Returns list of unique issue numbers (integers).
    """
    if not pr_body:
        return []
    # Only match explicit closing keywords + #number (optional backticks around #num)
    pattern = r"(?<![^\W_])(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved):?\s+`?#(\d+)`?"
    issue_numbers = set()
    for match in re.finditer(pattern, pr_body, re.IGNORECASE):
        try:
            issue_numbers.add(int(match.group(1)))
        except (ValueError, IndexError):
            continue
    return sorted(list(issue_numbers))


def _detect_reverted_pr(
    pr: dict,
    owner: str,
    repo: str,
    request_fn: Callable[..., httpx.Response | None],
) -> int | None:
    """Detect if a PR reverts another PR.

    Checks PR title/body and commit messages for revert patterns.
    Returns the PR number being reverted, or None if not a revert.
    """
    pr_title = (pr.get("title") or "").lower()
    pr_body = (pr.get("body") or "").lower()
    combined_text = f"{pr_title} {pr_body}"

    # Match: revert #123, reverts #123, rollback #123, etc.
    revert_patterns = [
        r"(?:revert|reverts|reverted|rollback|rollbacks|rollbacked)\s+#(\d+)",
    ]
    for pattern in revert_patterns:
        matches = re.finditer(pattern, combined_text, re.IGNORECASE)
        for match in matches:
            try:
                return int(match.group(1))
            except (ValueError, IndexError):
                continue

    # Also check commit messages (if PR has commits)
    pr_number = pr.get("number")
    if pr_number:
        try:
            # Get commits for this PR
            response = request_fn(
                "GET",
                f"/repos/{owner}/{repo}/pulls/{pr_number}/commits",
                allow_404=True,
            )
            if response is not None and response.status_code == 200:
                commits = response.json()
                for commit in commits:
                    commit_msg = (commit.get("commit", {}).get("message") or "").lower()
                    for pattern in revert_patterns:
                        matches = re.finditer(pattern, commit_msg, re.IGNORECASE)
                        for match in matches:
                            try:
                                return int(match.group(1))
                            except (ValueError, IndexError):
                                continue
        except Exception as e:  # noqa: BLE001
            # Network errors, etc. - skip commit check
            import logging
            logger = logging.getLogger("GitHubRestAdapter")
            logger.debug(
                "Failed to check commits for revert detection",
                exc_info=True,
                extra={
                    "owner": owner,
                    "repo": repo,
                    "pr_number": pr_number,
                    "error": str(e),
                },
            )
    return None


def _check_pr_ci_status(
    pr: dict,
    owner: str,
    repo: str,
    request_fn: Callable[..., httpx.Response | None],
) -> bool:
    """Check if PR was merged with failing CI status.

    Returns True if merged_at exists and CI checks failed at merge time.
    Uses GitHub Checks API to check status.
    """
    merged_at = pr.get("merged_at")
    merge_sha = pr.get("merge_commit_sha")
    if not merged_at or not merge_sha:
        return False

    try:
        # Check check runs for the merge commit
        response = request_fn(
            "GET",
            f"/repos/{owner}/{repo}/commits/{merge_sha}/check-runs",
            allow_404=True,
        )
        if response is not None and response.status_code == 200:
            data = response.json()
            check_runs = data.get("check_runs", [])
            # If any check run failed, CI failed
            for run in check_runs:
                conclusion = (run.get("conclusion") or "").lower()
                if conclusion == "failure":
                    return True
        # Also check status API (legacy status checks)
        status_response = request_fn(
            "GET",
            f"/repos/{owner}/{repo}/commits/{merge_sha}/status",
            allow_404=True,
        )
        if status_response is not None and status_response.status_code == 200:
            status_data = status_response.json()
            state = (status_data.get("state") or "").lower()
            if state == "failure":
                return True
    except Exception as e:  # noqa: BLE001
        # Network errors, etc. - assume CI passed (fail closed)
        import logging
        logger = logging.getLogger("GitHubRestAdapter")
        logger.debug(
            "Failed to check CI status for PR",
            exc_info=True,
            extra={
                "owner": owner,
                "repo": repo,
                "pr_number": pr.get("number"),
                "merge_sha": merge_sha,
                "error": str(e),
            },
        )
    return False


def _issue_payload(issue: dict) -> dict:
    payload: dict = {
        "issue_number": issue.get("number"),
        "title": issue.get("title"),
        "state": issue.get("state"),
        "labels": [label.get("name") for label in issue.get("labels") or []],
    }
    logins: list[str] = []
    seen: set[str] = set()
    assignee = issue.get("assignee")
    if isinstance(assignee, dict) and assignee.get("login"):
        login = str(assignee["login"]).strip()
        if login:
            logins.append(login)
            seen.add(login.lower())
    for entry in issue.get("assignees") or []:
        if not isinstance(entry, dict):
            continue
        login = str(entry.get("login") or "").strip()
        if not login or login.lower() in seen:
            continue
        logins.append(login)
        seen.add(login.lower())
    if logins:
        payload["assignee"] = logins[0]
        payload["assignees"] = logins
    closed_by = issue.get("closed_by")
    if isinstance(closed_by, dict) and closed_by.get("login"):
        payload["closed_by"] = closed_by["login"]
    return payload


def _repo_name_from_search_issue(item: dict, org: str) -> str | None:
    """Extract short repo name from a Search API issue/PR item."""
    repository_url = item.get("repository_url")
    if isinstance(repository_url, str) and repository_url:
        # https://api.github.com/repos/{org}/{repo}
        parts = repository_url.rstrip("/").split("/")
        if len(parts) >= 2:
            return parts[-1]
    html_url = item.get("html_url")
    if isinstance(html_url, str) and html_url:
        # https://github.com/{org}/{repo}/pull/{n}
        marker = f"github.com/{org}/"
        idx = html_url.find(marker)
        if idx >= 0:
            rest = html_url[idx + len(marker) :]
            return rest.split("/", 1)[0] or None
    return None


def _pr_status_from_search_issue(item: dict) -> str:
    """Classify a Search API PR item as open, merged, or closed (unmerged)."""
    state = str(item.get("state") or "").strip().lower()
    pull_request = item.get("pull_request") if isinstance(item.get("pull_request"), dict) else {}
    merged_at = pull_request.get("merged_at")
    if state == "open":
        return "open"
    if merged_at:
        return "merged"
    return "closed"


def _load_repo_filter() -> RepoFilterConfig | None:
    config = get_active_config()
    if not config:
        return None
    return config.github.repos


def _load_user_fallback() -> bool:
    config = get_active_config()
    if not config:
        return False
    return config.github.user_fallback


def _apply_repo_filter(
    repos: Sequence[dict],
    repo_filter: RepoFilterConfig | None,
    logger: logging.Logger,
) -> list[dict]:
    """Filter repos according to config. Returns a new list, never mutates input."""
    if repo_filter is None:
        logger.info(
            "Repo filter disabled; ingesting all repositories",
            extra={"mode": "all", "before": len(repos), "after": len(repos)},
        )
        return list(repos)

    if not repos:
        logger.info("No repositories available to apply repo filter", extra={"mode": repo_filter.mode})
        return []

    names = {name.strip() for name in repo_filter.names}
    # GitHub repository names are case-insensitive, so match them the same way
    # as is_repo_allowed does (e.g. "gitcord" in the config matches "Gitcord").
    names_lower = {name.lower() for name in names}
    if repo_filter.mode == "allow":
        allowed = [repo for repo in repos if repo["name"].lower() in names_lower]
    else:
        allowed = [repo for repo in repos if repo["name"].lower() not in names_lower]
    allowed_names = {repo["name"] for repo in allowed}
    skipped = sorted(repo["name"] for repo in repos if repo["name"] not in allowed_names)

    logger.info(
        "Applied repo filter",
        extra={
            "mode": repo_filter.mode,
            "before": len(repos),
            "after": len(allowed),
        },
    )
    if not allowed:
        logger.warning(
            "All repositories filtered out",
            extra={"mode": repo_filter.mode, "requested": sorted(names)},
        )
    if skipped:
        logger.debug("Skipped repositories", extra={"repos": skipped})
    return allowed
