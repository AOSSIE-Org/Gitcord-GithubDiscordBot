"""PR health dashboard: fetch and format PR status for maintainer triage.

Provides at-a-glance health assessment of open PRs including CI status,
CodeRabbit review comments, merge conflicts, and review state.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
from dataclasses import dataclass
from typing import Any

from ghdcbot.config.access import cfg_get
from ghdcbot.core.validation import is_valid_github_repo_name
from ghdcbot.engine.notifications import _sanitize_discord_title, is_completed_checklist_only
from ghdcbot.engine.pr_context import current_review_states

logger = logging.getLogger(__name__)

# Backward compatibility alias for _cfg_get
_cfg_get = cfg_get
sanitize_discord_title = _sanitize_discord_title

# Default CodeRabbit bot logins (matches notifications.py pattern).
_DEFAULT_CODERABBIT_BOT_LOGINS = ["coderabbitai", "coderabbitai[bot]"]

# Maximum PRs per invocation to stay within Discord interaction timeout.
PR_STATUS_MAX_PRS = 25

# Maximum candidate repositories to probe when auto-detecting repo for a PR.
RESOLVE_REPO_MAX_CANDIDATES = 25

# Maximum concurrent repository probe requests.
RESOLVE_REPO_MAX_CONCURRENCY = 5


def is_repo_allowed(repo_filter: Any, repo_name: str) -> bool:
    """Check whether a repository is valid and permitted by the configured RepoFilterConfig."""
    if not is_valid_github_repo_name(repo_name):
        return False
    if not repo_filter:
        return True
    if isinstance(repo_filter, dict):
        names = repo_filter.get("names", [])
        mode = repo_filter.get("mode", "allow")
    else:
        names = getattr(repo_filter, "names", [])
        mode = getattr(repo_filter, "mode", "allow")
    filter_names = {name.strip().lower() for name in names}
    candidate = (repo_name or "").strip().lower()
    if mode == "allow":
        return candidate in filter_names
    if mode == "deny":
        return candidate not in filter_names
    return True


def validate_repo_access(repo_filter: Any, repo_name: str) -> str | None:
    """Return a user-facing error message if ``repo_name`` is invalid or disallowed."""
    cleaned = repo_name.strip() if isinstance(repo_name, str) else ""
    if not is_valid_github_repo_name(cleaned):
        return "❌ Invalid repository name format."
    if not is_repo_allowed(repo_filter, cleaned):
        return f"❌ Repository **{cleaned}** is not allowed by Gitcord configuration."
    return None


def get_configured_repo_names(config: Any) -> list[str]:
    """Extract repository names configured in Gitcord configuration.

    Collects repository names from:
    1. config.github.repos.names (when mode is 'allow')
    2. config.discord.pr_open_channels (keys)
    3. config.repo_contributor_roles (keys)

    Returns a deduplicated list of repository names preserving configuration order.
    """
    repo_names: list[str] = []
    seen: set[str] = set()

    def _add(name: Any) -> None:
        if isinstance(name, str):
            cleaned = name.strip()
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                repo_names.append(cleaned)

    if not config:
        return repo_names

    # 1. github.repos.names (allow mode)
    github_cfg = cfg_get(config, "github")
    if github_cfg:
        repos_cfg = cfg_get(github_cfg, "repos")
        if repos_cfg:
            if isinstance(repos_cfg, (list, tuple)):
                for r in repos_cfg:
                    _add(r)
            else:
                mode = cfg_get(repos_cfg, "mode", "allow") or "allow"
                names = cfg_get(repos_cfg, "names")

                if mode == "allow" and isinstance(names, (list, tuple)):
                    for r in names:
                        _add(r)

    # 2. discord.pr_open_channels
    discord_cfg = cfg_get(config, "discord")
    if discord_cfg:
        pr_open_channels = cfg_get(discord_cfg, "pr_open_channels")
        if isinstance(pr_open_channels, dict):
            for r in pr_open_channels:
                _add(r)

    # 3. repo_contributor_roles
    contributor_roles = cfg_get(config, "repo_contributor_roles")
    if isinstance(contributor_roles, dict):
        for r in contributor_roles:
            _add(r)

    return repo_names


def filter_repo_suggestions(configured_repos: list[str], current: str) -> list[str]:
    """Filter configured repositories by prefix/substring match, up to 25 items."""
    curr = (current or "").strip().lower()
    if not curr:
        return configured_repos[:25]
    prefix_matches = [r for r in configured_repos if r.lower().startswith(curr)]
    substring_matches = [
        r for r in configured_repos if curr in r.lower() and not r.lower().startswith(curr)
    ]
    return (prefix_matches + substring_matches)[:25]


async def get_repo_suggestions(config: Any, github_adapter: Any, current: str) -> list[str]:
    """Discover permitted org repos off the event loop, with a bounded fallback."""
    names = get_configured_repo_names(config)
    list_repos = getattr(github_adapter, "list_org_repo_names", None)
    if callable(list_repos):
        try:
            # The adapter caches discovery; leave time to acknowledge autocomplete.
            discovered = await asyncio.wait_for(asyncio.to_thread(list_repos), timeout=1.5)
            if discovered:
                names = [*discovered, *names]
        except Exception:
            logger.warning("Repository autocomplete discovery failed; using config", exc_info=True)
    repo_filter = cfg_get(cfg_get(config, "github"), "repos")
    unique = {}
    for name in names:
        if isinstance(name, str) and name.strip() and is_repo_allowed(repo_filter, name):
            unique.setdefault(name.strip().lower(), name.strip())
    return filter_repo_suggestions(sorted(unique.values(), key=str.lower), current)


async def resolve_repo_for_pr(
    config: Any,
    github_adapter: Any,
    pr_number: int,
    repo: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve repository name for a PR status query.

    If ``repo`` is specified:
      - Validates against configured repo filters.
      - Returns (repo_name, None) or (None, error_message).

    If ``repo`` is omitted:
      - Reads configured repositories from Gitcord config.
      - If exactly one repo is configured, uses it directly (zero overhead).
      - If multiple repos are configured, scans them concurrently for ``pr_number``.
        - Exactly one match: uses that repo.
        - Multiple matches: asks user to disambiguate.
        - No matches: informs user which configured repos were checked.
      - If no repos are configured, prompts user to provide ``repo``.

    Returns:
      (repo_name, error_message)
    """
    repo_filter = None
    if config:
        github_cfg = cfg_get(config, "github")
        if github_cfg:
            repo_filter = cfg_get(github_cfg, "repos")

    # Case 1: User explicitly provided repo
    if repo and repo.strip():
        cleaned = repo.strip()
        err = validate_repo_access(repo_filter, cleaned)
        if err:
            return None, err
        return cleaned, None

    # Case 2: Auto-detect from Gitcord config
    # Channel/role maps may list repos outside github.repos; honor the filter.
    configured_repos = [
        candidate
        for candidate in get_configured_repo_names(config)
        if is_repo_allowed(repo_filter, candidate)
    ]
    if not configured_repos:
        return (
            None,
            "❌ Please specify `repo` (no allowed repositories found in Gitcord configuration).",
        )

    if len(configured_repos) == 1:
        return configured_repos[0], None

    # Multiple repos configured: check which one contains this PR number
    org = ""
    if config:
        github_cfg = cfg_get(config, "github")
        if github_cfg:
            org = cfg_get(github_cfg, "org", "") or ""

    candidates = configured_repos[:RESOLVE_REPO_MAX_CANDIDATES]
    semaphore = asyncio.Semaphore(RESOLVE_REPO_MAX_CONCURRENCY)

    async def _check_repo(candidate: str) -> bool:
        async with semaphore:
            try:
                get_pr = getattr(github_adapter, "get_pull_request", None)
                if not callable(get_pr):
                    return False
                pr = await asyncio.to_thread(get_pr, org, candidate, int(pr_number))
                return bool(pr)
            except Exception:
                return False

    results = await asyncio.gather(*[_check_repo(r) for r in candidates])
    matching = [r for r, ok in zip(candidates, results) if ok]

    if len(matching) == 1:
        return matching[0], None

    if len(matching) > 1:
        repo_list = ", ".join(f"`{r}`" for r in matching)
        return (
            None,
            (
                f"❌ Found PR **#{pr_number}** in multiple configured repositories: {repo_list}. "
                "Please specify which repository using `repo:<name>`."
            ),
        )

    repo_list = ", ".join(f"`{r}`" for r in candidates)
    return (
        None,
        (
            f"❌ PR **#{pr_number}** not found in configured repositories ({repo_list}). "
            "Please check the PR number or specify the repository with `repo:<name>`."
        ),
    )


@dataclass(frozen=True)
class PRHealthStatus:
    """Health assessment for a single pull request."""

    repo: str
    number: int
    title: str
    author: str
    html_url: str
    ci_status: str  # "passing" | "failing" | "pending" | "unknown"
    mergeable: bool | None  # True | False | None (unknown)
    review_state: str  # "approved" | "changes_requested" | "review_comment" | "awaiting_review"
    approved_count: int
    changes_requested_count: int
    has_coderabbit_comments: bool
    coderabbit_comment_count: int
    is_draft: bool
    state: str = "open"  # "open" | "merged" | "closed"
    data_unavailable: bool = False
    ci_incomplete: bool = False

    @property
    def health_indicator(self) -> str:
        """Compute overall health: safe_to_merge | needs_attention | blocked | draft | merged | closed | unavailable."""
        if self.state == "merged":
            return "merged"
        if self.state == "closed":
            return "closed"
        if self.data_unavailable:
            return "unavailable"
        if self.is_draft:
            return "draft"
        # Blocked conditions: CI failing or merge conflicts
        if self.ci_status == "failing":
            return "blocked"
        if self.mergeable is False:
            return "blocked"
        if self.review_state == "changes_requested":
            return "blocked"
        # Safe to merge: CI passing/unknown (when fetch completed), approved, mergeable, no CodeRabbit
        if (
            self.review_state == "approved"
            and not self.ci_incomplete
            and self.ci_status in ("passing", "unknown")
            and self.mergeable is not False
            and not self.has_coderabbit_comments
        ):
            return "safe_to_merge"
        # Everything else needs attention
        return "needs_attention"


def fetch_pr_health(
    github_adapter: Any,
    owner: str,
    repo: str,
    pr_number: int,
    coderabbit_bot_logins: list[str] | None = None,
) -> PRHealthStatus | None:
    """Fetch and compute health status for a single PR.

    Returns None if the PR does not exist or is inaccessible.
    """
    pr = github_adapter.get_pull_request(owner, repo, pr_number)
    if not pr:
        return None

    pr_state = (pr.get("state") or "open").strip().lower()
    is_merged = bool(pr.get("merged") or pr.get("merged_at"))
    if is_merged or pr_state == "merged":
        state = "merged"
    elif pr_state == "closed":
        state = "closed"
    else:
        state = "open"

    user = pr.get("user") or {}

    # If merged or closed, return immediately without querying check runs, threads, reviews
    if state in ("merged", "closed"):
        return PRHealthStatus(
            repo=repo,
            number=pr_number,
            title=(pr.get("title") or "Untitled").strip(),
            author=user.get("login") or "unknown",
            html_url=pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{pr_number}",
            ci_status="unknown",
            mergeable=None,
            review_state="unknown",
            approved_count=0,
            changes_requested_count=0,
            has_coderabbit_comments=False,
            coderabbit_comment_count=0,
            is_draft=False,
            state=state,
        )

    # CI status from check runs
    head_sha = (pr.get("head") or {}).get("sha")
    ci_status = "unknown"
    ci_incomplete = False
    if head_sha:
        check_runs = github_adapter.get_pull_request_check_runs(
            owner, repo, head_sha
        )
        if check_runs is None:
            ci_incomplete = True
        else:
            ci_incomplete = bool(getattr(check_runs, "is_incomplete", False))
            computed_ci = _compute_ci_status(check_runs)
            if ci_incomplete and computed_ci != "failing":
                ci_status = "unknown"
            else:
                ci_status = computed_ci

    # Reviews (separate human reviews and bot reviews)
    bot_logins = coderabbit_bot_logins or _DEFAULT_CODERABBIT_BOT_LOGINS
    bot_logins_lower = [x.strip().lower() for x in bot_logins if x]

    reviews = github_adapter.get_pull_request_reviews(owner, repo, pr_number)
    if reviews is None or getattr(reviews, "incomplete", False):
        logger.warning(
            "Failed or incomplete reviews read for PR health; returning unavailable health result",
            extra={"repo": repo, "pr_number": pr_number},
        )
        return PRHealthStatus(
            repo=repo,
            number=pr_number,
            title=(pr.get("title") or "Untitled").strip(),
            author=user.get("login") or "unknown",
            html_url=pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{pr_number}",
            ci_status=ci_status,
            mergeable=pr.get("mergeable"),
            review_state="unknown",
            approved_count=0,
            changes_requested_count=0,
            has_coderabbit_comments=False,
            coderabbit_comment_count=0,
            is_draft=bool(pr.get("draft", False)),
            state="open",
            data_unavailable=True,
        )

    human_reviews = [
        r for r in reviews
        if ((r.get("user") or {}).get("login") or "").strip().lower() not in bot_logins_lower
    ]
    coderabbit_reviews = [
        r for r in reviews
        if ((r.get("user") or {}).get("login") or "").strip().lower() in bot_logins_lower
    ]

    states = current_review_states(human_reviews)
    approved_count = states.count("APPROVED")
    changes_requested_count = states.count("CHANGES_REQUESTED")
    comment_review_count = sum(
        1
        for r in human_reviews
        if (r.get("state") or "").upper() in ("COMMENT", "COMMENTED")
    )

    if changes_requested_count > 0:
        review_state = "changes_requested"
    elif approved_count > 0:
        review_state = "approved"
    elif comment_review_count > 0:
        review_state = "review_comment"
    else:
        review_state = "awaiting_review"

    # Check if latest CodeRabbit review is APPROVED
    coderabbit_approved = False
    if coderabbit_reviews:
        # Latest review from CodeRabbit
        latest_cr_review = coderabbit_reviews[-1]
        if (latest_cr_review.get("state") or "").upper() == "APPROVED":
            coderabbit_approved = True

    # CodeRabbit inline review comments & unresolved review threads
    coderabbit_count = 0
    comments_unavailable = False
    if not coderabbit_approved:
        # First check GraphQL review threads (returns list of threads if supported/available, None on error)
        get_threads = getattr(github_adapter, "get_pull_request_review_threads", None)
        raw_threads = None
        if callable(get_threads):
            try:
                raw_threads = get_threads(owner, repo, pr_number)
            except Exception as exc:
                logger.debug(
                    "Failed to fetch review threads for PR health",
                    extra={"repo": repo, "pr_number": pr_number, "error": str(exc)},
                )
                raw_threads = None
        if isinstance(raw_threads, list):
            if bool(
                getattr(raw_threads, "incomplete", False)
                or getattr(raw_threads, "truncated", False)
            ):
                logger.debug(
                    "Incomplete review threads read for PR health; returning unavailable health result",
                    extra={"repo": repo, "pr_number": pr_number},
                )
                return PRHealthStatus(
                    repo=repo,
                    number=pr_number,
                    title=(pr.get("title") or "Untitled").strip(),
                    author=user.get("login") or "unknown",
                    html_url=pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{pr_number}",
                    ci_status=ci_status,
                    mergeable=pr.get("mergeable"),
                    review_state=review_state,
                    approved_count=approved_count,
                    changes_requested_count=changes_requested_count,
                    has_coderabbit_comments=False,
                    coderabbit_comment_count=0,
                    is_draft=bool(pr.get("draft", False)),
                    state="open",
                    data_unavailable=True,
                )
            for t in raw_threads:
                if isinstance(t, dict):
                    authors = t.get("authors") or []
                    if any(a in bot_logins_lower for a in authors):
                        if not t.get("is_resolved") and not t.get("is_outdated"):
                            coderabbit_count += 1
        else:
            # Fallback to REST review comments if GraphQL is unavailable or encountered an error
            get_comments = getattr(github_adapter, "get_pull_request_review_comments", None)
            if callable(get_comments):
                try:
                    comments = get_comments(owner, repo, pr_number)
                    if comments is None:
                        comments_unavailable = True
                    elif isinstance(comments, list):
                        coderabbit_count = sum(
                            1
                            for c in comments
                            if isinstance(c, dict)
                            and _is_active_coderabbit_comment(c, bot_logins_lower, head_sha)
                        )
                except Exception as exc:
                    comments_unavailable = True
                    logger.debug(
                        "Failed to fetch review comments for PR health",
                        extra={"repo": repo, "pr_number": pr_number, "error": str(exc)},
                    )

    user = pr.get("user") or {}
    return PRHealthStatus(
        repo=repo,
        number=pr_number,
        title=(pr.get("title") or "Untitled").strip(),
        author=user.get("login") or "unknown",
        html_url=pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{pr_number}",
        ci_status=ci_status,
        mergeable=pr.get("mergeable"),
        review_state=review_state,
        approved_count=approved_count,
        changes_requested_count=changes_requested_count,
        has_coderabbit_comments=coderabbit_count > 0,
        coderabbit_comment_count=coderabbit_count,
        is_draft=bool(pr.get("draft", False)),
        state="open",
        data_unavailable=comments_unavailable,
        ci_incomplete=ci_incomplete,
    )


def fetch_all_open_pr_health(
    github_adapter: Any,
    org: str,
    coderabbit_bot_logins: list[str] | None = None,
    max_prs: int | None = PR_STATUS_MAX_PRS,
    skip: int = 0,
    repo: str | None = None,
    open_pr_snapshot: list[dict] | None = None,
    open_pr_snapshot_initialized: bool = False,
) -> tuple[list[PRHealthStatus], int]:
    """Fetch health for open PRs in the configured org.

    When ``max_prs`` is ``None``, fetches all open PRs from ``skip`` onward so
    callers can filter and paginate across the complete org/repo set.
    ``open_pr_snapshot`` is a mutable list holding the original open-PR snapshot.
    ``open_pr_snapshot_initialized`` is False for the initial fetch and True for
    subsequent calls that reuse the snapshot.
    Without a snapshot, open PRs are listed normally for backward compatibility.
    Returns (health_list, total_open_count).
    """
    if open_pr_snapshot is not None and open_pr_snapshot_initialized:
        all_open_prs = list(open_pr_snapshot)
    else:
        incomplete_repos: frozenset[str] | None = None
        with_status = getattr(github_adapter, "list_open_pull_requests_with_status", None)
        if callable(with_status):
            try:
                res = with_status(repo=repo)
            except TypeError:
                res = with_status()
            if isinstance(res, tuple) and len(res) == 3 and isinstance(res[1], bool):
                all_open_prs, incomplete, incomplete_repos = list(res[0]), res[1], frozenset(res[2])
            elif isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], bool):
                all_open_prs, incomplete = list(res[0]), res[1]
            else:
                all_open_prs = list(github_adapter.list_open_pull_requests())
                incomplete = True
        else:
            all_open_prs = list(github_adapter.list_open_pull_requests())
            incomplete = False
        if repo:
            clean_repo = repo.strip().lower()
            if incomplete_repos is not None:
                if "*" in incomplete_repos or clean_repo in incomplete_repos:
                    raise RuntimeError("Open pull request listing is incomplete; please retry.")
            elif incomplete:
                raise RuntimeError("Open pull request listing is incomplete; please retry.")
        elif incomplete:
            raise RuntimeError("Open pull request listing is incomplete; please retry.")
        if open_pr_snapshot is not None:
            open_pr_snapshot[:] = all_open_prs
    if repo:
        clean_repo = repo.strip().lower()
        all_open_prs = [
            pr for pr in all_open_prs
            if pr.get("repo") and str(pr.get("repo")).strip().lower() == clean_repo
        ]
    total = len(all_open_prs)

    # Apply pagination (or take all from skip onward when max_prs is None)
    if max_prs is None:
        page_prs = all_open_prs[skip:] if skip > 0 else all_open_prs
    else:
        page_prs = all_open_prs[skip : skip + max_prs]

    def _fetch_one(pr: dict) -> PRHealthStatus | None:
        r = pr.get("repo")
        n = pr.get("number")
        if not r or n is None:
            return None
        try:
            return fetch_pr_health(
                github_adapter, org, r, n, coderabbit_bot_logins
            )
        except Exception as exc:
            logger.warning(
                "Failed to fetch health for PR",
                extra={"repo": r, "number": n, "error": str(exc)},
            )
            return None

    if not page_prs:
        return [], total

    # Run up to 5 concurrent fetches in parallel worker threads
    workers = min(5, len(page_prs))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        raw_results = list(executor.map(_fetch_one, page_prs))

    results = [r for r in raw_results if r is not None]
    return results, total


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

_HEALTH_EMOJI = {
    "safe_to_merge": "🟢",
    "needs_attention": "🟡",
    "blocked": "🔴",
    "draft": "⬜",
    "unavailable": "⚠️",
}
HEALTH_EMOJI = _HEALTH_EMOJI

_CI_EMOJI = {
    "passing": "✅",
    "failing": "❌",
    "pending": "⏳",
    "unknown": "❓",
}
CI_EMOJI = _CI_EMOJI

_CI_LABEL = {
    "passing": "Passing",
    "failing": "Failing",
    "pending": "In Progress",
    "unknown": "Unknown",
}
CI_LABEL = _CI_LABEL

_REVIEW_EMOJI = {
    "approved": "✅",
    "changes_requested": "🔄",
    "review_comment": "💬",
    "awaiting_review": "⏳",
}
REVIEW_EMOJI = _REVIEW_EMOJI

_REVIEW_LABEL = {
    "approved": "Approved",
    "changes_requested": "Changes Requested",
    "review_comment": "Comment Review",
    "awaiting_review": "Awaiting Review",
}
REVIEW_LABEL = _REVIEW_LABEL

_HEALTH_LABEL = {
    "safe_to_merge": "🟢 Safe to Merge",
    "needs_attention": "🟡 Needs Attention",
    "blocked": "🔴 Blocked",
    "draft": "⬜ Draft",
    "merged": "🟣 Merged",
    "closed": "🔴 Closed",
    "unavailable": "⚠️ Unavailable (review/thread data incomplete)",
}
HEALTH_LABEL = _HEALTH_LABEL

# Sort priority: blocked first (maintainer needs to know what's stuck), then
# needs_attention, then safe_to_merge, then drafts last.
_HEALTH_SORT_ORDER = {
    "blocked": 0,
    "needs_attention": 1,
    "safe_to_merge": 2,
    "draft": 3,
    "unavailable": 4,
}
HEALTH_SORT_ORDER = _HEALTH_SORT_ORDER


def sort_and_count_pr_statuses(
    statuses: list[PRHealthStatus],
    filter_health: str | None = None,
) -> tuple[list[PRHealthStatus], dict[str, int], list[PRHealthStatus]]:
    """Sort statuses by triage priority, count health buckets, and apply optional health filter."""
    sorted_statuses = sorted(
        statuses,
        key=lambda s: (_HEALTH_SORT_ORDER.get(s.health_indicator, 99), s.repo, s.number),
    )
    counts = {"safe_to_merge": 0, "needs_attention": 0, "blocked": 0, "draft": 0, "unavailable": 0}
    for s in sorted_statuses:
        counts[s.health_indicator] = counts.get(s.health_indicator, 0) + 1
    if filter_health:
        filtered = [s for s in sorted_statuses if s.health_indicator == filter_health]
    else:
        filtered = sorted_statuses
    return sorted_statuses, counts, filtered


def format_single_pr_status(status: PRHealthStatus, org: str) -> str:
    """Format a detailed health report for a single PR."""
    lines: list[str] = []

    # Header
    safe_title = _truncate(_sanitize_discord_title(status.title), 80)
    lines.append(f"**{status.repo}#{status.number}** — {safe_title}")
    lines.append(f"👤 **Author:** {status.author}")
    lines.append("")

    # If merged or closed, just show that it's Merged or Closed and nothing on it
    if status.state == "merged":
        lines.append("🟣 **Status:** Merged")
        return "\n".join(lines)

    if status.state == "closed":
        lines.append("🔴 **Status:** Closed")
        return "\n".join(lines)

    # CI
    ci_emoji = _CI_EMOJI.get(status.ci_status, "❓")
    ci_label = _CI_LABEL.get(status.ci_status, "Unknown")
    lines.append(f"{ci_emoji} **CI:** {ci_label}")

    # CodeRabbit
    if status.data_unavailable:
        lines.append("⚠️ **CodeRabbit:** Unavailable (review/thread data incomplete)")
    elif status.has_coderabbit_comments:
        lines.append(
            f"🟡 **CodeRabbit:** {status.coderabbit_comment_count} suggestion"
            f"{'s' if status.coderabbit_comment_count != 1 else ''} pending"
        )
    else:
        lines.append("✅ **CodeRabbit:** No pending suggestions")

    # Merge conflicts
    if status.mergeable is False:
        lines.append("⚠️ **Merge Conflicts:** Yes")
    elif status.mergeable is True:
        lines.append("✅ **Mergeable:** Yes")
    else:
        lines.append("❓ **Mergeable:** Unknown")

    # Reviews
    review_emoji = _REVIEW_EMOJI.get(status.review_state, "❓")
    review_label = (
        "Unavailable (read failed or incomplete)"
        if status.data_unavailable and status.review_state == "unknown"
        else _REVIEW_LABEL.get(status.review_state, "Unknown")
    )
    review_detail = review_label
    if status.approved_count > 0:
        review_detail += f" ({status.approved_count} approval{'s' if status.approved_count != 1 else ''})"
    if status.changes_requested_count > 0:
        review_detail += f" ({status.changes_requested_count} change request{'s' if status.changes_requested_count != 1 else ''})"
    lines.append(f"{review_emoji} **Review:** {review_detail}")

    # Draft
    if status.is_draft:
        lines.append("📝 **Draft:** Yes")

    lines.append("")
    lines.append("──────────")
    health_label = _HEALTH_LABEL.get(status.health_indicator, "Unknown")
    lines.append(f"📊 **Health:** {health_label}")

    return "\n".join(lines)


def format_all_pr_status(
    statuses: list[PRHealthStatus],
    org: str,
    skip: int = 0,
    total: int = 0,
    filter_health: str | None = None,
    *,
    all_counts: dict[str, int] | None = None,
    total_all: int | None = None,
    omitted_on_page: int = 0,
    partial_loaded: int | None = None,
    load_failed: bool = False,
) -> list[str]:
    """Format a triage-priority sorted summary for multiple PRs.

    Returns a list of message strings, each ≤2000 chars (Discord limit).
    """
    if not statuses:
        if filter_health:
            filter_label = _HEALTH_LABEL.get(filter_health, filter_health)
            overall_total = total_all if total_all is not None else total
            return [
                (
                    f"📋 **PR Status Dashboard** *(Filtered: {filter_label})*\n\n"
                    f"Showing 0 matching ({overall_total} total open)\n\n"
                    f"*No PRs currently matching filter '{filter_label}'.*"
                )
            ]
        overall_total = total_all if total_all is not None else total
        if overall_total == 0:
            return ["📋 **PR Status Dashboard**\n\nNo open PRs found in configured repos."]
        if total == 0 and total_all is not None and total_all > 0:
            return [
                (
                    f"📋 **PR Status Dashboard**\n\n"
                    f"Found {total_all} open PR{'s' if total_all != 1 else ''}, "
                    "but PR health could not be loaded. "
                    "Use **Refresh** or **Show All Open PRs** to retry."
                )
            ]
        return [
            (
                f"📋 **PR Status Dashboard**\n\n"
                f"No PRs in range (skip={skip}, total={total}). "
                f"Use **Show All Open PRs** to restart from the beginning."
            )
        ]

    _, page_counts, filtered_statuses = sort_and_count_pr_statuses(
        statuses, filter_health=filter_health
    )
    counts = all_counts if all_counts is not None else page_counts
    overall_total = total_all if total_all is not None else total

    # Build header
    header_title = "📋 **PR Status Dashboard**"
    if filter_health:
        filter_label = _HEALTH_LABEL.get(filter_health, filter_health)
        header_title += f" *(Filtered: {filter_label})*"

    if all_counts is not None and filter_health and filtered_statuses:
        if total > len(filtered_statuses) or skip > 0:
            showing_line = (
                f"Showing {skip + 1}–{skip + len(filtered_statuses)} of {total} matching "
                f"({overall_total} total open)"
            )
        else:
            showing_line = f"Showing {len(filtered_statuses)} matching ({overall_total} total open)"
    elif all_counts is not None and (total > len(filtered_statuses) or skip > 0) and filtered_statuses:
        showing_line = (
            f"Showing {skip + 1}–{skip + len(filtered_statuses)} of {total} "
            f"open PR{'s' if total != 1 else ''}"
        )
    else:
        showing_line = (
            f"Showing {len(filtered_statuses)} of {total} open PR{'s' if total != 1 else ''}"
        )

    header_lines = [
        header_title,
        "",
        showing_line,
    ]
    summary_parts = []
    if counts["blocked"] > 0:
        summary_parts.append(f"🔴 {counts['blocked']} blocked")
    if counts["needs_attention"] > 0:
        summary_parts.append(f"🟡 {counts['needs_attention']} need attention")
    if counts["safe_to_merge"] > 0:
        summary_parts.append(f"🟢 {counts['safe_to_merge']} safe to merge")
    if counts["draft"] > 0:
        summary_parts.append(f"⬜ {counts['draft']} draft")
    if counts.get("unavailable", 0) > 0:
        summary_parts.append(f"⚠️ {counts['unavailable']} unavailable")
    if summary_parts:
        header_lines.append(" · ".join(summary_parts))
    if partial_loaded is not None and overall_total > partial_loaded:
        if load_failed:
            header_lines.append(
                f"⚠️ Loaded {partial_loaded} of {overall_total} open PRs — "
                "failed to load remaining PRs; counts and filters are partial. "
                "Use **Refresh** to retry."
            )
        else:
            header_lines.append(
                f"⏳ Loaded {partial_loaded} of {overall_total} open PRs — "
                "counts and filters are partial until loading completes."
            )
    header_lines.append("")

    header = "\n".join(header_lines)

    if not filtered_statuses:
        filter_label = _HEALTH_LABEL.get(filter_health, filter_health) if filter_health else ""
        pr_lines = [f"*No PRs currently matching filter '{filter_label}'.*"]
    else:
        pr_lines = []
        for s in filtered_statuses:
            health_emoji = _HEALTH_EMOJI.get(s.health_indicator, "❓")
            detail_parts = []

            ci_emoji = _CI_EMOJI.get(s.ci_status, "❓")
            detail_parts.append(f"CI {ci_emoji}")

            if s.data_unavailable and s.review_state == "unknown":
                detail_parts.append("Reviews: unavailable")
            elif s.review_state == "approved":
                detail_parts.append("Reviews ✅")
            elif s.review_state == "changes_requested":
                detail_parts.append("Reviews: changes requested")
            elif s.review_state == "awaiting_review":
                detail_parts.append("Reviews: awaiting")
            else:
                detail_parts.append("Reviews: comment")

            if s.mergeable is False:
                detail_parts.append("Conflicts ⚠️")
            elif s.mergeable is True:
                detail_parts.append("Mergeable ✅")

            if s.data_unavailable:
                detail_parts.append("CodeRabbit: unavailable")
            elif s.has_coderabbit_comments:
                detail_parts.append(f"CodeRabbit: {s.coderabbit_comment_count} pending")

            if s.is_draft:
                detail_parts.append("Draft")

            detail = " · ".join(detail_parts)
            title = _truncate(_sanitize_discord_title(s.title), 70)
            url_part = f"<{s.html_url}>" if s.html_url else ""
            repo_pr = f"{s.repo}#{s.number}"
            link_md = f"[{repo_pr}]({url_part})" if url_part else repo_pr
            pr_lines.append(
                f"{health_emoji} **{link_md}** — {title}\n"
                f"> {detail}"
            )

    # Pagination footer
    footer_lines: list[str] = []
    shown_end = skip + len(statuses)
    if omitted_on_page > 0:
        footer_lines.append("")
        footer_lines.append(
            f"*…{omitted_on_page} more PR(s) on this page not shown. "
            "Use **More ▶** below to view them.*"
        )
    elif shown_end < total:
        footer_lines.append("")
        footer_lines.append(
            f"*…and {total - shown_end} more. "
            f"Use **Next page** in this menu to continue.*"
        )

    # Split into ≤2000 char messages
    return _split_messages(header, pr_lines, footer_lines, max_length=2000)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _compute_ci_status(check_runs: list[dict]) -> str:
    """Determine CI status from GitHub check runs (same logic as pr_context.py)."""
    if not check_runs:
        return "unknown"

    conclusions = [(cr.get("conclusion") or "").lower() for cr in check_runs]
    statuses = [(cr.get("status") or "").lower() for cr in check_runs]

    if any(c == "failure" for c in conclusions):
        return "failing"
    if any(s in ("in_progress", "queued", "waiting", "requested", "pending") for s in statuses):
        return "pending"
    if any(c == "success" for c in conclusions):
        return "passing"
    return "unknown"


def _is_coderabbit_bot(comment: dict, bot_logins_lower: list[str]) -> bool:
    """True if comment is from a configured CodeRabbit bot login."""
    user = comment.get("user") or {}
    login = (user.get("login") or "").strip().lower()
    return bool(login and login in bot_logins_lower)


def _is_active_coderabbit_comment(
    comment: dict,
    bot_logins_lower: list[str],
    head_sha: str | None = None,
) -> bool:
    """True if comment is from CodeRabbit and is still active/unresolved on the current PR HEAD.

    A CodeRabbit comment is considered resolved/inactive if:
    - It is not from CodeRabbit
    - It is marked outdated by GitHub (position is None while original_position was set)
    - It was on an older commit that has been superseded by a new HEAD commit
    - Its content indicates it was resolved (checked checkbox [x] or struck-through suggestion ~~)
    """
    if not _is_coderabbit_bot(comment, bot_logins_lower):
        return False

    # Outdated diff check: GitHub sets position to null when code changes supersede it
    if comment.get("position") is None and comment.get("original_position") is not None:
        return False

    # Superseded commit check: if head_sha is known and comment was made on an earlier commit
    comment_commit = comment.get("commit_id")
    if head_sha and comment_commit and comment_commit != head_sha:
        return False

    # Check if comment has explicit resolved flag or status
    if comment.get("resolved") is True or comment.get("is_resolved") is True:
        return False

    # Body check: if CodeRabbit marked all checklist items resolved without active text
    if is_completed_checklist_only(comment.get("body") or ""):
        return False

    return True


def truncate_text(text: str, max_len: int) -> str:
    """Truncate text with ellipsis if too long."""
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 3]}..."


_truncate = truncate_text


def _split_messages(
    header: str,
    lines: list[str],
    footer_lines: list[str],
    max_length: int = 2000,
) -> list[str]:
    """Split content into messages each ≤max_length chars."""
    messages: list[str] = []
    current = header

    for line in lines:
        sep = "\n\n" if current else ""
        candidate = current + sep + line if current else line
        if len(candidate) > max_length and current:
            messages.append(current)
            current = line
        else:
            current = candidate

    # Append footer to last chunk
    footer = "\n".join(footer_lines) if footer_lines else ""
    if footer:
        candidate = current + "\n" + footer if current else footer
        if len(candidate) > max_length and current:
            messages.append(current)
            current = footer
        else:
            current = candidate

    if current:
        messages.append(current)

    return messages if messages else [header]
