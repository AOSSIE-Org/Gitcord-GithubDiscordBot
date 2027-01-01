"""Repository health, review-latency, and contributor retention analytics (read-only)."""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Sequence

from ghdcbot.core.models import ContributionEvent
from ghdcbot.engine.digest import is_bot_login
from ghdcbot.engine.metrics import same_github_user
from ghdcbot.engine.pr_status import is_repo_allowed

if TYPE_CHECKING:
    from ghdcbot.core.interfaces import Storage

_MAX_PAIRING_LOOKBACK_DAYS = 90
_MAX_TOTAL_LOOKBACK_DAYS = 365
_RECIPIENT_ONLY_EVENT_TYPES = frozenset(
    {"issue_assigned", "issue_unassigned", "pr_review_requested"}
)
_SYNTHETIC_AUTHOR_LOGINS = frozenset({"<deleted>", "unknown"})
_MIN_LATENCY_SAMPLES_FOR_CONFIDENCE = 3


def _resolve_contributing_actor(event: ContributionEvent) -> str | None:
    """Return the actor login for contributor retention, or None when unknown/recipient-only."""
    if event.event_type in _RECIPIENT_ONLY_EVENT_TYPES:
        return None
    payload = event.payload or {}
    if event.event_type in {"pr_closed", "issue_closed"}:
        actor = payload.get("closed_by")
        return actor.strip() if isinstance(actor, str) and actor.strip() else None
    if event.event_type == "pr_reopened":
        actor = payload.get("reopened_by")
        return actor.strip() if isinstance(actor, str) and actor.strip() else None
    if event.event_type == "issue_reopened":
        actor = payload.get("reopened_by")
        if isinstance(actor, str) and actor.strip():
            return actor.strip()
        if "assignee" in payload:
            return None
    user = (event.github_user or "").strip()
    return user or None
_DEFAULT_DAYS = 30
_MIN_DAYS = 7
_MAX_DAYS = 180
_BUS_FACTOR_MIN_MERGES = 4
_BUS_FACTOR_SHARE_THRESHOLD = 0.50


@dataclass(frozen=True)
class RepoHealthReport:
    org: str
    repo: str | None
    period_start: datetime
    period_end: datetime
    days: int
    prs_opened: int
    prs_merged: int
    issues_opened: int
    issues_closed: int
    reviews_submitted: int
    active_repos: int
    new_contributors: int
    returning_contributors: int
    retention_rate: float | None
    median_time_to_first_review_hours: float | None
    p90_time_to_first_review_hours: float | None
    review_latency_samples: int
    median_time_to_merge_hours: float | None
    p90_time_to_merge_hours: float | None
    merge_latency_samples: int
    top_contributor: str | None
    top_contributor_merge_share: float | None
    bus_factor_warning: bool


def clamp_health_days(days: int | None) -> int:
    """Normalize analytics window in days (default 30, clamped to 7..180)."""
    if days is None or isinstance(days, bool):
        return _DEFAULT_DAYS
    return max(_MIN_DAYS, min(int(days), _MAX_DAYS))


def _percentile(sorted_values: Sequence[float], q: float) -> float | None:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _positive_int_from_payload(event: ContributionEvent, key: str) -> int | None:
    raw = (event.payload or {}).get(key)
    if raw is None:
        return None
    try:
        num = int(raw)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def _pr_number_from_event(event: ContributionEvent) -> int | None:
    return _positive_int_from_payload(event, "pr_number")


def _issue_number_from_event(event: ContributionEvent) -> int | None:
    return _positive_int_from_payload(event, "issue_number")


def _review_id_from_event(event: ContributionEvent) -> int | None:
    return _positive_int_from_payload(event, "review_id")


def compute_repo_health(
    storage: Storage,
    *,
    org: str,
    repo: str | None = None,
    days: int | None = None,
    now: datetime | None = None,
    repo_filter: Any = None,
) -> RepoHealthReport:
    """Compute read-only repository health, latency, and retention metrics from stored events."""
    window_days = clamp_health_days(days)
    period_end = _ensure_utc(now or datetime.now(timezone.utc))
    period_start = period_end - timedelta(days=window_days)
    lookback_days = min(
        window_days + max(window_days, _MAX_PAIRING_LOOKBACK_DAYS),
        _MAX_TOTAL_LOOKBACK_DAYS,
    )
    history_since = period_end - timedelta(days=lookback_days)

    clean_repo = repo.strip() if isinstance(repo, str) and repo.strip() else None
    repo_lower = clean_repo.lower() if clean_repo else None

    all_events = [
        e
        for e in storage.list_contributions(history_since)
        if e.created_at <= period_end
        and (repo_lower is None or (e.repo or "").strip().lower() == repo_lower)
        and (
            repo_filter is None
            or (bool(e.repo and e.repo.strip()) and is_repo_allowed(repo_filter, e.repo.strip()))
        )
    ]

    prior_human_users: set[str] = set()
    window_human_users: set[str] = set()
    pr_opened_at: dict[tuple[str, int], datetime] = {}
    pr_opened_author: dict[tuple[str, int], str] = {}
    first_review_at: dict[tuple[str, int], datetime] = {}
    merged_at: dict[tuple[str, int], datetime] = {}

    prs_opened = 0
    prs_merged = 0
    issues_opened = 0
    issues_closed = 0
    reviews_submitted = 0
    opened_prs_seen: set[tuple[str, int]] = set()
    merged_prs_seen: set[tuple[str, int]] = set()
    issue_events_seen: set[tuple[str, int, str, datetime]] = set()
    reviews_seen: set[tuple[str, int]] = set()
    repos_seen: set[str] = set()
    merges_by_user: dict[str, int] = {}
    display_login: dict[str, str] = {}

    for event in all_events:
        user = (event.github_user or "").strip()
        user_lower = user.lower()
        human = (
            bool(user_lower)
            and user_lower not in _SYNTHETIC_AUTHOR_LOGINS
            and not is_bot_login(user_lower)
        )
        actor = _resolve_contributing_actor(event)
        actor_lower = actor.lower() if actor else ""
        is_contributing_human = (
            bool(actor_lower)
            and actor_lower not in _SYNTHETIC_AUTHOR_LOGINS
            and not is_bot_login(actor_lower)
        )
        if is_contributing_human and actor is not None:
            display_login.setdefault(actor_lower, actor)

        # Track PR lifecycle across full history so PRs opened before window_start still pair cleanly
        pr_num = _pr_number_from_event(event)
        if pr_num is not None:
            pr_key = ((event.repo or "").strip().lower(), pr_num)
            if event.event_type == "pr_opened":
                existing = pr_opened_at.get(pr_key)
                if existing is None or event.created_at < existing:
                    pr_opened_at[pr_key] = event.created_at
                    if user_lower:
                        pr_opened_author[pr_key] = user_lower
            elif event.event_type == "pr_reviewed":
                # Exclude bot reviews and unattributed PRs so first-review latency reflects real human review.
                if is_bot_login(user_lower) or user_lower in _SYNTHETIC_AUTHOR_LOGINS:
                    pass
                else:
                    payload_author = (event.payload or {}).get("pr_author")
                    if isinstance(payload_author, str) and payload_author.strip():
                        author_lower = payload_author.strip().lower()
                    else:
                        author_lower = pr_opened_author.get(pr_key, "")
                    if (
                        author_lower
                        and author_lower not in _SYNTHETIC_AUTHOR_LOGINS
                        and not same_github_user(user_lower, author_lower)
                    ):
                        existing_rev = first_review_at.get(pr_key)
                        if existing_rev is None or event.created_at < existing_rev:
                            first_review_at[pr_key] = event.created_at
            elif event.event_type == "pr_merged":
                existing_merge = merged_at.get(pr_key)
                if existing_merge is None or event.created_at < existing_merge:
                    merged_at[pr_key] = event.created_at

        if event.created_at < period_start:
            if is_contributing_human:
                prior_human_users.add(actor_lower)
            continue

        # In-window counters
        repo_norm = (event.repo or "").strip().lower()
        if repo_norm and event.event_type not in _RECIPIENT_ONLY_EVENT_TYPES:
            repos_seen.add(repo_norm)
        if is_contributing_human:
            window_human_users.add(actor_lower)

        if event.event_type == "pr_opened":
            if pr_num is None:
                prs_opened += 1
            else:
                open_key = (repo_norm, pr_num)
                if open_key not in opened_prs_seen:
                    opened_prs_seen.add(open_key)
                    prs_opened += 1
        elif event.event_type == "pr_merged":
            if pr_num is None:
                prs_merged += 1
                if human:
                    merges_by_user[user_lower] = merges_by_user.get(user_lower, 0) + 1
            else:
                merge_key = (repo_norm, pr_num)
                if merge_key not in merged_prs_seen:
                    merged_prs_seen.add(merge_key)
                    prs_merged += 1
                    if human:
                        merges_by_user[user_lower] = merges_by_user.get(user_lower, 0) + 1
        elif event.event_type in {"issue_opened", "issue_closed"}:
            issue_num = _issue_number_from_event(event)
            if issue_num is None:
                if event.event_type == "issue_opened":
                    issues_opened += 1
                else:
                    issues_closed += 1
            else:
                issue_key = (
                    repo_norm,
                    issue_num,
                    event.event_type,
                    _ensure_utc(event.created_at),
                )
                if issue_key not in issue_events_seen:
                    issue_events_seen.add(issue_key)
                    if event.event_type == "issue_opened":
                        issues_opened += 1
                    else:
                        issues_closed += 1
        elif event.event_type == "pr_reviewed":
            review_id = _review_id_from_event(event)
            if review_id is None:
                reviews_submitted += 1
            else:
                review_key = (repo_norm, review_id)
                if review_key not in reviews_seen:
                    reviews_seen.add(review_key)
                    reviews_submitted += 1

    # Compute latency samples for PRs reviewed / merged inside the window
    review_hours: list[float] = []
    for pr_key, rev_time in first_review_at.items():
        if period_start <= rev_time <= period_end and pr_key in pr_opened_at:
            delta_h = (rev_time - pr_opened_at[pr_key]).total_seconds() / 3600.0
            if delta_h >= 0:
                review_hours.append(delta_h)

    merge_hours: list[float] = []
    for pr_key, merge_time in merged_at.items():
        if period_start <= merge_time <= period_end and pr_key in pr_opened_at:
            delta_h = (merge_time - pr_opened_at[pr_key]).total_seconds() / 3600.0
            if delta_h >= 0:
                merge_hours.append(delta_h)

    review_hours.sort()
    merge_hours.sort()

    returning = len(window_human_users & prior_human_users)
    new_contrib = len(window_human_users - prior_human_users)
    total_active = returning + new_contrib
    retention_rate = (returning / total_active) if total_active > 0 else None

    human_merges_total = sum(merges_by_user.values())
    top_user = None
    top_share = None
    bus_warning = False
    if merges_by_user and human_merges_total > 0:
        top_key, top_count = max(
            merges_by_user.items(), key=lambda item: (item[1], item[0])
        )
        top_user = display_login.get(top_key, top_key)
        top_share = top_count / human_merges_total
        bus_warning = (
            human_merges_total >= _BUS_FACTOR_MIN_MERGES
            and top_share > _BUS_FACTOR_SHARE_THRESHOLD
        )

    return RepoHealthReport(
        org=org,
        repo=clean_repo,
        period_start=period_start,
        period_end=period_end,
        days=window_days,
        prs_opened=prs_opened,
        prs_merged=prs_merged,
        issues_opened=issues_opened,
        issues_closed=issues_closed,
        reviews_submitted=reviews_submitted,
        active_repos=len(repos_seen),
        new_contributors=new_contrib,
        returning_contributors=returning,
        retention_rate=retention_rate,
        median_time_to_first_review_hours=(
            statistics.median(review_hours) if review_hours else None
        ),
        p90_time_to_first_review_hours=_percentile(review_hours, 0.90),
        review_latency_samples=len(review_hours),
        median_time_to_merge_hours=(
            statistics.median(merge_hours) if merge_hours else None
        ),
        p90_time_to_merge_hours=_percentile(merge_hours, 0.90),
        merge_latency_samples=len(merge_hours),
        top_contributor=top_user,
        top_contributor_merge_share=top_share,
        bus_factor_warning=bus_warning,
    )


def _fmt_hours(hours: float | None) -> str:
    if hours is None:
        return "N/A"
    if hours < 1.0:
        return f"{round(hours * 60)}m"
    if hours < 48.0:
        return f"{hours:.1f}h"
    return f"{hours / 24.0:.1f}d"


def format_repo_health_embed(report: RepoHealthReport) -> dict[str, Any]:
    """Build a Discord embed dict for /repo-health."""
    scope = f"`{report.repo}`" if report.repo else f"`{report.org}` (all repos)"
    retention_str = (
        f"{report.retention_rate * 100:.0f}% returning"
        if report.retention_rate is not None
        else "N/A"
    )
    bus_str = (
        f"⚠️ `{report.top_contributor}` authored {report.top_contributor_merge_share * 100:.0f}% of merges"
        if report.bus_factor_warning and report.top_contributor and report.top_contributor_merge_share
        else (
            f"`{report.top_contributor}` ({report.top_contributor_merge_share * 100:.0f}% of merges)"
            if report.top_contributor and report.top_contributor_merge_share is not None
            else "N/A"
        )
    )

    lines = [
        f"**Scope:** {scope} · **Window:** Last {report.days} days",
        "",
        "**Throughput**",
        f"• PRs: **{report.prs_opened}** opened · **{report.prs_merged}** merged",
        f"• Issues: **{report.issues_opened}** opened · **{report.issues_closed}** closed",
        f"• Reviews submitted: **{report.reviews_submitted}** · Active repos: **{report.active_repos}**",
        "",
        "**Latency**",
        (
            f"• Time to first review: median **{_fmt_hours(report.median_time_to_first_review_hours)}** "
            f"| p90 **{_fmt_hours(report.p90_time_to_first_review_hours)}** ({report.review_latency_samples} PRs"
            f"{' · low sample' if 0 < report.review_latency_samples < _MIN_LATENCY_SAMPLES_FOR_CONFIDENCE else ''})"
        ),
        (
            f"• Time to merge: median **{_fmt_hours(report.median_time_to_merge_hours)}** "
            f"| p90 **{_fmt_hours(report.p90_time_to_merge_hours)}** ({report.merge_latency_samples} PRs"
            f"{' · low sample' if 0 < report.merge_latency_samples < _MIN_LATENCY_SAMPLES_FOR_CONFIDENCE else ''})"
        ),
        "",
        "**Community & Bus Factor**",
        (
            f"• Contributors: **{report.returning_contributors}** returning · "
            f"**{report.new_contributors}** new ({retention_str})"
        ),
        f"• Merge concentration: {bus_str}",
    ]
    return {
        "title": f"Repository Health — {report.repo or report.org}",
        "description": "\n".join(lines),
        "color": 0xF59E0B if report.bus_factor_warning else 0x2F81F7,
        "footer": {
            "text": "Offline-first metrics from stored GitHub sync events (bounded lookback ≤365d).",
        },
    }


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
