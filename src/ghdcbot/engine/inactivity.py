"""Inactive issue check-in, reminder, and escalation workflow."""

from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

from ghdcbot.config.models import NotificationConfig
from ghdcbot.core.interfaces import DiscordWriter
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import MutationPolicy
from ghdcbot.engine.notifications import _send_discord_notification

logger = logging.getLogger(__name__)

_lifecycle_lock = threading.Lock()


def _inactivity_audit_event(
    event_type: str,
    *,
    repo: str,
    issue_number: int,
    assignee: str,
    discord_user_id: str | None,
    when: datetime,
    **details: object,
) -> dict:
    """Build an inactivity audit event in the standard envelope.

    ``export-audit`` reads ``event_type``, ``actor_type``, ``actor_id`` and the
    ``context`` fields, so the event details go under ``context`` like every
    other audit event. The bot itself takes these actions, so the actor is the
    system.
    """
    return {
        "actor_type": "system",
        "actor_id": "",
        "event_type": event_type,
        "context": {
            "repo": repo,
            "issue_number": issue_number,
            "github_user": assignee,
            "discord_user_id": discord_user_id,
            **details,
        },
        "timestamp": when.isoformat(),
    }


def _audit_logged(
    audit_events: list, event_type: str, repo: str, issue_number: int, assignee: str
) -> bool:
    """Whether an inactivity audit event for this issue and assignee was already logged."""
    for event in audit_events:
        if not isinstance(event, dict) or event.get("event_type") != event_type:
            continue
        context = event.get("context") or {}
        if (
            context.get("repo") == repo
            and context.get("issue_number") == issue_number
            and context.get("github_user") == assignee
        ):
            return True
    return False


def _parse_utc_datetime(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    text = str(value).strip()
    if not text:
        return None
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def resolve_github_to_discord(storage: Any, github_user: str) -> str | None:
    """Resolve GitHub username to verified Discord user ID."""
    verified = getattr(storage, "list_verified_identity_mappings", None)
    if not callable(verified):
        return None

    target = (github_user or "").strip().lower()
    for mapping in verified():
        gh = (
            getattr(mapping, "github_user", None)
            or (mapping.get("github_user") if isinstance(mapping, dict) else None)
        )
        if gh and gh.strip().lower() == target:
            return (
                getattr(mapping, "discord_user_id", None)
                or (mapping.get("discord_user_id") if isinstance(mapping, dict) else None)
            )

    return None


def build_checkin_message(
    github_org: str,
    repo: str,
    issue_number: int,
    issue_title: str,
    github_user: str,
    discord_user_id: str | None,
    time_label: str | int = "7 days",
    days: str | int | None = None,
) -> str:
    """Build the polite check-in reminder DM message."""
    display_name = f"<@{discord_user_id}>" if discord_user_id else github_user
    title_str = issue_title.strip() if issue_title else f"Issue #{issue_number}"
    repo_full = f"{github_org}/{repo}" if github_org else repo
    raw_time = days if days is not None else time_label
    time_str = f"{raw_time} days" if isinstance(raw_time, int) else str(raw_time)
    return (
        f"**Gitcord Check-in: Issue #{issue_number}**\n"
        f"**Repository:** {repo_full}\n"
        f"**Issue:** {title_str}\n"
        f"> Hey {display_name}, you were assigned to this issue {time_str} ago with no detected activity. Are you still working on it?\n\n"
        f"**What counts as activity:**\n"
        f"• Commenting on the issue with a progress update\n"
        f"• Opening or linking a pull request referencing this issue\n\n"
        f"*If you need help or more time, let the mentors know on Discord! If you are no longer able to work on this, please let us know so someone else can take it.*"
    )


def build_checkin_comment(
    github_user: str,
    time_label: str | int = "7 days",
    days: str | int | None = None,
) -> str:
    """Build check-in reminder comment posted on GitHub issue for unverified contributor."""
    raw_time = days if days is not None else time_label
    time_str = f"{raw_time} days" if isinstance(raw_time, int) else str(raw_time)
    return (
        f"@{github_user} you were assigned to this issue {time_str} ago with no detected activity. "
        f"Are you still working on this issue? Please comment with an update if you need more time, "
        f"otherwise this issue may be reopened for other contributors."
    )


def build_unassign_comment(
    github_user: str,
    time_label: str | int = "14 days",
    total_days: str | int | None = None,
) -> str:
    """Build courtesy comment posted on GitHub issue upon unassignment."""
    raw_time = total_days if total_days is not None else time_label
    time_str = f"{raw_time} days" if isinstance(raw_time, int) else str(raw_time)
    return (
        f"@{github_user} has been unassigned from this issue due to {time_str} "
        f"of inactivity with no updates. This issue is now open for other contributors to claim."
    )


def build_unassign_dm_message(
    github_org: str,
    repo: str,
    issue_number: int,
    issue_title: str,
    github_user: str,
    discord_user_id: str | None,
    time_label: str | int = "14 days",
    total_days: str | int | None = None,
) -> str:
    """Build follow-up DM notifying contributor of unassignment."""
    display_name = f"<@{discord_user_id}>" if discord_user_id else github_user
    title_str = issue_title.strip() if issue_title else f"Issue #{issue_number}"
    repo_full = f"{github_org}/{repo}" if github_org else repo
    raw_time = total_days if total_days is not None else time_label
    time_str = f"{raw_time} days" if isinstance(raw_time, int) else str(raw_time)
    return (
        f"**Gitcord Update: Issue #{issue_number}**\n"
        f"**Repository:** {repo_full}\n"
        f"**Issue:** {title_str}\n"
        f"> Hey {display_name}, you were unassigned from this issue due to {time_str} "
        f"of inactivity with no updates. This issue has been reopened for other contributors.\n\n"
        f"*Feel free to browse open issues and contribute again whenever you're ready!*"
    )


def has_contributor_activity(
    github_reader: Any,
    owner: str,
    repo: str,
    issue_number: int,
    github_user: str,
    since: datetime,
    author_prs_cache: dict[tuple[str, str], list[dict] | None] | None = None,
) -> tuple[bool | None, datetime | None]:
    """Check if contributor has made progress on the issue or repo since the given timestamp.

    Returns (has_activity, latest_activity_time).
    has_activity is:
      - True if recent activity was found (> since)
      - False if all checks succeeded and no recent activity was found
      - None if an error or fetch failure occurred (three-state activity result)
    """
    target_user = (github_user or "").strip().lower()
    latest_activity: datetime | None = None
    fetch_failed = False

    # 1. Check comments on the issue
    get_comments = getattr(github_reader, "get_issue_comments", None)
    if callable(get_comments):
        try:
            comments = get_comments(owner, repo, issue_number)
            if comments is None:
                fetch_failed = True
                logger.warning(
                    "Failed to fetch issue comments (returned None)",
                    extra={"repo": repo, "issue": issue_number},
                )
            else:
                for comment in comments:
                    user = comment.get("user") or {}
                    login = (user.get("login") or "").strip().lower()
                    if login == target_user:
                        created_at = _parse_utc_datetime(comment.get("created_at"))
                        if created_at and created_at > since and (latest_activity is None or created_at > latest_activity):
                            latest_activity = created_at
        except Exception as exc:  # noqa: BLE001
            fetch_failed = True
            logger.warning(
                "Failed to fetch issue comments for inactivity check",
                extra={"repo": repo, "issue": issue_number, "error": str(exc)},
            )
    else:
        fetch_failed = True
        logger.warning(
            "github_reader does not implement get_issue_comments",
            extra={"repo": repo, "issue": issue_number},
        )

    # 2. Check PRs by the author in this repo
    list_author_prs = getattr(github_reader, "get_author_prs_for_inactivity", None)
    if not callable(list_author_prs):
        list_author_prs = getattr(github_reader, "list_pull_requests_for_author", None)
    if callable(list_author_prs):
        cache_key = (target_user, repo)
        prs: list[dict] | None = None
        if author_prs_cache is not None and cache_key in author_prs_cache:
            prs = author_prs_cache[cache_key]
            if prs is None:
                fetch_failed = True
        else:
            try:
                prs = list_author_prs(github_user, repo=repo)
                if author_prs_cache is not None:
                    author_prs_cache[cache_key] = prs
                if prs is None:
                    fetch_failed = True
                    logger.warning(
                        "Failed to fetch author PRs (returned None)",
                        extra={"repo": repo, "author": github_user},
                    )
            except Exception as exc:  # noqa: BLE001
                fetch_failed = True
                if author_prs_cache is not None:
                    author_prs_cache[cache_key] = None
                logger.warning(
                    "Failed to fetch author PRs for inactivity check",
                    extra={"repo": repo, "author": github_user, "error": str(exc)},
                )
        if not fetch_failed and prs is not None:
            pattern = re.compile(rf"#\b{issue_number}\b", re.IGNORECASE)
            for pr in prs:
                title = str(pr.get("title") or "")
                body = str(pr.get("body") or "")

                # Only count PRs that mention this issue (#number in title/body)
                if pattern.search(title) or pattern.search(body):
                    pr_created = _parse_utc_datetime(pr.get("created_at"))
                    if pr_created and pr_created > since and (latest_activity is None or pr_created > latest_activity):
                        latest_activity = pr_created
                    pr_updated = _parse_utc_datetime(pr.get("updated_at"))
                    if pr_updated and pr_updated > since and (latest_activity is None or pr_updated > latest_activity):
                        latest_activity = pr_updated
    else:
        fetch_failed = True
        logger.warning(
            "github_reader does not implement list_pull_requests_for_author or get_author_prs_for_inactivity",
            extra={"repo": repo, "author": github_user},
        )

    if fetch_failed:
        return None, None

    if latest_activity is not None and latest_activity > since:
        return True, latest_activity

    return False, None


def _assignment_key(repo: str, issue_number: int, user: str) -> tuple[str, int, str]:
    return repo.lower(), issue_number, user.strip().lower()


def _assignment_history(
    events: Iterable[ContributionEvent],
) -> dict[tuple[str, int, str], list[ContributionEvent]]:
    history: dict[tuple[str, int, str], list[ContributionEvent]] = defaultdict(list)
    for event in events:
        number = event.payload.get("issue_number")
        if event.event_type in {"issue_assigned", "issue_unassigned"} and isinstance(number, int):
            history[_assignment_key(event.repo, number, event.github_user)].append(event)
    for items in history.values():
        items.sort(key=lambda event: event.created_at)
    return history


def _assignment_event_id(event: ContributionEvent | None) -> str | None:
    value = event.payload.get("assignment_event_id") if event is not None else None
    return str(value) if value is not None else None


def _log_assignment_history_deferral(repo: str, issue_number: int, assignee: str, reason: str) -> None:
    logger.warning(
        "Skipping inactivity action: inconsistent assignment history (%s)",
        reason,
        extra={"repo": repo, "issue": issue_number, "assignee": assignee, "reason": reason},
    )


def _new_assignment(
    record: dict, event: ContributionEvent | None, now: datetime
) -> bool:
    """Only positive, newer assignment evidence can reset a live tracker."""
    assigned_at = _parse_utc_datetime(record.get("assigned_at"))
    return bool(
        event is not None
        and assigned_at is not None
        and assigned_at < event.created_at <= now
        and (
            _assignment_event_id(event) is None
            or _assignment_event_id(event) != record.get("assignment_event_id")
        )
    )


def run_issue_inactivity_lifecycle(
    github_reader: Any,
    github_writer: Any,
    discord_writer: DiscordWriter,
    storage: Any,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
    now: datetime | None = None,
    open_issues: Iterable[dict] | None = None,
    mentor_github_users: set[str] | None = None,
    assignment_events: Iterable[ContributionEvent] = (),
) -> None:
    """Scan assigned open issues and run 2-stage inactivity check-in and escalation."""
    if not getattr(config, "issue_inactivity_reminders", False):
        return

    if not _lifecycle_lock.acquire(blocking=False):
        logger.info("Issue inactivity lifecycle is already running; skipping execution.")
        return

    try:
        current_time = now or datetime.now(UTC)
        inactivity_days = getattr(config, "issue_inactivity_days", 7) or 7
        escalate_days = getattr(config, "issue_inactivity_escalate_days", 7) or 7
        auto_unassign = getattr(config, "issue_inactivity_auto_unassign", False)
        comment_on_unassign = getattr(config, "issue_inactivity_comment_on_unassign", False)

        inactivity_delta = timedelta(days=inactivity_days)
        inactivity_label = f"{inactivity_days} days"
        escalate_delta = timedelta(days=escalate_days)
        total_time_label = f"{inactivity_days + escalate_days} days"

        # Maintainer / mentor check helper
        permission_cache: dict[str, bool] = {}
        known_mentors: set[str] = {u.strip().lower() for u in (mentor_github_users or set()) if u}

        def _get_assignee_permission_state(login: str, repo_name: str) -> bool | None:
            """Check contributor permission status for inactivity handling.

            Returns:
              - True: confirmed elevated (maintainer, admin, write, mentor)
              - False: confirmed non-elevated (regular contributor)
              - None: unknown / error / inconclusive lookup
            """
            clean = (login or "").strip().lower()
            if not clean:
                return False
            if clean in known_mentors:
                return True
            cache_key = f"{repo_name.lower()}:{clean}"
            if cache_key in permission_cache:
                return permission_cache[cache_key]

            # 1. Primary check: github_reader.has_write_access
            has_write_fn = getattr(github_reader, "has_write_access", None)
            if callable(has_write_fn):
                try:
                    res = has_write_fn(github_org, repo_name, login)
                    if res is True or (isinstance(res, bool) and res):
                        permission_cache[cache_key] = True
                        return True
                    if res is False or (isinstance(res, bool) and not res):
                        permission_cache[cache_key] = False
                        return False
                except Exception as exc:
                    logger.warning(
                        "Failed to check write access for assignee in %s: %s (%s)",
                        repo_name,
                        login,
                        exc,
                        exc_info=True,
                        extra={"repo": repo_name, "assignee": login, "error": str(exc)},
                    )

            # 2. Fallback check: github_reader.check_user_permission
            check_perm_fn = getattr(github_reader, "check_user_permission", None)
            if callable(check_perm_fn):
                try:
                    perm = check_perm_fn(github_org, repo_name, login)
                    if isinstance(perm, str):
                        perm_lower = perm.strip().lower()
                        if perm_lower in {"admin", "maintain", "write"}:
                            permission_cache[cache_key] = True
                            return True
                        if perm_lower in {"triage", "read", "none"}:
                            permission_cache[cache_key] = False
                            return False
                except Exception as exc:
                    logger.warning(
                        "Failed to check user permission for assignee in %s: %s (%s)",
                        repo_name,
                        login,
                        exc,
                        exc_info=True,
                        extra={"repo": repo_name, "assignee": login, "error": str(exc)},
                    )

            return None

        def _is_maintainer_or_mentor(login: str, repo_name: str) -> bool:
            return _get_assignee_permission_state(login, repo_name) is True


        # Discover open issues (use passed-in open_issues to avoid duplicate GitHub API calls)
        if open_issues is not None:
            active_issues: list[dict] = list(open_issues)
        else:
            list_issues = getattr(github_reader, "list_open_issues", None)
            if not callable(list_issues):
                logger.debug("Inactivity lifecycle: GitHub reader has no list_open_issues")
                return
            active_issues = list(list_issues())

        # Collect open issues and current assignees across repositories
        open_issues_by_repo: dict[str, set[int]] = defaultdict(set)
        active_assignments: set[tuple[str, int, str]] = set()
        scanned_repos: set[str] = set()

        if callable(getattr(github_reader, "list_org_repo_names", None)):
            try:
                names = github_reader.list_org_repo_names()
                if isinstance(names, (list, set, tuple)):
                    scanned_repos.update(names)
            except Exception:
                logger.debug("Failed to list org repo names for inactivity reconciliation", exc_info=True)

        for issue in active_issues:
            repo = issue.get("repo")
            issue_number = issue.get("number")
            if not repo or issue_number is None:
                continue
            scanned_repos.add(repo)
            open_issues_by_repo[repo].add(issue_number)

            raw_assignees = issue.get("assignees") or []
            for a in raw_assignees:
                login = None
                if isinstance(a, dict):
                    login = a.get("login")
                elif isinstance(a, str) and a.strip():
                    login = a.strip()
                if login:
                    active_assignments.add((repo, issue_number, login.strip().lower()))

        # Reconcile existing active trackers: close when issue closes or contributor is unassigned
        get_active_trackers_fn = getattr(storage, "list_active_issue_inactivity_trackers", None)
        close_tracker_fn = getattr(storage, "close_issue_inactivity_tracking", None)
        if callable(get_active_trackers_fn) and callable(close_tracker_fn):
            active_trackers = get_active_trackers_fn()
            repos_to_check = scanned_repos if scanned_repos else {t["repo"] for t in active_trackers if t.get("repo")}

            successful_repos: set[str] | None = None
            get_successful_repos_fn = getattr(github_reader, "get_successful_issue_listing_repos", None)
            if callable(get_successful_repos_fn):
                try:
                    res = get_successful_repos_fn()
                    if isinstance(res, (set, list, tuple)):
                        successful_repos = set(res)
                except Exception:
                    logger.debug("Failed to get successful issue listing repos", exc_info=True)

            failed_repos: set[str] = set()
            get_failed_repos_fn = getattr(github_reader, "get_failed_issue_listing_repos", None)
            if callable(get_failed_repos_fn):
                try:
                    res = get_failed_repos_fn()
                    if isinstance(res, (set, list, tuple)):
                        failed_repos = set(res)
                except Exception:
                    logger.debug("Failed to get failed issue listing repos", exc_info=True)

            for tracker in active_trackers:
                t_repo = tracker.get("repo")
                t_num = tracker.get("issue_number")
                t_user = tracker.get("github_user")
                if not t_repo or t_num is None or not t_user:
                    continue
                if t_repo not in repos_to_check:
                    continue

                t_user_lower = t_user.strip().lower()
                if t_num not in open_issues_by_repo.get(t_repo, set()):
                    # Issue is not in open_issues_by_repo.
                    # Prevent incomplete issue listings from closing trackers as resolved:
                    # only mark resolved when the repository's open issues were listed
                    # successfully, or confirm closure via get_issue.
                    listing_failed = (
                        t_repo in failed_repos
                        or (successful_repos is not None and t_repo not in successful_repos)
                    )
                    confirmed_closed = False
                    if not listing_failed:
                        confirmed_closed = True
                    elif callable(getattr(github_reader, "get_issue", None)):
                        try:
                            try:
                                issue_obj = github_reader.get_issue(github_org, t_repo, t_num)
                            except TypeError:
                                issue_obj = github_reader.get_issue(t_repo, t_num)
                            if isinstance(issue_obj, dict) and issue_obj.get("state") == "closed":
                                confirmed_closed = True
                        except Exception:
                            logger.debug("Failed to verify issue closure via get_issue", exc_info=True)

                    if confirmed_closed:
                        close_tracker_fn(t_repo, t_num, t_user, status="resolved")
                        logger.info(
                            "Closed inactivity tracker for closed issue",
                            extra={"repo": t_repo, "issue": t_num, "assignee": t_user},
                        )
                    else:
                        logger.warning(
                            "Skipped closing tracker as resolved; repo issue listing failed and closure not confirmed",
                            extra={"repo": t_repo, "issue": t_num, "assignee": t_user},
                        )
                elif (t_repo, t_num, t_user_lower) not in active_assignments:
                    # Issue is still open, but contributor is no longer assigned -> unassigned
                    close_tracker_fn(t_repo, t_num, t_user, status="unassigned")
                    logger.info(
                        "Closed inactivity tracker for unassigned contributor",
                        extra={"repo": t_repo, "issue": t_num, "assignee": t_user},
                    )

        # Raw PR cache for the duration of the lifecycle run: (assignee_login, repo) -> list[dict] | None
        author_prs_cache: dict[tuple[str, str], list[dict] | None] = {}

        # Persisted events may be replayed or may have survived a failed lifecycle run.
        history = _assignment_history(assignment_events)
        verified_history: dict[tuple[str, int], dict | None] = {}
        read_history = getattr(github_reader, "get_issue_assignment_events", None)

        # Process active assignments
        for issue in active_issues:
            repo = issue.get("repo")
            issue_number = issue.get("number")
            if not repo or issue_number is None:
                continue

            raw_assignees = issue.get("assignees") or []
            assignee_logins: list[str] = []
            for a in raw_assignees:
                if isinstance(a, dict):
                    login = a.get("login")
                    if login:
                        assignee_logins.append(login)
                elif isinstance(a, str) and a.strip():
                    assignee_logins.append(a.strip())

            issue_title = issue.get("title") or f"Issue #{issue_number}"
            issue_created_at = _parse_utc_datetime(issue.get("created_at")) or current_time

            # Check existing tracking records for each assignee
            for assignee in assignee_logins:
                record = None
                get_rec = getattr(storage, "get_issue_inactivity_record", None)
                if callable(get_rec):
                    record = get_rec(repo, issue_number, assignee)

                key = _assignment_key(repo, issue_number, assignee)
                latest_assignment = next(
                    (event for event in reversed(history.get(key, []))
                     if event.event_type == "issue_assigned" and event.created_at <= current_time),
                    None,
                )
                event_id = _assignment_event_id(latest_assignment)
                event_kwargs = {"assignment_event_id": event_id} if event_id is not None else {}

                if record is None:
                    # First time seeing this assignment: initialize tracking
                    first_seen = current_time
                    track_fn = getattr(storage, "track_issue_assignment", None)
                    if callable(track_fn):
                        track_fn(
                            repo=repo,
                            issue_number=issue_number,
                            github_user=assignee,
                            assigned_at=first_seen,
                            last_activity_at=first_seen,
                            **event_kwargs,
                        )
                    record = {
                        "repo": repo,
                        "issue_number": issue_number,
                        "github_user": assignee,
                        "assigned_at": first_seen.isoformat(),
                        "last_activity_at": first_seen.isoformat(),
                        "status": "assigned",
                        "reminder_sent_at": None,
                        "escalated_at": None,
                        "assignment_event_id": event_id,
                    }
                else:
                    status = record.get("status") or "assigned"
                    if status in {"unassigned", "resolved"} or _new_assignment(
                        record, latest_assignment, current_time
                    ):
                        # A terminal tracker or a newer assignment event starts a fresh lifecycle.
                        reset_fn = getattr(storage, "reset_issue_inactivity_tracking", None)
                        if callable(reset_fn):
                            reset_result = reset_fn(
                                repo=repo,
                                issue_number=issue_number,
                                github_user=assignee,
                                assigned_at=current_time,
                                last_activity_at=current_time,
                                expected_assigned_at=record["assigned_at"],
                                **event_kwargs,
                            )
                            if reset_result is False:
                                continue  # Another lifecycle already changed this tracker.
                            logger.info(
                                "Assignment changed; inactivity lifecycle reset",
                                extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                            )
                        else:
                            track_fn = getattr(storage, "track_issue_assignment", None)
                            if callable(track_fn):
                                track_fn(
                                    repo=repo,
                                    issue_number=issue_number,
                                    github_user=assignee,
                                    assigned_at=current_time,
                                    last_activity_at=current_time,
                                    **event_kwargs,
                                )
                        record = {
                            "repo": repo,
                            "issue_number": issue_number,
                            "github_user": assignee,
                            "assigned_at": current_time.isoformat(),
                            "last_activity_at": current_time.isoformat(),
                            "status": "assigned",
                            "reminder_sent_at": None,
                            "escalated_at": None,
                            "assignment_event_id": event_id,
                        }

                last_act = _parse_utc_datetime(record.get("last_activity_at")) or issue_created_at
                reminder_sent_at = _parse_utc_datetime(record.get("reminder_sent_at"))

                # Skip activity fetches when both inactivity and escalation clocks are below thresholds
                is_inactivity_due = (reminder_sent_at is None) and ((current_time - last_act) >= inactivity_delta)
                is_escalation_due = auto_unassign and (
                    reminder_sent_at is not None and (current_time - reminder_sent_at) >= escalate_delta
                )

                # Without auto-unassign nothing else re-checks activity after a reminder, so a reply
                # would never reset the clock. Re-check once per escalate window after the reminder.
                recheck_key: str | None = None
                if not auto_unassign and reminder_sent_at is not None:
                    reminder_age = current_time - reminder_sent_at
                    if reminder_age >= escalate_delta:
                        recheck_key = (
                            f"issue_inactivity_recheck:{repo}:{issue_number}:{assignee}:"
                            f"{reminder_sent_at.isoformat()}:{reminder_age // escalate_delta}"
                        )
                        was_checked = getattr(storage, "was_notification_sent", None)
                        if callable(was_checked) and was_checked(recheck_key):
                            recheck_key = None
                is_recheck_due = recheck_key is not None

                if not is_inactivity_due and not is_escalation_due and not is_recheck_due:
                    # Neither reminder nor escalation is due; leave last_activity_at unchanged
                    # and continue using it as since on the next check.
                    continue

                # Skip assignees who are maintainers/mentors or whose permission check is inconclusive
                perm_state = _get_assignee_permission_state(assignee, repo)
                if perm_state is True:
                    logger.debug(
                        "Skipping inactivity check for maintainer/mentor assignee",
                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                    )
                    continue
                if perm_state is None:
                    logger.warning(
                        "Skipping inactivity check for assignee due to inconclusive permission check",
                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                    )
                    continue

                # Check for recent contributor activity (resets timer)
                has_activity, new_act_time = has_contributor_activity(
                    github_reader=github_reader,
                    owner=github_org,
                    repo=repo,
                    issue_number=issue_number,
                    github_user=assignee,
                    since=last_act,
                    author_prs_cache=author_prs_cache,
                )

                if has_activity is None:
                    logger.warning(
                        "Skipping inactivity check for assignee due to activity fetch failure",
                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                    )
                    continue

                if has_activity and new_act_time:
                    update_act_fn = getattr(storage, "update_issue_inactivity_activity", None)
                    if callable(update_act_fn):
                        update_act_fn(repo, issue_number, assignee, new_act_time)
                    logger.info(
                        "Activity detected for assigned contributor; clock reset",
                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                    )
                    continue

                # The stored activity window is not authoritative assignment history.
                # Before acting on a due tracker, verify the full timeline once per issue.
                issue_key = (repo, issue_number)
                if issue_key not in verified_history:
                    try:
                        fresh_events = (
                            read_history(github_org, repo, issue_number)
                            if callable(read_history) else None
                        )
                        verified_history[issue_key] = (
                            _assignment_history(fresh_events)
                            if isinstance(fresh_events, list) else None
                        )
                    # Reader implementations can fail in different ways; never act
                    # on an unverified assignment when any reader error occurs.
                    except Exception:  # noqa: BLE001
                        verified_history[issue_key] = None
                fresh_history = verified_history[issue_key]
                if fresh_history is None:
                    logger.warning(
                        "Skipping inactivity action: assignment history could not be verified",
                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                    )
                    continue
                events = fresh_history.get(key, [])
                latest = events[-1] if events else None
                stored_events = history.get(key, [])
                if stored_events and (
                    latest is None or latest.created_at < stored_events[-1].created_at
                ):
                    # A fresh read older than persisted evidence is not safe to act on.
                    _log_assignment_history_deferral(
                        repo, issue_number, assignee, "history_older_than_persisted"
                    )
                    continue
                if latest is not None and (
                    latest.event_type != "issue_assigned" or latest.created_at > current_time
                ):
                    # The assignment changed after the open-issue snapshot, or is inconsistent.
                    _log_assignment_history_deferral(
                        repo, issue_number, assignee, "latest_event_not_active_assignment"
                    )
                    continue

                tracked_at = _parse_utc_datetime(record.get("assigned_at"))
                latest_id = _assignment_event_id(latest)
                same_second_reassignment = False
                if latest is not None and tracked_at is not None:
                    boundary = tracked_at.replace(microsecond=0)
                    if latest.created_at.replace(microsecond=0) == boundary:
                        # A wall-clock first-seen time cannot order GitHub events in the
                        # same second. Prefer a stable timeline event identity, and grant
                        # a fresh window once for ambiguous legacy trackers.
                        marker = record.get("assignment_event_id")
                        same_second_reassignment = bool(
                            (marker is not None and latest_id != marker)
                            or (marker is None and any(
                                event.event_type == "issue_unassigned"
                                and event.created_at.replace(microsecond=0) == boundary
                                for event in events
                            ))
                        )
                        if same_second_reassignment and latest_id is None:
                            _log_assignment_history_deferral(
                                repo, issue_number, assignee, "event_id_missing"
                            )
                            continue  # Cannot safely distinguish or consume the event.
                if _new_assignment(record, latest, current_time) or same_second_reassignment:
                    reset_fn = getattr(storage, "reset_issue_inactivity_tracking", None)
                    if callable(reset_fn):
                        reset_result = reset_fn(
                            repo=repo,
                            issue_number=issue_number,
                            github_user=assignee,
                            assigned_at=current_time,
                            last_activity_at=current_time,
                            assignment_event_id=latest_id,
                            expected_assigned_at=record["assigned_at"],
                        )
                        if reset_result is not False:
                            logger.info(
                                "Assignment timeline verified reassignment; inactivity lifecycle reset",
                                extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                            )
                    continue  # Never act using the old lifecycle.
                marker = record.get("assignment_event_id")
                if marker is not None and not any(
                    _assignment_event_id(event) == marker for event in events
                ):
                    # A known assignment is missing from the supposedly complete history.
                    _log_assignment_history_deferral(
                        repo, issue_number, assignee, "known_event_missing"
                    )
                    continue

                if is_recheck_due:
                    # Still inactive after the reminder: no repeat DM and no unassign without
                    # auto_unassign. Record the check so this window is not re-fetched every sync.
                    mark_checked = getattr(storage, "mark_notification_sent", None)
                    if callable(mark_checked):
                        event = ContributionEvent(
                            github_user=assignee,
                            event_type="issue_inactivity_recheck",
                            repo=repo,
                            created_at=current_time,
                            payload={"issue_number": issue_number},
                        )
                        mark_checked(recheck_key, event, "", None, assignee)
                    continue

                discord_user_id = resolve_github_to_discord(storage, assignee)

                # Stage 2: 7 days after reminder_sent_at (escalate_days)
                escalation_due = False
                if auto_unassign and reminder_sent_at is not None:
                    escalation_due = (current_time - reminder_sent_at) >= escalate_delta

                if escalation_due:
                    # Escalation / auto-unassign
                    if policy.allow_github_mutations:
                        # 1. Unassign on GitHub
                        unassign_fn = getattr(github_writer, "unassign_issue", None)
                        unassigned = False
                        if callable(unassign_fn):
                            try:
                                unassigned = bool(unassign_fn(github_org, repo, issue_number, assignee))
                            except Exception as exc:  # noqa: BLE001
                                logger.error(
                                    "Failed to unassign inactive contributor",
                                    extra={"repo": repo, "issue": issue_number, "assignee": assignee, "error": str(exc)},
                                )
                        if not unassigned:
                            continue  # retry next run; do not comment, DM, or record

                        # 2. Courtesy comment on issue
                        if comment_on_unassign:
                            comment_fn = getattr(github_writer, "create_issue_comment", None)
                            if callable(comment_fn):
                                try:
                                    comment_fn(
                                        github_org,
                                        repo,
                                        issue_number,
                                        build_unassign_comment(assignee, total_time_label),
                                    )
                                except Exception as exc:  # noqa: BLE001
                                    logger.warning(
                                        "Failed to post unassignment comment",
                                        extra={"repo": repo, "issue": issue_number, "error": str(exc)},
                                    )

                        # 3. Follow-up DM to verified contributor
                        if discord_user_id and policy.allow_discord_mutations:
                            unassign_dm = build_unassign_dm_message(
                                github_org=github_org,
                                repo=repo,
                                issue_number=issue_number,
                                issue_title=issue_title,
                                github_user=assignee,
                                discord_user_id=discord_user_id,
                                time_label=total_time_label,
                            )
                            _send_discord_notification(
                                discord_writer=discord_writer,
                                discord_user_id=discord_user_id,
                                message=unassign_dm,
                                channel_id=None,
                                policy=policy,
                            )

                        # Record escalation in storage
                        esc_fn = getattr(storage, "record_issue_inactivity_escalation", None)
                        if callable(esc_fn):
                            esc_fn(repo, issue_number, assignee, current_time, status="unassigned")

                        audit_fn = getattr(storage, "append_audit_event", None)
                        if callable(audit_fn):
                            audit_fn(_inactivity_audit_event(
                                "issue_inactivity_unassigned",
                                repo=repo,
                                issue_number=issue_number,
                                assignee=assignee,
                                discord_user_id=discord_user_id,
                                when=current_time,
                                total_time=total_time_label,
                            ))
                    else:
                        # Dry run / observer mode (auto-unassign is True, but mutations not allowed)
                        rem_key_part = (
                            reminder_sent_at.isoformat()
                            if reminder_sent_at
                            else f"unverified:{last_act.isoformat()}"
                        )
                        dry_run_dedupe_key = (
                            f"issue_inactivity_escalated_dry_run:{repo}:{issue_number}:{assignee}:{rem_key_part}"
                        )
                        was_sent = getattr(storage, "was_notification_sent", None)
                        already_logged = False
                        if callable(was_sent):
                            already_logged = bool(was_sent(dry_run_dedupe_key))
                        else:
                            audit_events = getattr(storage, "audit_events", None)
                            if isinstance(audit_events, list):
                                already_logged = _audit_logged(
                                    audit_events,
                                    "issue_inactivity_escalated_dry_run",
                                    repo,
                                    issue_number,
                                    assignee,
                                )
                        if already_logged:
                            continue

                        logger.info(
                            "[DRY-RUN / AUDIT] Would unassign inactive contributor after %s",
                            total_time_label,
                            extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                        )

                        audit_fn = getattr(storage, "append_audit_event", None)
                        if callable(audit_fn):
                            audit_fn(_inactivity_audit_event(
                                "issue_inactivity_escalated_dry_run",
                                repo=repo,
                                issue_number=issue_number,
                                assignee=assignee,
                                discord_user_id=discord_user_id,
                                when=current_time,
                                total_time=total_time_label,
                            ))

                        mark_sent = getattr(storage, "mark_notification_sent", None)
                        if callable(mark_sent):
                            event = ContributionEvent(
                                github_user=assignee,
                                event_type="issue_inactivity_escalated_dry_run",
                                repo=repo,
                                created_at=current_time,
                                payload={"issue_number": issue_number, "total_time": total_time_label},
                            )
                            mark_sent(dry_run_dedupe_key, event, discord_user_id or "", None, assignee)

                    continue

                # Stage 1: Inactive (send check-in DM reminder)
                if (current_time - last_act) >= inactivity_delta:
                    dedupe_key = (
                        f"issue_inactivity_checkin:{repo}:{issue_number}:{assignee}:{last_act.isoformat()}"
                    )
                    was_sent = getattr(storage, "was_notification_sent", None)
                    if callable(was_sent) and was_sent(dedupe_key):
                        continue

                    if discord_user_id:
                        msg = build_checkin_message(
                            github_org=github_org,
                            repo=repo,
                            issue_number=issue_number,
                            issue_title=issue_title,
                            github_user=assignee,
                            discord_user_id=discord_user_id,
                            time_label=inactivity_label,
                        )
                        sent = _send_discord_notification(
                            discord_writer=discord_writer,
                            discord_user_id=discord_user_id,
                            message=msg,
                            channel_id=None,
                            policy=policy,
                        )
                        if sent:
                            rem_fn = getattr(storage, "record_issue_inactivity_reminder", None)
                            if callable(rem_fn):
                                rem_fn(repo, issue_number, assignee, current_time)

                            mark_sent = getattr(storage, "mark_notification_sent", None)
                            if callable(mark_sent):
                                event = ContributionEvent(
                                    github_user=assignee,
                                    event_type="issue_inactivity_checkin",
                                    repo=repo,
                                    created_at=current_time,
                                    payload={"issue_number": issue_number, "days": inactivity_days},
                                )
                                mark_sent(dedupe_key, event, discord_user_id, None, assignee)

                            logger.info(
                                "Sent %s inactivity check-in reminder",
                                inactivity_label,
                                extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                            )
                        elif not policy.allow_discord_mutations:
                            dry_run_dedupe_key = (
                                f"issue_inactivity_checkin_dry_run:{repo}:{issue_number}:{assignee}:{last_act.isoformat()}"
                            )
                            was_sent = getattr(storage, "was_notification_sent", None)
                            already_logged = False
                            if callable(was_sent):
                                already_logged = bool(was_sent(dry_run_dedupe_key))
                            else:
                                audit_events = getattr(storage, "audit_events", None)
                                if isinstance(audit_events, list):
                                    already_logged = _audit_logged(
                                        audit_events,
                                        "issue_inactivity_checkin_dry_run",
                                        repo,
                                        issue_number,
                                        assignee,
                                    )
                            if already_logged:
                                continue

                            logger.info(
                                "[DRY-RUN / AUDIT] Would send %s inactivity check-in reminder",
                                inactivity_label,
                                extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                            )

                            audit_fn = getattr(storage, "append_audit_event", None)
                            if callable(audit_fn):
                                audit_fn(_inactivity_audit_event(
                                    "issue_inactivity_checkin_dry_run",
                                    repo=repo,
                                    issue_number=issue_number,
                                    assignee=assignee,
                                    discord_user_id=discord_user_id,
                                    when=current_time,
                                    days=inactivity_days,
                                ))

                            mark_sent = getattr(storage, "mark_notification_sent", None)
                            if callable(mark_sent):
                                event = ContributionEvent(
                                    github_user=assignee,
                                    event_type="issue_inactivity_checkin_dry_run",
                                    repo=repo,
                                    created_at=current_time,
                                    payload={"issue_number": issue_number, "days": inactivity_days},
                                )
                                mark_sent(dry_run_dedupe_key, event, discord_user_id or "", None, assignee)
                        else:
                            # Discord DM delivery failed for verified contributor (e.g. DMs disabled or bot blocked).
                            # Fall back to posting a check-in comment on GitHub issue to prevent livelock and auto-unassign immunity.
                            logger.info(
                                "Discord DM delivery failed for verified contributor %s; falling back to GitHub issue comment",
                                assignee,
                                extra={"repo": repo, "issue": issue_number, "assignee": assignee, "discord_user_id": discord_user_id},
                            )
                            if policy.allow_github_mutations:
                                comment_fn = getattr(github_writer, "create_issue_comment", None)
                                posted = False
                                if callable(comment_fn):
                                    try:
                                        posted = bool(
                                            comment_fn(
                                                github_org,
                                                repo,
                                                issue_number,
                                                build_checkin_comment(assignee, inactivity_label),
                                            )
                                        )
                                    except Exception as exc:  # noqa: BLE001
                                        logger.warning(
                                            "Failed to post check-in warning comment as fallback for verified contributor",
                                            extra={"repo": repo, "issue": issue_number, "assignee": assignee, "error": str(exc)},
                                        )
                                if posted:
                                    rem_fn = getattr(storage, "record_issue_inactivity_reminder", None)
                                    if callable(rem_fn):
                                        rem_fn(repo, issue_number, assignee, current_time)

                                    mark_sent = getattr(storage, "mark_notification_sent", None)
                                    if callable(mark_sent):
                                        event = ContributionEvent(
                                            github_user=assignee,
                                            event_type="issue_inactivity_checkin",
                                            repo=repo,
                                            created_at=current_time,
                                            payload={"issue_number": issue_number, "days": inactivity_days},
                                        )
                                        mark_sent(dedupe_key, event, discord_user_id, None, assignee)

                                    logger.info(
                                        "Posted %s inactivity check-in comment as fallback for verified contributor",
                                        inactivity_label,
                                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                                    )
                            elif not policy.allow_github_mutations:
                                dry_run_dedupe_key = (
                                    f"issue_inactivity_checkin_dry_run:{repo}:{issue_number}:{assignee}:{last_act.isoformat()}"
                                )
                                was_sent = getattr(storage, "was_notification_sent", None)
                                already_logged = False
                                if callable(was_sent):
                                    already_logged = bool(was_sent(dry_run_dedupe_key))
                                else:
                                    audit_events = getattr(storage, "audit_events", None)
                                    if isinstance(audit_events, list):
                                        already_logged = _audit_logged(
                                            audit_events,
                                            "issue_inactivity_checkin_dry_run",
                                            repo,
                                            issue_number,
                                            assignee,
                                        )
                                if not already_logged:
                                    logger.info(
                                        "[DRY-RUN / AUDIT] Would post %s inactivity check-in comment as fallback for verified contributor",
                                        inactivity_label,
                                        extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                                    )

                                    audit_fn = getattr(storage, "append_audit_event", None)
                                    if callable(audit_fn):
                                        audit_fn(_inactivity_audit_event(
                                            "issue_inactivity_checkin_dry_run",
                                            repo=repo,
                                            issue_number=issue_number,
                                            assignee=assignee,
                                            discord_user_id=discord_user_id,
                                            when=current_time,
                                            days=inactivity_days,
                                        ))

                                    mark_sent = getattr(storage, "mark_notification_sent", None)
                                    if callable(mark_sent):
                                        event = ContributionEvent(
                                            github_user=assignee,
                                            event_type="issue_inactivity_checkin_dry_run",
                                            repo=repo,
                                            created_at=current_time,
                                            payload={"issue_number": issue_number, "days": inactivity_days},
                                        )
                                        mark_sent(dry_run_dedupe_key, event, discord_user_id or "", None, assignee)
                    else:
                        # Unverified contributor: cannot send Discord DM; warn via GitHub comment
                        if policy.allow_github_mutations:
                            comment_fn = getattr(github_writer, "create_issue_comment", None)
                            posted = False
                            if callable(comment_fn):
                                try:
                                    posted = bool(
                                        comment_fn(
                                            github_org,
                                            repo,
                                            issue_number,
                                            build_checkin_comment(assignee, inactivity_label),
                                        )
                                    )
                                except Exception as exc:  # noqa: BLE001
                                    logger.warning(
                                        "Failed to post check-in warning comment for unverified contributor",
                                        extra={"repo": repo, "issue": issue_number, "assignee": assignee, "error": str(exc)},
                                    )
                            if posted:
                                rem_fn = getattr(storage, "record_issue_inactivity_reminder", None)
                                if callable(rem_fn):
                                    rem_fn(repo, issue_number, assignee, current_time)

                                mark_sent = getattr(storage, "mark_notification_sent", None)
                                if callable(mark_sent):
                                    event = ContributionEvent(
                                        github_user=assignee,
                                        event_type="issue_inactivity_checkin",
                                        repo=repo,
                                        created_at=current_time,
                                        payload={"issue_number": issue_number, "days": inactivity_days},
                                    )
                                    mark_sent(dedupe_key, event, "", None, assignee)

                                logger.info(
                                    "Posted %s inactivity check-in comment for unverified contributor",
                                    inactivity_label,
                                    extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                                )
                        elif not policy.allow_github_mutations:
                            dry_run_dedupe_key = (
                                f"issue_inactivity_checkin_dry_run:{repo}:{issue_number}:{assignee}:{last_act.isoformat()}"
                            )
                            was_sent = getattr(storage, "was_notification_sent", None)
                            already_logged = False
                            if callable(was_sent):
                                already_logged = bool(was_sent(dry_run_dedupe_key))
                            else:
                                audit_events = getattr(storage, "audit_events", None)
                                if isinstance(audit_events, list):
                                    already_logged = _audit_logged(
                                        audit_events,
                                        "issue_inactivity_checkin_dry_run",
                                        repo,
                                        issue_number,
                                        assignee,
                                    )
                            if already_logged:
                                continue

                            logger.info(
                                "[DRY-RUN / AUDIT] Would post %s inactivity check-in comment for unverified contributor",
                                inactivity_label,
                                extra={"repo": repo, "issue": issue_number, "assignee": assignee},
                            )

                            audit_fn = getattr(storage, "append_audit_event", None)
                            if callable(audit_fn):
                                audit_fn(_inactivity_audit_event(
                                    "issue_inactivity_checkin_dry_run",
                                    repo=repo,
                                    issue_number=issue_number,
                                    assignee=assignee,
                                    discord_user_id=None,
                                    when=current_time,
                                    days=inactivity_days,
                                ))

                            mark_sent = getattr(storage, "mark_notification_sent", None)
                            if callable(mark_sent):
                                event = ContributionEvent(
                                    github_user=assignee,
                                    event_type="issue_inactivity_checkin_dry_run",
                                    repo=repo,
                                    created_at=current_time,
                                    payload={"issue_number": issue_number, "days": inactivity_days},
                                )
                                mark_sent(dry_run_dedupe_key, event, "", None, assignee)
    finally:
        _lifecycle_lock.release()
