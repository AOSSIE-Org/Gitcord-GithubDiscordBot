"""PR context preview: fetch and format PR metadata for Discord embeds."""

from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

MAX_PR_PREVIEW_URLS = 3
PR_PREVIEW_COOLDOWN_SECONDS = 30.0
PR_PREVIEW_COOLDOWN_MAX_ENTRIES = 1024


class PRPreviewRateLimiter:
    """Bounded per-(channel_id, user_id) cooldown tracker for passive PR previews."""

    def __init__(
        self,
        cooldown_seconds: float = PR_PREVIEW_COOLDOWN_SECONDS,
        max_entries: int = PR_PREVIEW_COOLDOWN_MAX_ENTRIES,
    ) -> None:
        self._cooldown_seconds = cooldown_seconds
        self._max_entries = max_entries
        self._last_seen: OrderedDict[tuple[str, str], float] = OrderedDict()

    def allow(self, channel_id: str, user_id: str, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        key = (channel_id, user_id)
        prev = self._last_seen.get(key)
        if prev is not None and (ts - prev) < self._cooldown_seconds:
            return False
        self._last_seen[key] = ts
        self._last_seen.move_to_end(key)
        while len(self._last_seen) > self._max_entries:
            self._last_seen.popitem(last=False)
        return True


# A GitHub PR link inside free text. The match is only accepted when "github.com" (or
# its scheme) starts a new token and the PR number ends cleanly; see
# _starts_at_token_boundary() and the trailing lookahead.
_PR_URL_PATTERN = re.compile(
    r"(?i:https?://)?(?i:www\.)?(?i:github\.com)"
    r"/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/([0-9]+)"
    # Not followed by more of an identifier: "12abc", "12-abc", "12.5", "12_abc".
    # A closing markdown wrapper ("42__") or sentence punctuation ("42.") is fine.
    r"(?!-|\.\w|_*[^\W_])"
)

# Characters allowed immediately before a URL: whitespace and the punctuation or
# markdown wrappers people put around links in chat (<url>, (url), [x](url), **url**,
# ||url||, `url`, "PR:url"). Anything else (letters, digits, ".", "@", "/", "-",
# symbols) means the match starts inside some other hostname or URL.
_URL_PREFIX_CHARS = frozenset("<>()[]{}\"'*~|:,;!?`")


def _starts_at_token_boundary(text: str, start: int) -> bool:
    """True if a URL match at ``start`` begins a new token rather than a hostname suffix."""
    # Skip Markdown italic/underline underscores wrapping the link (_url_, __url__).
    while start > 0 and text[start - 1] == "_":
        start -= 1
    if start == 0:
        return True
    prev = text[start - 1]
    return prev.isspace() or prev in _URL_PREFIX_CHARS


def parse_pr_urls(url: str, *, limit: int = MAX_PR_PREVIEW_URLS) -> list[tuple[str, str, int]]:
    """Extract up to ``limit`` unique GitHub PR URLs from free text."""
    if not isinstance(url, str) or limit <= 0:
        return []
    results: list[tuple[str, str, int]] = []
    seen: set[tuple[str, str, int]] = set()
    for match in _PR_URL_PATTERN.finditer(url):
        if not _starts_at_token_boundary(url, match.start()):
            continue
        owner, repo, pr_num_str = match.groups()
        if owner in {".", ".."} or repo in {".", ".."}:
            continue
        pr_number = int(pr_num_str)
        if pr_number <= 0:
            continue
        item = (owner, repo, pr_number)
        dedupe_key = (owner.lower(), repo.lower(), pr_number)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        results.append(item)
        if len(results) >= limit:
            break
    return results


def parse_pr_url(url: str) -> tuple[str, str, int] | None:
    """Parse a GitHub PR URL into (owner, repo, pr_number).

    ``url`` may be a bare URL or free text (e.g. a Discord message) containing one;
    the first valid match wins.

    Supports formats:
    - https://github.com/owner/repo/pull/123
    - https://github.com/owner/repo/pull/123/ (and /files, #fragment, ?query)
    - github.com/owner/repo/pull/123

    Returns None if there is no PR URL on github.com / www.github.com. Look-alike
    hosts, URLs with a port or embedded credentials, and non-numeric PR ids are not
    matched.
    """
    matches = parse_pr_urls(url, limit=1)
    return matches[0] if matches else None


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize a naive datetime to UTC and convert aware datetimes to UTC."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_relative_time(timestamp: datetime | None, now: datetime) -> str:
    """Format timestamp as relative time (e.g., "2 hours ago", "3 days ago").
    
    Returns human-readable relative time string.
    """
    if not timestamp:
        return "Unknown"
    
    delta = _ensure_utc(now) - _ensure_utc(timestamp)
    total_seconds = int(delta.total_seconds())
    
    # Future timestamps (shouldn't happen, but handle gracefully)
    if total_seconds < 0:
        return "Just now"
    
    # Seconds
    if total_seconds < 60:
        return "Just now"
    
    # Minutes
    minutes = total_seconds // 60
    if minutes < 60:
        return f"{minutes} min{'s' if minutes != 1 else ''} ago"
    
    # Hours
    hours = total_seconds // 3600
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    
    # Days
    days = total_seconds // 86400
    if days < 7:
        return f"{days} day{'s' if days != 1 else ''} ago"
    
    # Weeks
    weeks = days // 7
    if weeks < 5:
        return f"{weeks} week{'s' if weeks != 1 else ''} ago"
    
    # Months (approximate, using 30 days)
    months = days // 30
    if months < 12 and months > 0:
        return f"{months} month{'s' if months != 1 else ''} ago"
    
    # Years
    years = days // 365
    if years < 1:
        # Edge case: 28-30 days or 360-364 days
        return f"{days} day{'s' if days != 1 else ''} ago"
    return f"{years} year{'s' if years != 1 else ''} ago"


def format_idle_duration(last_commit_time: datetime | None, now: datetime) -> str:
    """Format idle duration since last commit.
    
    Returns human-readable string like "Idle for 3 days" or "Active" if < 1 hour.
    """
    if not last_commit_time:
        return "Unknown"
    
    delta = _ensure_utc(now) - _ensure_utc(last_commit_time)
    total_seconds = int(delta.total_seconds())
    
    if total_seconds < 3600:  # < 1 hour
        return "Active"
    
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    
    if days > 0:
        return f"Idle for {days} day{'s' if days != 1 else ''}"
    else:
        return f"Idle for {hours} hour{'s' if hours != 1 else ''}"


_VERDICT_STATES = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}


def current_review_states(reviews: list[dict]) -> list[str]:
    """Return each reviewer's current verdict, as GitHub counts it.

    Only a reviewer's latest APPROVED, CHANGES_REQUESTED or DISMISSED review
    counts; COMMENTED reviews leave it unchanged. ``reviews`` must be in the
    order the GitHub API returns them (oldest first). Reviews without a user
    login are counted individually.
    """
    latest: dict[str, str] = {}
    for index, review in enumerate(reviews):
        state = (review.get("state") or "").upper()
        if state not in _VERDICT_STATES:
            continue
        login = ((review.get("user") or {}).get("login") or "").strip().lower()
        latest[login or f"#{index}"] = state
    return list(latest.values())


def determine_mentor_signal(
    pr: dict,
    reviews: list[dict],
    ci_status: str,
    mergeable: bool | None,
) -> str:
    """Determine who needs to act next based on PR state.
    
    Returns one of:
    - "Waiting on contributor"
    - "Waiting on reviewer"
    - "Ready to merge"
    - "Blocked by CI"
    """
    state = pr.get("state", "").lower()
    draft = pr.get("draft", False)
    merged = pr.get("merged", False)
    
    if state != "open" or draft or merged:
        if merged or state == "merged":
            return "Merged"
        elif state == "closed":
            return "Closed"
        elif draft:
            return "Draft"
    
    # Check CI status
    if ci_status == "failing":
        return "Blocked by CI"

    if reviews is None:
        return "Reviews unavailable"
    
    # Check review state
    states = current_review_states(reviews)
    approved_count = states.count("APPROVED")
    changes_requested_count = states.count("CHANGES_REQUESTED")
    
    if changes_requested_count > 0:
        return "Waiting on contributor"
    
    if approved_count > 0 and mergeable is True:
        if ci_status in ("incomplete", "pending"):
            return "Waiting on reviewer"
        return "Ready to merge"
    
    if approved_count > 0 and mergeable is not True:
        return "Waiting on contributor"
    
    if approved_count == 0:
        return "Waiting on reviewer"
    
    # Approved but not mergeable (e.g., merge conflicts)
    if mergeable is False:
        return "Waiting on contributor"
    
    return "Waiting on reviewer"


def build_pr_embed(
    pr: dict,
    owner: str,
    repo: str,
    reviews: list[dict] | None,
    ci_status: str,
    last_commit_time: datetime | None,
    discord_mention: str | None = None,
) -> dict[str, Any]:
    """Build Discord embed from PR data.
    
    Args:
        pr: PR data from GitHub API
        owner: Repository owner
        repo: Repository name
        reviews: List of review dicts from GitHub API
        ci_status: CI status string ("success", "failing", "pending", "unknown")
        last_commit_time: Timestamp of last commit (for idle calculation)
        discord_mention: Discord mention string if author is linked (e.g., "<@123456789>")
    
    Returns:
        Discord embed dict ready for discord.Embed.from_dict()
    """
    now = datetime.now(timezone.utc)
    
    # Parse timestamps
    created_at_str = pr.get("created_at", "")
    created_at = None
    if created_at_str:
        try:
            created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            pass
    
    # Author info
    author = pr.get("user", {}).get("login", "Unknown")
    author_display = f"{discord_mention} ({author})" if discord_mention else author
    
    # Status
    state = pr.get("state", "unknown").title()
    draft = pr.get("draft", False)
    if draft:
        state = "Draft"
    mergeable = pr.get("mergeable")
    mergeable_str = "Yes" if mergeable is True else ("No" if mergeable is False else "Unknown")
    
    # Activity (use relative time)
    created_str = format_relative_time(created_at, now) if created_at else "Unknown"
    last_commit_str = format_relative_time(last_commit_time, now) if last_commit_time else "Unknown"
    idle_str = format_idle_duration(last_commit_time, now)
    
    # Checks
    ci_display = ci_status.title() if ci_status != "unknown" else "Unknown"
    
    # Review state
    if reviews is None:
        review_state = "Unavailable"
    else:
        states = current_review_states(reviews)
        approved_count = states.count("APPROVED")
        changes_requested_count = states.count("CHANGES_REQUESTED")
        review_state = f"{approved_count} approval{'s' if approved_count != 1 else ''}"
        if changes_requested_count > 0:
            review_state += f", {changes_requested_count} change{'s' if changes_requested_count != 1 else ''} requested"
    
    # Assignment
    assignees = pr.get("assignees", [])
    assignee_names = [a.get("login", "?") for a in assignees]
    requested_reviewers = pr.get("requested_reviewers", [])
    reviewer_names = [r.get("login", "?") for r in requested_reviewers]
    
    assignment_parts = []
    if assignee_names:
        assignment_parts.append(f"Assignees: {', '.join(assignee_names)}")
    if reviewer_names:
        assignment_parts.append(f"Reviewers: {', '.join(reviewer_names)}")
    assignment_str = "\n".join(assignment_parts) if assignment_parts else "None"
    
    # Mentor signal
    mentor_signal = determine_mentor_signal(pr, reviews, ci_status, mergeable)
    
    # Build embed
    embed_dict = {
        "title": "🧠 Pull Request Overview",
        "url": pr.get("html_url", ""),
        "color": 0x5865F2,  # Discord blurple
        "fields": [
            {
                "name": "Repository",
                "value": f"{owner}/{repo}",
                "inline": True,
            },
            {
                "name": "Title",
                "value": pr.get("title", "Untitled")[:256],  # Discord limit
                "inline": False,
            },
            {
                "name": "Author",
                "value": author_display,
                "inline": True,
            },
            {
                "name": "Assignment",
                "value": assignment_str[:1024],  # Discord limit
                "inline": False,
            },
            {
                "name": "Status",
                "value": f"{state}\nMergeable: {mergeable_str}",
                "inline": True,
            },
            {
                "name": "Activity",
                "value": f"Created: {created_str}\nLast commit: {last_commit_str}\n⏱ {idle_str}",
                "inline": False,
            },
            {
                "name": "Checks",
                "value": f"CI: {ci_display}\nReviews: {review_state}",
                "inline": True,
            },
            {
                "name": "Mentor Signal",
                "value": mentor_signal,
                "inline": True,
            },
        ],
        "timestamp": created_at.isoformat() if created_at else None,
    }
    
    return embed_dict


def has_failed_check(check_runs: list[dict]) -> bool:
    """Return True if any check run failed, needs action, or was cancelled for good.

    GitHub lists a cancelled run next to the newer run that replaced it (for example
    with ``cancel-in-progress``), so a cancelled run only counts when it is the latest
    run of that check.
    """
    latest: dict[tuple, tuple] = {}
    for run in check_runs:
        conclusion = (run.get("conclusion") or "").lower()
        if conclusion in ("failure", "timed_out", "action_required"):
            return True
        check = ((run.get("app") or {}).get("id"), run.get("name"))
        order = (run.get("started_at") or "", run.get("id") or 0)
        if check not in latest or order >= latest[check][0]:
            latest[check] = (order, conclusion)
    return any(conclusion == "cancelled" for _, conclusion in latest.values())


def fetch_pr_context(
    github_adapter: Any,
    owner: str,
    repo: str,
    pr_number: int,
) -> tuple[dict | None, list[dict], str, datetime | None]:
    """Fetch PR context data from GitHub API.
    
    Args:
        github_adapter: GitHubRestAdapter instance
        owner: Repository owner
        repo: Repository name
        pr_number: PR number
    
    Returns:
        Tuple of (pr_dict, reviews_list, ci_status, last_commit_time)
        Returns (None, [], "unknown", None) on error.
    """
    # Fetch PR
    pr = github_adapter.get_pull_request(owner, repo, pr_number)
    if not pr:
        return (None, [], "unknown", None)
    
    # Fetch reviews (preserve None / incomplete as unavailable rather than empty list)
    reviews = github_adapter.get_pull_request_reviews(owner, repo, pr_number)
    if reviews is not None and getattr(reviews, "incomplete", False):
        reviews = None
    
    # Fetch CI status from check runs
    head_sha = pr.get("head", {}).get("sha")
    ci_status = "unknown"
    last_commit_time = None
    
    if head_sha:
        check_runs = github_adapter.get_pull_request_check_runs(owner, repo, head_sha)
        if check_runs is None:
            ci_status = "incomplete"
        elif check_runs:
            is_incomplete = bool(getattr(check_runs, "is_incomplete", False))
            # Determine CI status from check runs
            statuses = [cr.get("status", "").lower() for cr in check_runs]
            conclusions = [
                (cr.get("conclusion") or "").lower() for cr in check_runs
            ]
            
            if has_failed_check(check_runs):
                ci_status = "failing"
            elif is_incomplete:
                ci_status = "incomplete"
            elif any(s in ("in_progress", "queued", "waiting", "requested", "pending") for s in statuses):
                ci_status = "pending"
            elif any(c == "success" for c in conclusions):
                ci_status = "success"
            else:
                ci_status = "unknown"
    
    # GitHub Pulls API "head" has sha/label/ref/repo/user but no nested "commit" object.
    # Use updated_at as proxy for last activity / last commit time (no extra API call).
    updated_at_str = pr.get("updated_at", "")
    if updated_at_str:
        try:
            last_commit_time = datetime.fromisoformat(updated_at_str.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            pass
    
    return (pr, reviews, ci_status, last_commit_time)
