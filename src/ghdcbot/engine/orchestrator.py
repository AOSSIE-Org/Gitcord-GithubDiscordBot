from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from ghdcbot.config.models import BotConfig, IdentityMapping, MergeRoleRulesConfig, RoleMappingConfig
from ghdcbot.config.sync_safety import assert_sync_safe
from ghdcbot.core.interfaces import (
    DiscordReader,
    DiscordWriter,
    GitHubReader,
    GitHubWriter,
    Storage,
)
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.core.models import ContributionEvent, GitHubAssignmentPlan
from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy
from ghdcbot.engine.inactivity import run_issue_inactivity_lifecycle
from ghdcbot.engine.channel_routes import apply_stored_channel_routes
from ghdcbot.engine.notifications import (
    run_coderabbit_reminders,
    send_issue_opened_channel_notification,
    send_issue_opened_github_link_comment,
    send_notification_for_event,
    send_pr_opened_channel_notification,
    send_pr_opened_github_link_comment,
    update_issue_channel_announcement_for_event,
    update_pr_channel_announcement_for_event,
)
from ghdcbot.engine.digest import maybe_post_weekly_digest
from ghdcbot.engine.planning import matching_repo_contributor_roles, plan_discord_roles
from ghdcbot.engine.pr_timeline_refresh import refresh_pr_channel_timelines, timeline_enabled
from ghdcbot.engine.reporting import (
    build_activity_feed_markdown,
    write_activity_report,
    write_reports,
)
from ghdcbot.logging.sync_context import SyncSession


_REPO_RETRY_CURSOR_PREFIX = "github:retry:"


def _load_repo_retry_cursors(storage: Any, period_start: datetime) -> dict[str, datetime]:
    """Per-repo restart points left by earlier syncs that could not read a repo fully.

    Points older than the activity window are raised to its start: older events no longer
    count towards scores, so retrying them forever would only cost API quota.
    """
    list_cursors = getattr(storage, "list_cursors", None)
    if not callable(list_cursors):
        return {}
    return {
        source[len(_REPO_RETRY_CURSOR_PREFIX) :]: max(cursor, period_start)
        for source, cursor in list_cursors(_REPO_RETRY_CURSOR_PREFIX).items()
    }


def _retry_cursors_supported(storage: Any) -> bool:
    return all(
        callable(getattr(storage, name, None))
        for name in ("list_cursors", "set_cursor", "delete_cursor")
    )


def _save_repo_retry_cursors(
    storage: Any,
    incomplete_repos: frozenset[str],
    previous: dict[str, datetime],
    prior_cursor: datetime,
    period_start: datetime,
    logger: logging.Logger,
) -> None:
    """Persist restart points for repos that were not fully read.

    The global cursor still moves forward for healthy repos. An incomplete repo keeps its
    earlier restart point (or the pre-sync cursor), so events its failed requests hid are
    fetched again instead of falling behind the cursor for good. Re-reading is safe because
    contributions and notification claims are deduplicated.

    Call this before the global cursor is saved: if the process dies in between, the repo is
    retried instead of being skipped.
    """
    for repo in sorted(incomplete_repos):
        restart = max(min(previous.get(repo, prior_cursor), prior_cursor), period_start)
        storage.set_cursor(f"{_REPO_RETRY_CURSOR_PREFIX}{repo}", restart)
    if incomplete_repos:
        logger.warning(
            "GitHub ingestion incomplete for some repositories; they will be retried",
            extra={"repos": sorted(incomplete_repos)},
        )


def _clear_repo_retry_cursors(
    storage: Any, incomplete_repos: frozenset[str], previous: dict[str, datetime]
) -> None:
    """Drop restart points of repos that read cleanly. Run after the global cursor is saved."""
    for repo in sorted(set(previous) - incomplete_repos):
        storage.delete_cursor(f"{_REPO_RETRY_CURSOR_PREFIX}{repo}")


@dataclass(frozen=True)
class Orchestrator:
    github_reader: GitHubReader
    github_writer: GitHubWriter
    discord_reader: DiscordReader
    discord_writer: DiscordWriter
    storage: Storage
    config: BotConfig

    def run_once(self) -> None:
        logger = logging.getLogger("Orchestrator")
        with SyncSession() as sync:
            try:
                self._run_once_body(logger, sync)
            except Exception as exc:
                sync.log_failed(str(exc))
                raise

    def _run_once_body(self, logger: logging.Logger, sync: SyncSession) -> None:
        assert_sync_safe(self.config)
        self.storage.init_schema()
        routes = apply_stored_channel_routes(self.config, self.storage)
        if routes:
            logger.info("Applied Discord repo channel routes", extra={"count": len(routes)})

        period_end = datetime.now(timezone.utc)
        period_start = period_end - timedelta(days=self.config.runtime.activity_period_days)

        identity_mappings = _resolve_identity_mappings(self.storage, self.config.identity_mappings)

        inflight_key: str | None = None
        sync_uuid = uuid.uuid4().hex
        acquire_fn = getattr(self.storage, "acquire_inflight_watermark", None)
        renew_fn = getattr(self.storage, "renew_inflight_watermark", None)
        set_cursor_fn = getattr(self.storage, "set_cursor", None)
        delete_cursor_fn = getattr(self.storage, "delete_cursor", None)
        list_cursors_fn = getattr(self.storage, "list_cursors", None)
        retry_from_snapshot: dict[str, datetime] | None = None
        now_epoch = int(time.time())
        stale_before_epoch = now_epoch - (6 * 3600)

        if callable(acquire_fn):
            inflight_key = f"github:inflight:{now_epoch}:{sync_uuid}"
            prior_cursor, retry_from_snapshot = acquire_fn(
                inflight_key,
                period_start,
                stale_before_epoch=stale_before_epoch,
            )
        else:
            prior_cursor = self.storage.get_cursor("github") or period_start
            retry_from_snapshot = _load_repo_retry_cursors(self.storage, period_start)
            if callable(set_cursor_fn) and callable(delete_cursor_fn):
                if callable(list_cursors_fn):
                    try:
                        for existing_src in list(list_cursors_fn("github:inflight:")):
                            parts = existing_src.split(":")
                            if len(parts) >= 3 and parts[2].isdigit():
                                if int(parts[2]) < stale_before_epoch:
                                    delete_cursor_fn(existing_src)
                    except Exception:  # noqa: BLE001
                        logger.debug("Failed to reclaim stale in-flight watermarks", exc_info=True)
                inflight_key = f"github:inflight:{now_epoch}:{sync_uuid}"
                watermark = min([prior_cursor, *retry_from_snapshot.values()])
                set_cursor_fn(inflight_key, watermark)

        def _ensure_inflight_lease() -> None:
            nonlocal inflight_key
            if inflight_key is None or not callable(renew_fn):
                return
            next_key = f"github:inflight:{int(time.time())}:{sync_uuid}"
            if not renew_fn(inflight_key, next_key):
                raise RuntimeError(
                    f"In-flight sync watermark {inflight_key} expired or was reclaimed; aborting"
                )
            inflight_key = next_key

        commit_fn = getattr(self.storage, "commit_sync_cursors", None)

        def _commit_sync_cursors(
            *,
            github_cursor: datetime | None,
            expected_prior_github: datetime | None,
            save_retry_cursors: dict[str, datetime],
            clear_retry_repos: list[str],
        ) -> bool:
            if not callable(commit_fn):
                return False
            if not commit_fn(
                inflight_key=inflight_key,
                github_cursor=github_cursor,
                expected_prior_github=expected_prior_github,
                save_retry_cursors=save_retry_cursors,
                clear_retry_repos=clear_retry_repos,
            ):
                raise RuntimeError(
                    f"In-flight sync watermark {inflight_key} expired or was reclaimed; aborting cursor commit"
                )
            return True

        try:
            self._run_once_with_cursor(
                logger,
                sync,
                period_start,
                period_end,
                identity_mappings,
                prior_cursor,
                retry_from_override=retry_from_snapshot,
                lease_check=_ensure_inflight_lease,
                commit_cursors_fn=_commit_sync_cursors,
            )
        finally:
            if inflight_key is not None and callable(delete_cursor_fn):
                try:
                    delete_cursor_fn(inflight_key)
                except Exception:  # noqa: BLE001
                    logger.debug("Failed to clear in-flight sync watermark", exc_info=True)

    def _run_once_with_cursor(
        self,
        logger: logging.Logger,
        sync: SyncSession,
        period_start: datetime,
        period_end: datetime,
        identity_mappings: Any,
        prior_cursor: datetime,
        *,
        retry_from_override: dict[str, datetime] | None = None,
        lease_check: Any = None,
        commit_cursors_fn: Any = None,
    ) -> None:
        peek_repos = getattr(self.github_reader, "peek_repos_for_sync", None)
        repos_total = peek_repos() if callable(peek_repos) else 0
        sync.log_started(prior_cursor, repos_total)

        # Repos whose previous ingestion was incomplete are re-read from where they stopped.
        retry_from = (
            retry_from_override
            if retry_from_override is not None
            else _load_repo_retry_cursors(self.storage, period_start)
        )
        if retry_from:
            logger.info(
                "Retrying incompletely ingested repositories",
                extra={"repos": sorted(retry_from)},
            )
            contributions = list(
                self.github_reader.list_contributions(prior_cursor, repo_since=retry_from)
            )
        else:
            contributions = list(self.github_reader.list_contributions(prior_cursor))
        incomplete_repos = frozenset(
            getattr(self.github_reader, "sync_incomplete_repos", None) or ()
        )
        repo_listing_incomplete = bool(
            getattr(self.github_reader, "sync_repo_listing_incomplete", False)
        )
        retry_supported = _retry_cursors_supported(self.storage)
        stored = self.storage.record_contributions(contributions)
        # Compute the new cursor position but do not persist it yet.
        # The cursor is saved after notifications complete so that a
        # mid-sync crash does not permanently skip unsent notifications.
        cursor_after = prior_cursor
        if contributions:
            new_cursor = max(event.created_at for event in contributions)
            if new_cursor > prior_cursor:
                cursor_after = new_cursor
        # Hold the global cursor (never older than the activity window) when a repo was not
        # fully read and cannot be retried on its own: storage has no restart points, or the
        # repo listing itself was cut short so the missing repos are unknown.
        if (incomplete_repos and not retry_supported) or repo_listing_incomplete:
            cursor_after = max(prior_cursor, period_start)
            logger.warning(
                "GitHub ingestion incomplete; holding the sync cursor so it is read again",
                extra={
                    "repo_listing_incomplete": repo_listing_incomplete,
                    "repos": sorted(incomplete_repos),
                },
            )
        logger.info("Stored GitHub contributions", extra={"count": stored})

        policy = MutationPolicy(
            mode=self.config.runtime.mode,
            github_write_allowed=self.config.github.permissions.write,
            discord_write_allowed=self.config.discord.permissions.write,
        )

        # Send verified-only notifications for new events before unrelated role/open-item scans.
        if callable(lease_check):
            lease_check()
        notification_config = getattr(self.config.discord, "notifications", None)
        if notification_config and notification_config.enabled:
            pr_open_channels = getattr(self.config.discord, "pr_open_channels", None) or {}
            invite_url = getattr(self.config.discord, "invite_url", None)
            _send_notifications_for_new_events(
                contributions,
                self.storage,
                self.discord_writer,
                policy,
                notification_config,
                self.config.github.org,
                pr_open_channels,
                github_writer=self.github_writer,
                github_reader=self.github_reader,
                invite_url=invite_url,
            )

        recent = self.storage.list_contributions(period_start)
        enable_discord_role_updates = getattr(self.config.runtime, "enable_discord_role_updates", True)

        member_roles = self.discord_reader.list_member_roles()
        member_roles_available = member_roles is not None
        if not member_roles_available:
            logger.warning(
                "Discord member role listing failed (rate limit or API error); "
                "skipping role-dependent operations to prevent false grants",
                extra={"guild_id": self.config.discord.guild_id},
            )
            member_roles = {}

        ooo_rows: list[dict] = []
        ooo_lookup_failed = False
        list_ooo = getattr(self.storage, "list_active_ooo_contributors", None)
        if callable(list_ooo):
            try:
                ooo_rows = list(list_ooo(now=datetime.now(timezone.utc)))
            except Exception:
                ooo_lookup_failed = True
                logger.warning(
                    "Failed to load active OOO contributors",
                    exc_info=True,
                )
        else:
            ooo_lookup_failed = True

        refreshed_identity_mappings, identity_lookup_failed = (
            _resolve_identity_mappings_with_status(
                self.storage, self.config.identity_mappings
            )
        )
        if identity_lookup_failed:
            logger.warning("Failed to load verified identity mappings")
        else:
            identity_mappings = refreshed_identity_mappings
        role_to_github = build_role_to_github_map(identity_mappings, member_roles)

        ooo_github_users: set[str] = set()
        discord_to_github: dict[str, set[str]] = {}
        github_to_discord: dict[str, set[str]] = {}
        for m in identity_mappings:
            if m.discord_user_id and isinstance(m.github_user, str) and m.github_user.strip():
                did = str(m.discord_user_id)
                gh = m.github_user.strip()
                discord_to_github.setdefault(did, set()).add(gh)
                github_to_discord.setdefault(gh.lower(), set()).add(did)
        for row in ooo_rows:
            did = str(row.get("discord_user_id") or "")
            gh_user = row.get("github_user")
            if isinstance(gh_user, str) and gh_user.strip():
                clean_gh = gh_user.strip()
                owners = github_to_discord.get(clean_gh.lower())
                # Keep stored login unless current mappings assign it only to other Discord users.
                if not owners or (did and did in owners):
                    ooo_github_users.add(clean_gh)
            ooo_github_users.update(discord_to_github.get(did, ()))

        workload_aware = bool(
            getattr(self.config.assignments, "workload_aware_review_routing", False)
        )
        respect_ooo_for_issues = getattr(self.config.assignments, "respect_ooo_for_issues", False)
        workload_aware_issues = getattr(
            self.config.assignments, "workload_aware_issue_assignment", False
        )
        if workload_aware_issues:
            issues, issue_listing_incomplete = _issue_workload_snapshot(self.github_reader)
        else:
            issues = list(self.github_reader.list_open_issues())
            issue_listing_incomplete = False
        assignment = RoleBasedAssignmentStrategy(
            respect_ooo_for_issues=respect_ooo_for_issues,
            role_to_github_users=role_to_github,
            issue_roles=self.config.assignments.issue_assignees,
            review_roles=self.config.assignments.review_roles,
            ooo_github_users=ooo_github_users,
            workload_aware=workload_aware,
            workload_aware_issue_assignment=workload_aware_issues,
            issue_listing_incomplete=issue_listing_incomplete,
        )

        with_status = getattr(self.github_reader, "list_open_pull_requests_with_status", None)
        if callable(with_status):
            res = with_status()
            if isinstance(res, tuple) and len(res) >= 2 and isinstance(res[1], bool):
                prs, pr_listing_incomplete = list(res[0]), res[1]
            else:
                prs = list(self.github_reader.list_open_pull_requests())
                pr_listing_incomplete = True
        else:
            prs = list(self.github_reader.list_open_pull_requests())
            pr_listing_incomplete = True
        availability_errors = []
        if ooo_lookup_failed:
            availability_errors.append("ooo_lookup_failed")
        if identity_lookup_failed:
            availability_errors.append("identity_lookup_failed")
        issue_errors = (
            availability_errors
            if respect_ooo_for_issues and self.config.assignments.issue_assignees
            else []
        )
        suppression_reasons = availability_errors.copy() if workload_aware else []
        if workload_aware and pr_listing_incomplete:
            suppression_reasons.append("pr_listing_incomplete")
        for kind, reasons in (("issue", issue_errors), ("review", suppression_reasons)):
            if not reasons:
                continue
            logger.warning(
                "Suppressing %s planning: %s", kind, ", ".join(reasons), extra={"reasons": reasons}
            )
            append_audit = getattr(self.storage, "append_audit_event", None)
            if callable(append_audit):
                try:
                    append_audit(
                        {
                            "actor_type": "system",
                            "actor_id": "orchestrator",
                            "event_type": f"{kind}_planning_suppressed",
                            "context": {"org": self.config.github.org, "reasons": reasons},
                        }
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to append %s_planning_suppressed audit event",
                        kind,
                        exc_info=True,
                        extra={"error": str(exc), "reasons": reasons},
                    )
        issue_plans = [] if issue_errors else assignment.plan_issue_assignments(issues, [])
        if workload_aware_issues and self.config.assignments.issue_assignees and not issue_errors:
            context = {
                "org": self.config.github.org,
                "selection_strategy": (
                    "round_robin" if issue_listing_incomplete else "workload_aware"
                ),
                "planned_count": len(issue_plans),
            }
            if issue_listing_incomplete:
                context["fallback_reason"] = "issue_listing_incomplete"
                logger.warning(
                    "Issue workload snapshot incomplete; using eligible round-robin assignment",
                    extra=context,
                )
            append_audit = getattr(self.storage, "append_audit_event", None)
            if callable(append_audit):
                try:
                    append_audit(
                        {
                            "actor_type": "system",
                            "actor_id": "orchestrator",
                            "event_type": "issue_assignment_planning",
                            "context": context,
                        }
                    )
                except Exception:
                    logger.warning("Failed to audit issue assignment planning", exc_info=True)
        review_plans = (
            []
            if suppression_reasons
            else assignment.plan_review_requests(prs, [])
        )

        if notification_config and notification_config.enabled:
            try:
                refresh_pr_channel_timelines(
                    contributions=contributions,
                    open_prs=prs,
                    storage=self.storage,
                    github_reader=self.github_reader,
                    discord_writer=self.discord_writer,
                    policy=policy,
                    config=notification_config,
                    github_org=self.config.github.org,
                )
            except Exception as exc:
                logger.warning(
                    "PR timeline refresh failed (non-blocking)",
                    exc_info=True,
                    extra={"error": str(exc)},
                )
            # CodeRabbit reminders: one reminder per PR for verified contributors (opt-in, non-blocking)
            if getattr(notification_config, "coderabbit_reminders", False):
                try:
                    run_coderabbit_reminders(
                        self.github_reader,
                        self.storage,
                        self.discord_writer,
                        policy,
                        notification_config,
                        self.config.github.org,
                    )
                except Exception as exc:
                    logger.warning(
                        "CodeRabbit reminders failed (non-blocking)",
                        exc_info=True,
                        extra={"error": str(exc)},
                    )
            # Issue inactivity check-ins and escalation: 7d reminder, 14d escalation (opt-in, non-blocking)
            if getattr(notification_config, "issue_inactivity_reminders", False):
                try:
                    mentor_gh_users = set()
                    assignments_cfg = getattr(self.config, "assignments", None)
                    if assignments_cfg:
                        for m_role in (getattr(assignments_cfg, "issue_assignees", []) or []):
                            mentor_gh_users.update(role_to_github.get(m_role, []))
                    run_issue_inactivity_lifecycle(
                        github_reader=self.github_reader,
                        github_writer=self.github_writer,
                        discord_writer=self.discord_writer,
                        storage=self.storage,
                        policy=policy,
                        config=notification_config,
                        github_org=self.config.github.org,
                        open_issues=issues,
                        open_issues_incomplete=issue_listing_incomplete,
                        mentor_github_users=mentor_gh_users,
                    )
                except Exception as exc:
                    logger.warning(
                        "Issue inactivity lifecycle check failed (non-blocking)",
                        exc_info=True,
                        extra={"error": str(exc)},
                    )

        # Persist the GitHub cursor now that notifications have been dispatched.
        # In dry-run/observer mode, leave cursors untouched so events are still
        # eligible when switching to active mode. In active mode, if the sync
        # crashed during notifications above, the cursor stays at prior_cursor
        # and the next run will re-fetch and re-notify those events.
        if policy.mode in {RunMode.DRY_RUN, RunMode.OBSERVER}:
            cursor_after = prior_cursor
            logger.info(
                "Skipping GitHub cursor advancement in non-active mode",
                extra={"mode": policy.mode.value, "prior_cursor": prior_cursor.isoformat()},
            )
        else:
            committed = False
            if callable(commit_cursors_fn):
                save_map: dict[str, datetime] = {}
                clear_list: list[str] = []
                if retry_supported:
                    for repo in sorted(incomplete_repos):
                        restart = min(retry_from.get(repo, prior_cursor), prior_cursor)
                        if restart < period_start:
                            restart = period_start
                        save_map[repo] = restart
                    if not repo_listing_incomplete:
                        clear_list = [r for r in retry_from if r not in incomplete_repos]
                committed = bool(
                    commit_cursors_fn(
                        github_cursor=cursor_after if cursor_after > prior_cursor else None,
                        expected_prior_github=prior_cursor,
                        save_retry_cursors=save_map,
                        clear_retry_repos=clear_list,
                    )
                )
            if not committed:
                if callable(lease_check):
                    lease_check()
                if retry_supported:
                    _save_repo_retry_cursors(
                        self.storage,
                        incomplete_repos,
                        retry_from,
                        prior_cursor,
                        period_start,
                        logger,
                    )
                if cursor_after > prior_cursor:
                    self.storage.set_cursor("github", cursor_after)
                # A cut-short repo listing hides which repos were read, so keep every restart point.
                if retry_supported and not repo_listing_incomplete:
                    _clear_repo_retry_cursors(self.storage, incomplete_repos, retry_from)

        if not issues and not prs and not contributions:
            logging.getLogger("Planning").info(
                "No issues, PRs, or contributions \u2192 no plans"
            )

        if policy.mode in {RunMode.DRY_RUN, RunMode.OBSERVER}:
            # Generate audit reports before any mutations are attempted.
            try:
                merge_role_rules = getattr(self.config, "merge_role_rules", None)
                repo_contributor_roles = getattr(self.config, "repo_contributor_roles", None)
                if member_roles_available:
                    discord_plans = plan_discord_roles(
                        member_roles,
                        [],
                        identity_mappings,
                        [],
                        storage=self.storage,
                        period_start=period_start,
                        period_end=period_end,
                        merge_role_rules=merge_role_rules,
                        repo_contributor_roles=repo_contributor_roles,
                    )
                else:
                    discord_plans = []
                    logger.info(
                        "Skipping Discord role planning; member data unavailable"
                    )
                github_plans = _to_github_assignment_plans(issue_plans, review_plans)
                # Pass difficulty_weights if available (optional parameter, backward compatible)
                list_summaries = getattr(self.storage, "list_contribution_summaries", None)
                if callable(list_summaries):
                    contribution_summaries = list_summaries(period_start, period_end)
                else:
                    contribution_summaries = []
                repo_count = getattr(self.github_reader, "_last_repo_count", None)
                json_path, _md_path = write_reports(
                    discord_plans,
                    github_plans,
                    self.config,
                    repo_count=repo_count,
                    contribution_summaries=contribution_summaries,
                    review_suppression_reasons=suppression_reasons or None,
                )
                logger.info(
                    "Audit reports written to %s",
                    str(json_path.parent),
                )
                # Read-only activity feed (mentor visibility): PR/issue events per repo
                events_in_period = [
                    e for e in recent
                    if period_start <= e.created_at <= period_end
                ]
                _activity_path, activity_md = write_activity_report(
                    events_in_period, period_start, period_end, self.config
                )
                append_audit = getattr(self.storage, "append_audit_event", None)
                if callable(append_audit):
                    append_audit({
                        "actor_type": "system",
                        "actor_id": "",
                        "event_type": "report_generated",
                        "context": {
                            "org": self.config.github.org,
                            "mode": policy.mode.value,
                            "report_dir": str(_activity_path.parent),
                        },
                    })
            except Exception as exc:
                logger.exception(
                    "Failed to generate run reports",
                    extra={"error": str(exc)},
                )
                raise

        if policy.allow_discord_mutations:
            activity_channel_id = (
                getattr(self.config.discord, "activity_channel_id", None) or ""
            ).strip()
            if activity_channel_id:
                try:
                    events_in_period = [
                        e for e in recent
                        if period_start <= e.created_at <= period_end
                    ]
                    activity_md = build_activity_feed_markdown(
                        events_in_period, period_start, period_end, self.config.github.org
                    )
                    if activity_md:
                        send_msg = getattr(self.discord_writer, "send_message", None)
                        if callable(send_msg):
                            summary = (
                                activity_md[:1900]
                                + ("..." if len(activity_md) > 1900 else "")
                            )
                            send_msg(activity_channel_id, summary)
                except Exception as exc:
                    logger.warning(
                        "Activity feed post failed (non-blocking)",
                        exc_info=True,
                        extra={"error": str(exc)},
                    )

        apply_github_plans(self.github_writer, issue_plans, review_plans, policy, self.config.github.org)
        merge_role_rules = getattr(self.config, "merge_role_rules", None)
        repo_contributor_roles = getattr(self.config, "repo_contributor_roles", None)
        if enable_discord_role_updates and member_roles_available:
            apply_discord_roles(
                self.discord_writer,
                member_roles,
                [],
                identity_mappings,
                [],
                policy,
                storage=self.storage,
                period_start=period_start,
                period_end=period_end,
                merge_role_rules=merge_role_rules,
                repo_contributor_roles=repo_contributor_roles,
            )
        elif not member_roles_available:
            logger.info("Skipping Discord role updates; member data unavailable")
        else:
            logger.info("Discord role updates disabled by config (enable_discord_role_updates: false)")
        
        snapshot_config = getattr(self.config, "snapshots", None)
        if snapshot_config is not None and snapshot_config.enabled:
            logger.warning(
                "snapshots.enabled is set but GitHub snapshot publishing was removed; ignoring",
                extra={"repo_path": snapshot_config.repo_path},
            )

        # Weekly maintainer digest (opt-in; once per ISO week; ≠ activity_channel_id)
        try:
            digest_cfg = getattr(self.config.discord, "digest", None)
            if digest_cfg is not None:
                maybe_post_weekly_digest(
                    storage=self.storage,
                    discord_writer=self.discord_writer,
                    policy=policy,
                    org=self.config.github.org,
                    digest_config=digest_cfg,
                    guild_id=self.config.discord.guild_id,
                )
        except Exception as digest_exc:
            logger.warning(
                "Weekly digest failed (non-blocking)",
                exc_info=True,
                extra={"error": str(digest_exc)},
            )

        repos_processed = int(getattr(self.github_reader, "sync_repos_processed", repos_total))
        requests_total = int(getattr(self.github_reader, "sync_request_count", 0))
        sync.log_event_summary(contributions)
        sync.log_completed(
            cursor_after,
            repos_processed=repos_processed,
            events_fetched=len(contributions),
            requests_total=requests_total,
        )

    def close(self) -> None:
        for adapter in {self.github_reader, self.github_writer, self.discord_reader, self.discord_writer}:
            close = getattr(adapter, "close", None)
            if callable(close):
                close()


def _notification_event_sort_key(event: ContributionEvent) -> tuple[datetime, bool]:
    """Sort key so Discord notifications go out in chronological order.

    Ingestion often yields GitHub API order (newest-first within a repo). Sorting
    only affects the notification pass — storage/cursor still use the original list.

    Equal timestamps keep ingestion order (stable sort) so timeline pairs like
    unassign→assign at the same second are not reordered by event_type.
    """
    # An issue closed and reopened at the same second must end in its current GitHub state.
    matches_current_state = (event.event_type, event.payload.get("state")) in {
        ("issue_closed", "closed"),
        ("issue_reopened", "open"),
    }
    return event.created_at, matches_current_state


def _send_notifications_for_new_events(
    contributions: list[ContributionEvent],
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: Any,
    github_org: str,
    pr_open_channels: dict[str, str] | None = None,
    *,
    github_writer: Any = None,
    github_reader: Any = None,
    invite_url: str | None = None,
) -> None:
    """Send Discord notifications for notification-worthy events (verified users only)."""
    logger = logging.getLogger("Notifications")
    sent_count = 0
    pr_reviewed_count = 0
    channels = pr_open_channels or {}
    # Copy + sort so batch syncs post older events first (e.g. PR #41 before #42).
    ordered_events = sorted(contributions, key=_notification_event_sort_key)
    for event in ordered_events:
        if event.event_type == "pr_opened":
            if send_pr_opened_channel_notification(
                event,
                storage,
                discord_writer,
                policy,
                config,
                channels,
                github_org,
                github_reader=github_reader,
            ):
                sent_count += 1
            if github_writer is not None and send_pr_opened_github_link_comment(
                event,
                storage,
                github_writer,
                policy,
                config,
                github_org,
                invite_url,
            ):
                sent_count += 1
            continue
        if event.event_type == "issue_opened":
            if send_issue_opened_channel_notification(
                event, storage, discord_writer, policy, config, channels, github_org
            ):
                sent_count += 1
            if github_writer is not None and send_issue_opened_github_link_comment(
                event,
                storage,
                github_writer,
                policy,
                config,
                github_org,
                invite_url,
            ):
                sent_count += 1
            continue
        if event.event_type in {
            "issue_assigned",
            "issue_unassigned",
            "issue_closed",
            "pr_reviewed",
            "pr_review_requested",
            "pr_merged",
            "pr_closed",
            "issue_reopened",
            "pr_reopened",
        }:
            if event.event_type == "pr_reviewed":
                pr_reviewed_count += 1
                logger.info(
                    "Processing pr_reviewed event for notification",
                    extra={
                        "reviewer": event.github_user,
                        "repo": event.repo,
                        "pr_number": event.payload.get("pr_number"),
                        "review_id": event.payload.get("review_id"),
                        "state": event.payload.get("state"),
                        "pr_author": event.payload.get("pr_author"),
                    },
                )
            if event.event_type in {"pr_merged", "pr_closed", "pr_reopened"} and not timeline_enabled(config):
                try:
                    if update_pr_channel_announcement_for_event(
                        event, storage, discord_writer, policy, config, github_org
                    ):
                        sent_count += 1
                except Exception as exc:
                    logger.warning(
                        "PR channel lifecycle update failed (non-blocking)",
                        exc_info=True,
                        extra={
                            "error": str(exc),
                            "event_type": event.event_type,
                            "repo": event.repo,
                            "pr_number": event.payload.get("pr_number"),
                        },
                    )
            if event.event_type in {
                "issue_assigned",
                "issue_unassigned",
                "issue_closed",
                "issue_reopened",
            }:
                try:
                    if update_issue_channel_announcement_for_event(
                        event, storage, discord_writer, policy, config, github_org
                    ):
                        sent_count += 1
                except Exception as exc:
                    logger.warning(
                        "Issue channel lifecycle update failed (non-blocking)",
                        exc_info=True,
                        extra={
                            "error": str(exc),
                            "event_type": event.event_type,
                            "repo": event.repo,
                            "issue_number": event.payload.get("issue_number"),
                        },
                    )
            if event.event_type in {"issue_closed", "issue_unassigned"}:
                # Channel announcement only (no DM for close / unassign today).
                continue
            if send_notification_for_event(event, storage, discord_writer, policy, config, github_org):
                sent_count += 1
    if sent_count > 0:
        logger.info("Sent GitHub notifications", extra={"count": sent_count, "pr_reviewed_events": pr_reviewed_count})
    elif pr_reviewed_count > 0:
        logger.warning(
            "Found pr_reviewed events but no notifications were sent",
            extra={"pr_reviewed_count": pr_reviewed_count},
        )


def build_role_to_github_map(
    identity_mappings: Iterable[IdentityMapping],
    member_roles: dict[str, list[str]],
) -> dict[str, list[str]]:
    role_to_github: dict[str, list[str]] = defaultdict(list)
    for mapping in identity_mappings:
        roles = member_roles.get(mapping.discord_user_id, [])
        for role in roles:
            role_to_github[role].append(mapping.github_user)
    return role_to_github


def _resolve_identity_mappings_with_status(
    storage: Storage,
    config_identity_mappings: Iterable[IdentityMapping],
) -> tuple[list[IdentityMapping], bool]:
    """Resolve identity mappings and report whether verified-identity storage read failed."""
    getter = getattr(storage, "list_verified_identity_mappings", None)
    if callable(getter):
        try:
            verified = list(getter())
        except Exception:  # noqa: BLE001
            logging.getLogger("Orchestrator").warning(
                "Failed to read verified identity mappings from storage",
                exc_info=True,
            )
            return list(config_identity_mappings), True
        if verified:
            return verified, False
    return list(config_identity_mappings), False


def _resolve_identity_mappings(
    storage: Storage,
    config_identity_mappings: Iterable[IdentityMapping],
) -> list[IdentityMapping]:
    """Prefer verified identity mappings from storage when available.

    This keeps legacy config-based mappings working, while enabling Phase-1
    verification-based linking without requiring config edits.
    """
    mappings, _failed = _resolve_identity_mappings_with_status(storage, config_identity_mappings)
    return mappings


def apply_github_plans(
    github_writer: GitHubWriter,
    issue_plans,
    review_plans,
    policy: MutationPolicy,
    github_org: str,
) -> None:
    logger = logging.getLogger("GitHubMutations")
    if not policy.allow_github_mutations:
        logger.info("GitHub mutations disabled", extra={"mode": policy.mode.value})
        return
    for plan in issue_plans:
        # plan.repo is just the repo name, owner comes from config
        github_writer.assign_issue(github_org, plan.repo, plan.issue_number, plan.assignee)
    for plan in review_plans:
        github_writer.request_review(plan.repo, plan.pr_number, plan.reviewer)


def apply_discord_roles(
    discord_writer: DiscordWriter,
    member_roles: dict[str, list[str]],
    scores,
    identity_mappings: Iterable[IdentityMapping],
    role_mappings: Iterable[RoleMappingConfig],
    policy: MutationPolicy,
    storage: Storage | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    merge_role_rules: MergeRoleRulesConfig | None = None,
    repo_contributor_roles: dict[str, str] | None = None,
) -> None:
    logger = logging.getLogger("DiscordMutations")
    if not policy.allow_discord_mutations:
        logger.info("Discord mutations disabled", extra={"mode": policy.mode.value})
        return

    from ghdcbot.engine.planning import count_merged_prs_per_user, repos_with_merged_pr_per_user

    score_lookup = {score.github_user: score.points for score in scores}
    role_thresholds = sorted(role_mappings, key=lambda r: r.min_score)
    managed_roles_lower = {mapping.discord_role.strip().lower() for mapping in role_thresholds}

    # Get merge-based role counts if enabled
    merged_pr_counts: dict[str, int] = {}
    if (
        merge_role_rules
        and merge_role_rules.enabled
        and merge_role_rules.rules
        and storage is not None
        and period_start is not None
        and period_end is not None
    ):
        merged_pr_counts = count_merged_prs_per_user(
            storage, identity_mappings, period_start, period_end
        )

    # Get repos-with-merged-PR per user if repo-contributor roles are enabled
    repos_per_user: dict[str, set[str]] = {}
    if repo_contributor_roles and storage is not None:
        repos_per_user = repos_with_merged_pr_per_user(storage, identity_mappings)

    for mapping in identity_mappings:
        current_roles = list(member_roles.get(mapping.discord_user_id, []))
        current_roles_lower = {role.strip().lower() for role in current_roles}
        points = score_lookup.get(mapping.github_user, 0)
        
        # Score-based desired roles
        score_desired = {
            mapping_cfg.discord_role
            for mapping_cfg in role_thresholds
            if points >= mapping_cfg.min_score
        }
        
        # Merge-based desired roles (if enabled) - only highest eligible role
        merge_desired: set[str] = set()
        if (
            merge_role_rules
            and merge_role_rules.enabled
            and merge_role_rules.rules
        ):
            merged_count = merged_pr_counts.get(mapping.github_user, 0)
            # Find highest eligible role (deterministic: last in sorted rules)
            eligible_merge_roles = [
                rule.discord_role
                for rule in merge_role_rules.rules
                if merged_count >= rule.min_merged_prs
            ]
            # Highest eligible role is the last one (rules sorted by threshold ascending)
            merge_desired = {eligible_merge_roles[-1]} if eligible_merge_roles else set()

        # Repo-contributor desired roles (if enabled)
        repo_contributor_desired, _ = matching_repo_contributor_roles(
            repos_per_user.get(mapping.github_user, set()),
            repo_contributor_roles,
        )
        
        # Final desired roles = score | merge | repo-contributor
        desired_by_lower: dict[str, str] = {}
        for role in sorted(score_desired | merge_desired | repo_contributor_desired):
            desired_by_lower.setdefault(role.strip().lower(), role)
        repo_contributor_lower = {role.strip().lower() for role in repo_contributor_desired}
        
        # Track newly added roles for congratulatory messages (case-insensitive check)
        newly_added_roles = sorted(
            role for key, role in desired_by_lower.items() if key not in current_roles_lower
        )
        if newly_added_roles and repo_contributor_lower:
            for r in newly_added_roles:
                if r.strip().lower() in repo_contributor_lower:
                    logger.info(
                        "Repo-contributor role to add",
                        extra={
                            "discord_user_id": mapping.discord_user_id,
                            "github_user": mapping.github_user,
                            "role": r,
                        },
                    )
                    break
        for role in newly_added_roles:
            added = discord_writer.add_role(mapping.discord_user_id, role)
            if added is False:
                continue
            # Send congratulatory message for newly assigned roles
            _send_role_congratulation(
                discord_writer=discord_writer,
                discord_user_id=mapping.discord_user_id,
                role_name=role,
                policy=policy,
            )
        # Remove roles only when score-based says so; never remove merge-based or repo-contributor roles
        roles_to_remove = sorted(
            {
                role
                for role in current_roles
                if role.strip().lower() in managed_roles_lower
                and role.strip().lower() not in desired_by_lower
            }
        )
        for role in roles_to_remove:
            discord_writer.remove_role(mapping.discord_user_id, role)


def _send_role_congratulation(
    discord_writer: DiscordWriter,
    discord_user_id: str,
    role_name: str,
    policy: MutationPolicy,
) -> None:
    """Send a congratulatory DM to a user when they receive a new role.
    
    Only sends if mutations are allowed (active mode) and DM sending is available.
    Fails gracefully if DM cannot be sent (privacy settings, etc.).
    """
    logger = logging.getLogger("DiscordMutations")
    
    # Only send in active mode (mutations allowed)
    if not policy.allow_discord_mutations:
        return
    
    # Check if discord_writer supports DM sending
    send_dm = getattr(discord_writer, "send_dm", None)
    if not callable(send_dm):
        # DM sending not available (e.g., using DiscordPlanWriter)
        return
    
    # Build congratulatory message (generic, works for any role source)
    message = (
        f"🎉 Congratulations!\n\n"
        f"Hi <@{discord_user_id}>,\n\n"
        f"You have earned the **{role_name}** role in the server.\n\n"
        f"Thank you for your contribution — keep building 🚀"
    )
    
    # Send DM (fails gracefully if user has DMs disabled)
    success = send_dm(discord_user_id, message)
    if success:
        logger.info(
            "Sent congratulation message for role",
            extra={"discord_user_id": discord_user_id, "role": role_name},
        )
    else:
        logger.warning(
            "Failed to send congratulation message (user may have DMs disabled)",
            extra={"discord_user_id": discord_user_id, "role": role_name},
        )


def _issue_workload_snapshot(reader: GitHubReader) -> tuple[list[dict], bool]:
    """Load issues once, treating readers without completeness support conservatively."""
    issues: list[dict] = []
    try:
        with_status = getattr(reader, "list_open_issues_with_status", None)
        if callable(with_status):
            result = with_status()
            if isinstance(result, tuple) and len(result) >= 2 and isinstance(result[1], bool):
                issues.extend(result[0])
                return issues, result[1]
        # Older adapters can still supply issues for the existing round-robin strategy.
        issues.extend(reader.list_open_issues())
    except Exception:
        logging.getLogger("Orchestrator").warning(
            "Failed to load complete issue workload snapshot", exc_info=True
        )
    return issues, True


def _to_github_assignment_plans(issue_plans, review_plans) -> list[GitHubAssignmentPlan]:
    plans: list[GitHubAssignmentPlan] = []
    for plan in issue_plans:
        issue_source: dict[str, object] = {"origin": "assignment_strategy"}
        if plan.active_issue_load is not None:
            issue_source.update(
                {
                    "selection_strategy": plan.selection_strategy,
                    "load_metric": "open_issue_assignees_plus_run_plans",
                    "active_issue_load": plan.active_issue_load,
                }
            )
        if plan.fallback_reason:
            issue_source.update(
                {
                    "selection_strategy": plan.selection_strategy,
                    "fallback_reason": plan.fallback_reason,
                }
            )
        plans.append(
            GitHubAssignmentPlan(
                repo=plan.repo,
                target_number=plan.issue_number,
                target_type="issue",
                assignee=plan.assignee,
                action="assign",
                reason=(
                    "Workload-aware role-based issue assignment"
                    if plan.selection_strategy == "workload_aware"
                    else "Role-based issue assignment"
                ),
                source=issue_source,
            )
        )
    for plan in review_plans:
        source: dict[str, object] = {"origin": "assignment_strategy"}
        if plan.selection_strategy == "workload_aware":
            source.update(
                {
                    "selection_strategy": plan.selection_strategy,
                    "load_metric": "open_pr_requested_reviewers_plus_run_plans",
                    "active_review_load": plan.active_review_load,
                    "excluded_ooo_count": plan.excluded_ooo_count,
                }
            )
        plans.append(
            GitHubAssignmentPlan(
                repo=plan.repo,
                target_number=plan.pr_number,
                target_type="pull_request",
                assignee=plan.reviewer,
                action="request_review",
                reason="Role-based review assignment",
                source=source,
            )
        )
    return plans
