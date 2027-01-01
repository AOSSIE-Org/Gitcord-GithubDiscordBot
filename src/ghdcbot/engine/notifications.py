"""Verified-only GitHub → Discord status notifications (anti-spam, mentor-first)."""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from ghdcbot.config.models import NotificationConfig
from ghdcbot.core.interfaces import DiscordWriter, Storage
from ghdcbot.core.modes import MutationPolicy
from ghdcbot.core.models import ContributionEvent
from ghdcbot.engine import pr_timeline as prt
from ghdcbot.engine.metrics import same_github_user

logger = logging.getLogger(__name__)


def send_notification_for_event(
    event: ContributionEvent,
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
) -> bool:
    """Send Discord notification for a GitHub event if user is verified and event type matches config.
    
    Returns True if notification was sent, False otherwise (unverified, disabled, dedupe, etc.).
    For pr_reviewed events, notifies the PR author (not the reviewer).
    """
    logger.debug(
        "Checking notification for event",
        extra={
            "event_type": event.event_type,
            "github_user": event.github_user,
            "repo": event.repo,
            "payload": event.payload,
        },
    )
    if not config.enabled:
        logger.debug("Notifications disabled in config")
        return False
    
    # Determine target GitHub user (who should receive the notification)
    target_github_user: str | None = None
    
    # Handle pr_reviewed events: check state to map to pr_approved/pr_changes_requested
    if event.event_type == "pr_reviewed":
        state = event.payload.get("state", "").upper()
        if state == "APPROVED":
            if not config.pr_review_result:
                return False
            event_type_key = "pr_approved"
            # Notify PR author, not reviewer
            target_github_user = event.payload.get("pr_author")
        elif state == "CHANGES_REQUESTED":
            if not config.pr_review_result:
                return False
            event_type_key = "pr_changes_requested"
            # Notify PR author, not reviewer
            target_github_user = event.payload.get("pr_author")
        elif state in ("COMMENT", "COMMENTED"):
            # Never DM for comment-only reviews (CodeRabbit rounds, inline chatter).
            # Signal stays on CHANGES_REQUESTED / APPROVED via pr_review_result.
            # Config flag is ignored so a remote gitcord.yaml cannot re-enable spam.
            logger.info(
                "Skipping comment-only review notification (DMs disabled for COMMENT)",
                extra={
                    "pr_number": event.payload.get("pr_number"),
                    "reviewer": event.github_user,
                    "pr_author": event.payload.get("pr_author"),
                    "repo": event.repo,
                },
            )
            return False
        else:
            # DISMISSED or other states - no notification
            logger.debug(
                "Skipping notification: PR review state is not supported",
                extra={
                    "state": state,
                    "pr_number": event.payload.get("pr_number"),
                    "reviewer": event.github_user,
                    "pr_author": event.payload.get("pr_author"),
                },
            )
            return False
    else:
        # Map event types to config flags
        event_config_map = {
            "issue_assigned": config.issue_assignment,
            "pr_review_requested": config.pr_review_requested,
            "pr_merged": config.pr_merged,
            "pr_closed": config.pr_closed,
            "issue_reopened": config.issue_reopened,
            "pr_reopened": config.pr_reopened,
        }
        event_type_key = event.event_type
        if not event_config_map.get(event_type_key, False):
            return False
        if event.event_type == "pr_closed":
            target_github_user = event.payload.get("pr_author") or event.github_user
        elif event.event_type == "issue_reopened":
            target_github_user = event.payload.get("assignee")
        elif event.event_type == "pr_reopened":
            target_github_user = event.payload.get("pr_author") or event.github_user
        else:
            target_github_user = event.github_user
    
    if not target_github_user:
        logger.warning(
            "Skipping notification: target GitHub user not found",
            extra={"event_type": event.event_type, "payload": event.payload, "event_github_user": event.github_user},
        )
        return False

    # Never DM someone about their own action. Author replies on their own PR
    # also appear as COMMENTED "reviews" in the GitHub API.
    actor = _notification_actor(event)
    if same_github_user(actor, target_github_user):
        logger.info(
            "Skipping notification for the recipient's own action",
            extra={
                "event_type": event.event_type,
                "actor": actor,
                "target_github_user": target_github_user,
                "repo": event.repo,
                "pr_number": event.payload.get("pr_number"),
                "issue_number": event.payload.get("issue_number"),
                "review_id": event.payload.get("review_id"),
                "review_state": event.payload.get("state"),
            },
        )
        return False

    # Resolve GitHub user to Discord user (verified only)
    discord_user_id = _resolve_github_to_discord(storage, target_github_user)
    if not discord_user_id:
        logger.warning(
            "Skipping notification: GitHub user not linked/verified in Gitcord (user must run /link and /verify-link in Discord)",
            extra={
                "github_user": target_github_user,
                "event_type": event.event_type,
                "repo": event.repo,
                "pr_number": event.payload.get("pr_number"),
                "issue_number": event.payload.get("issue_number"),
                "review_id": event.payload.get("review_id"),
                "review_state": event.payload.get("state"),
            },
        )
        return False
    
    # Deduplication: atomically claim the key so a concurrent /sync and scheduler
    # run_once cannot both send the same DM. Mirrors the pattern already used by
    # send_pr_opened_channel_notification / send_issue_opened_channel_notification.
    dedupe_key = _build_dedupe_key(event, target_github_user)
    # Backward compatibility: an assignment already sent under the old key scheme
    # counts as sent, so do not DM again.
    if _was_sent_with_old_key(storage, event, target_github_user):
        logger.info(
            "Skipping duplicate notification (already sent with old key)",
            extra={
                "event_type": event.event_type,
                "target_github_user": target_github_user,
                "pr_number": event.payload.get("pr_number"),
            },
        )
        return False

    # Build notification message
    message = _build_notification_message(event, event_type_key, github_org, target_github_user)
    if not message:
        return False

    # Dry-run/observer mode must not touch the dedupe table: return before
    # claiming, mirroring the PR-opened/issue-opened channel paths.
    if not policy.allow_discord_mutations:
        return False

    # Storages without reversible claim/release support keep the legacy
    # was -> send -> mark flow so a failed send stays retryable.
    atomic_claim = _supports_atomic_claim(storage)
    if atomic_claim:
        try:
            claimed = _claim_notification_sent(
                storage, dedupe_key, event, discord_user_id, config.channel_id, target_github_user
            )
        except Exception as exc:
            # A storage error before the claim must escape so the sync aborts
            # before committing its cursor. Returning False here would let
            # later events advance the cursor past this unsent notification,
            # and it would never be retried.
            logger.warning(
                "Failed to claim notification dedupe key",
                exc_info=True,
                extra={"error": str(exc), "dedupe_key": dedupe_key},
            )
            raise
        if not claimed:

            logger.info(
                "Skipping duplicate notification (already claimed)",
                extra={
                    "dedupe_key": dedupe_key,
                    "event_type": event.event_type,
                    "target_github_user": target_github_user,
                    "pr_number": event.payload.get("pr_number"),
                    "review_id": event.payload.get("review_id"),
                    "review_state": event.payload.get("state"),
                },
            )
            return False
    elif _was_notification_sent(storage, dedupe_key):
        logger.info(
            "Skipping duplicate notification",
            extra={
                "dedupe_key": dedupe_key,
                "event_type": event.event_type,
                "target_github_user": target_github_user,
                "pr_number": event.payload.get("pr_number"),
                "review_id": event.payload.get("review_id"),
                "review_state": event.payload.get("state"),
            },
        )
        return False

    # Send notification (DM or channel)
    sent = _send_discord_notification(
        discord_writer,
        discord_user_id,
        message,
        config.channel_id,
        policy,
    )

    if sent:
        if not atomic_claim:
            _mark_notification_sent(
                storage, dedupe_key, event, discord_user_id, config.channel_id, target_github_user
            )
        # Audit
        _audit_notification(storage, event, discord_user_id, config.channel_id, target_github_user)
        return True

    # Release the claim so a later sync can retry. Legacy storages never
    # marked the key, so there is nothing to release.
    if atomic_claim:
        _release_claim_guarded(storage, dedupe_key)
    return False


def _channel_for_repo(pr_open_channels: dict[str, str], repo: str) -> str | None:
    """Channel mapped to ``repo`` in ``pr_open_channels``, matching the name case-insensitively.

    GitHub repository names are case-insensitive, so a ``gitcord.yaml`` key such as
    ``gitcord`` must still match events for the ``Gitcord`` repository.
    """
    channel_id = pr_open_channels.get(repo)
    if channel_id:
        return channel_id
    wanted = (repo or "").lower()
    for name, mapped in pr_open_channels.items():
        if name.lower() == wanted:
            return mapped
    return None


def send_pr_opened_channel_notification(
    event: ContributionEvent,
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: NotificationConfig,
    pr_open_channels: dict[str, str],
    github_org: str,
    *,
    github_reader: object | None = None,
) -> bool:
    """Post a PR-opened announcement to a repo-mapped Discord channel/thread.

    Posts for every mapped-repo PR open when notifications.pr_opened is enabled.
    Verified authors are @mentioned; unverified authors show a verification notice.
    """
    if not config.enabled or not config.pr_opened:
        return False
    if event.event_type != "pr_opened":
        return False

    channel_id = _channel_for_repo(pr_open_channels, event.repo)
    if not channel_id:
        return False

    author_github = event.github_user
    if not author_github or _is_github_bot_login(author_github):
        return False

    discord_user_id = _resolve_github_to_discord(storage, author_github)

    dedupe_key = f"pr_opened_channel:{event.repo}:{event.payload.get('pr_number')}:{channel_id}"

    if getattr(config, "pr_channel_timeline", False):
        message_built = _build_pr_opened_timeline_message(
            event, github_org, author_github, discord_user_id
        )
    else:
        message_built = _build_pr_opened_channel_message(
            event,
            github_org,
            author_github,
            discord_user_id,
            storage=storage,
            show_linked_issues=bool(getattr(config, "pr_opened_show_linked_issues", False)),
            github_reader=github_reader,
        )
    if not message_built:
        return False
    message, embeds = message_built
    if not message and not embeds:
        return False

    if not policy.allow_discord_mutations:
        return False

    send_msg = getattr(discord_writer, "send_message", None)
    create_msg = getattr(discord_writer, "create_message", None)
    if not callable(send_msg) and not callable(create_msg):
        return False

    notify_discord_id = discord_user_id or ""
    try:
        claimed = _claim_notification_sent(
            storage, dedupe_key, event, notify_discord_id, channel_id, author_github
        )
    except Exception as exc:
        logger.warning(
            "Failed to claim pr_opened channel notification",
            exc_info=True,
            extra={"error": str(exc), "channel_id": channel_id, "repo": event.repo},
        )
        return False
    if not claimed:
        return False

    message_id: str | None = None
    try:
        if callable(create_msg):
            try:
                message_id = create_msg(channel_id, message, embeds=embeds or None)
            except TypeError:
                # Older DiscordWriter mocks/adapters without embeds kwarg.
                fallback = message
                if embeds:
                    emb = embeds[0]
                    card = f"**{emb.get('title', '')}**\n\n{emb.get('description', '')}".strip()
                    fallback = f"{message}\n\n{card}".strip() if message else card
                message_id = create_msg(channel_id, fallback)
            sent = message_id is not None
            # Empty-string sentinel from create_message means no-op success without an ID.
            if message_id == "":
                message_id = None
        else:
            fallback = message
            if embeds:
                emb = embeds[0]
                card = f"**{emb.get('title', '')}**\n\n{emb.get('description', '')}".strip()
                fallback = f"{message}\n\n{card}".strip() if message else card
            sent = bool(send_msg(channel_id, fallback))
    except Exception as exc:
        _release_notification_claim(storage, dedupe_key)
        logger.warning(
            "Failed to send pr_opened channel notification",
            exc_info=True,
            extra={"error": str(exc), "channel_id": channel_id, "repo": event.repo},
        )
        return False

    if sent:
        if message_id:
            save = getattr(storage, "save_pr_channel_announcement", None)
            if callable(save):
                try:
                    save(
                        repo=event.repo,
                        pr_number=int(event.payload.get("pr_number")),
                        channel_id=channel_id,
                        message_id=message_id,
                        pr_title=event.payload.get("title"),
                        author_github=author_github,
                        status="open",
                        created_at=event.payload.get("created_at") or event.created_at,
                    )
                    record_render = getattr(storage, "record_pr_timeline_render", None)
                    if getattr(config, "pr_channel_timeline", False) and callable(record_render):
                        record_render(
                            event.repo,
                            int(event.payload.get("pr_number")),
                            render_hash=prt.render_fingerprint(message, embeds),
                            status="open",
                            pr_title=event.payload.get("title"),
                        )
                except Exception as exc:
                    logger.warning(
                        "Failed to track pr_opened channel message for lifecycle edits",
                        exc_info=True,
                        extra={
                            "error": str(exc),
                            "channel_id": channel_id,
                            "repo": event.repo,
                            "pr_number": event.payload.get("pr_number"),
                        },
                    )
        _audit_notification(storage, event, notify_discord_id, channel_id, author_github)
        return True
    _release_notification_claim(storage, dedupe_key)
    return False


def update_pr_channel_announcement_for_event(
    event: ContributionEvent,
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
) -> bool:
    """Edit a tracked PR-opened channel message when the PR is merged or closed.

    Only updates announcements posted after tracking was enabled (row in storage).
    Old channel messages are left unchanged.
    """
    if not config.enabled or not getattr(config, "update_pr_channel_on_lifecycle", True):
        return False
    if event.event_type not in {"pr_merged", "pr_closed", "pr_reopened"}:
        return False
    if not policy.allow_discord_mutations:
        return False

    pr_number = event.payload.get("pr_number")
    if pr_number is None:
        return False

    get_ann = getattr(storage, "get_pr_channel_announcement", None)
    if not callable(get_ann):
        return False
    try:
        tracked = get_ann(event.repo, int(pr_number))
    except Exception as exc:
        logger.warning(
            "Failed to load tracked PR channel announcement",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, "pr_number": pr_number},
        )
        return False
    if not tracked:
        # Pre-feature / untracked opens: do not invent edits for old Discord messages.
        return False

    if event.event_type == "pr_merged":
        status = "merged"
    elif event.event_type == "pr_closed":
        status = "closed"
    else:
        status = "open"

    if tracked.get("status") == status:
        return False

    if status == "open":
        author_github = tracked.get("author_github") or event.github_user or ""
        discord_user_id = _resolve_github_to_discord(storage, author_github)
        
        # event payload might not have 'title' for pr_reopened depending on adapter, so fallback to tracked
        if not event.payload.get("title") and tracked.get("pr_title"):
            event.payload["title"] = tracked["pr_title"]
        # Prefer original PR open time from tracking (reopen event.created_at is reopen time).
        if not event.payload.get("created_at") and tracked.get("created_at"):
            event.payload["created_at"] = tracked["created_at"]
            
        message_built = _build_pr_opened_channel_message(
            event, github_org, author_github, discord_user_id
        )
        if not message_built:
            return False
        message, embeds = message_built
    else:
        actor = _pr_lifecycle_actor(event)
        built = _build_pr_lifecycle_channel_message(
            event,
            github_org,
            status=status,
            actor_github=actor or "",
            tracked=tracked,
        )
        if not built:
            return False
        message, embeds = built

    # Mutate and claim by the spelling stored with the message we actually edit.
    tracked_repo = tracked.get("repo") or event.repo
    dedupe_key = f"pr_channel_lifecycle:{tracked_repo}:{pr_number}:{status}"
    try:
        claimed = _claim_notification_sent(
            storage, dedupe_key, event, "", tracked.get("channel_id"), actor if status != "open" else author_github
        )
    except Exception as exc:
        logger.warning(
            "Failed to claim PR channel lifecycle update",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, "pr_number": pr_number},
        )
        return False
    if not claimed:
        return False

    edit_msg = getattr(discord_writer, "edit_message", None)
    if not callable(edit_msg):
        _release_notification_claim(storage, dedupe_key)
        return False

    try:
        edited = bool(
            edit_msg(
                str(tracked["channel_id"]),
                str(tracked["message_id"]),
                message,
                embeds=embeds,
            )
        )
    except TypeError:
        # Older DiscordWriter mocks/adapters without embeds kwarg.
        if embeds:
            emb = embeds[0]
            fallback = f"**{emb.get('title', '')}**\n\n{emb.get('description', '')}".strip()
        else:
            fallback = message or ""
        try:
            edited = bool(
                edit_msg(
                    str(tracked["channel_id"]),
                    str(tracked["message_id"]),
                    fallback,
                )
            )
        except Exception as exc:
            _release_notification_claim(storage, dedupe_key)
            logger.warning(
                "Failed to edit PR channel announcement",
                exc_info=True,
                extra={
                    "error": str(exc),
                    "repo": event.repo,
                    "pr_number": pr_number,
                    "channel_id": tracked.get("channel_id"),
                    "message_id": tracked.get("message_id"),
                },
            )
            return False
    except Exception as exc:
        _release_notification_claim(storage, dedupe_key)
        logger.warning(
            "Failed to edit PR channel announcement",
            exc_info=True,
            extra={
                "error": str(exc),
                "repo": event.repo,
                "pr_number": pr_number,
                "channel_id": tracked.get("channel_id"),
                "message_id": tracked.get("message_id"),
            },
        )
        return False

    if not edited:
        _release_notification_claim(storage, dedupe_key)
        return False

    mark = getattr(storage, "mark_pr_channel_announcement_status", None)
    try:
        if callable(mark):
            try:
                mark(tracked_repo, int(pr_number), status)
            except Exception as exc:
                # Discord already edited; release claim so a later sync can retry
                # status persistence (row may still be "open").
                logger.warning(
                    "Failed to update PR channel announcement status after edit",
                    exc_info=True,
                    extra={"error": str(exc), "repo": event.repo, "pr_number": pr_number},
                )
                return False
        actor_name = author_github if status == "open" else (actor or "")
        _audit_notification(storage, event, "", tracked.get("channel_id"), actor_name)
    finally:
        _release_notification_claim(storage, dedupe_key)
    return True


def send_issue_opened_channel_notification(
    event: ContributionEvent,
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: NotificationConfig,
    pr_open_channels: dict[str, str],
    github_org: str,
    *,
    github_web_origin: str = "https://github.com",
) -> bool:
    """Post an issue-opened announcement to a repo-mapped Discord channel/thread.

    Reuses ``discord.pr_open_channels``. Message always includes Opened by and
    Assigned to (None until assigned). Verified authors/assignees are @mentioned.
    """
    if not config.enabled or not getattr(config, "issue_opened", False):
        return False
    if event.event_type != "issue_opened":
        return False

    channel_id = _channel_for_repo(pr_open_channels, event.repo)
    if not channel_id:
        return False

    author_github = event.github_user
    if not author_github or _is_github_bot_login(author_github):
        return False

    issue_number = event.payload.get("issue_number")
    if issue_number is None:
        return False

    assignee_githubs = _assignees_from_issue_payload(event.payload)
    assignee_stored = _serialize_assignees(assignee_githubs)

    author_discord_id = _resolve_github_to_discord(storage, author_github)
    assignee_entries = [
        (gh, _resolve_github_to_discord(storage, gh)) for gh in assignee_githubs
    ]

    dedupe_key = f"issue_opened_channel:{event.repo}:{issue_number}:{channel_id}"
    message_built = _build_issue_channel_message(
        github_org=github_org,
        repo=event.repo,
        issue_number=int(issue_number),
        title=event.payload.get("title") or "Untitled",
        author_github=author_github,
        author_discord_id=author_discord_id,
        assignees=assignee_entries,
        status="open",
        closed_by_github=None,
        include_link_nudge=author_discord_id is None,
        labels=event.payload.get("labels") or [],
        created_at=event.payload.get("created_at") or event.created_at,
        github_web_origin=github_web_origin,
    )
    if not message_built:
        return False
    message, embeds = message_built
    if not message and not embeds:
        return False

    if not policy.allow_discord_mutations:
        return False

    send_msg = getattr(discord_writer, "send_message", None)
    create_msg = getattr(discord_writer, "create_message", None)
    if not callable(send_msg) and not callable(create_msg):
        return False

    notify_discord_id = author_discord_id or ""
    try:
        claimed = _claim_notification_sent(
            storage, dedupe_key, event, notify_discord_id, channel_id, author_github
        )
    except Exception as exc:
        logger.warning(
            "Failed to claim issue_opened channel notification",
            exc_info=True,
            extra={"error": str(exc), "channel_id": channel_id, "repo": event.repo},
        )
        return False
    if not claimed:
        return False

    message_id: str | None = None
    try:
        if callable(create_msg):
            try:
                message_id = create_msg(channel_id, message, embeds=embeds or None)
            except TypeError:
                fallback = message
                if embeds:
                    emb = embeds[0]
                    card = f"**{emb.get('title', '')}**\n\n{emb.get('description', '')}".strip()
                    fallback = f"{message}\n\n{card}".strip() if message else card
                message_id = create_msg(channel_id, fallback)
            sent = message_id is not None
            if message_id == "":
                message_id = None
        else:
            fallback = message
            if embeds:
                emb = embeds[0]
                card = f"**{emb.get('title', '')}**\n\n{emb.get('description', '')}".strip()
                fallback = f"{message}\n\n{card}".strip() if message else card
            sent = bool(send_msg(channel_id, fallback))
    except Exception as exc:
        _release_notification_claim(storage, dedupe_key)
        logger.warning(
            "Failed to send issue_opened channel notification",
            exc_info=True,
            extra={"error": str(exc), "channel_id": channel_id, "repo": event.repo},
        )
        return False

    if sent:
        if message_id:
            save = getattr(storage, "save_issue_channel_announcement", None)
            if callable(save):
                for attempt in range(3):
                    try:
                        save(
                            repo=event.repo,
                            issue_number=int(issue_number),
                            channel_id=channel_id,
                            message_id=message_id,
                            issue_title=event.payload.get("title"),
                            author_github=author_github,
                            assignee_github=assignee_stored,
                            status="open",
                            created_at=event.payload.get("created_at") or event.created_at,
                        )
                        break
                    except Exception as exc:
                        if attempt == 2:
                            logger.warning(
                                "Failed to track issue_opened channel message for lifecycle edits",
                                exc_info=True,
                                extra={
                                    "error": str(exc),
                                    "channel_id": channel_id,
                                    "repo": event.repo,
                                    "issue_number": issue_number,
                                    "message_id": message_id,
                                },
                            )
        _audit_notification(storage, event, notify_discord_id, channel_id, author_github)
        return True
    _release_notification_claim(storage, dedupe_key)
    return False


def update_issue_channel_announcement_for_event(
    event: ContributionEvent,
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
) -> bool:
    """Edit a tracked issue channel message on assign, unassign, close, or reopen.

    Open posts list Opened by / assignees; closed posts show only Closed by.
    Reopen restores the open announcement from tracked author/assignees.
    """
    if not config.enabled or not getattr(config, "update_issue_channel_on_lifecycle", True):
        return False
    if event.event_type not in {
        "issue_assigned",
        "issue_unassigned",
        "issue_closed",
        "issue_reopened",
    }:
        return False
    if not policy.allow_discord_mutations:
        return False

    issue_number = event.payload.get("issue_number")
    if issue_number is None:
        return False

    get_ann = getattr(storage, "get_issue_channel_announcement", None)
    if not callable(get_ann):
        return False
    try:
        tracked = get_ann(event.repo, int(issue_number))
    except Exception as exc:
        logger.warning(
            "Failed to load tracked issue channel announcement",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, "issue_number": issue_number},
        )
        return False
    if not tracked:
        return False

    author_github = (tracked.get("author_github") or "").strip() or "unknown"
    assignees = _parse_assignees(tracked.get("assignee_github"))
    status = tracked.get("status") or "open"
    closed_by_github: str | None = None
    audit_actor = author_github
    clear_assignee = False

    if event.event_type == "issue_assigned":
        if status == "closed" or _payload_issue_state_is_closed(event):
            # Keep closed announcement unchanged (tracked or payload says closed).
            return False
        new_assignee = (event.github_user or "").strip()
        if not new_assignee or _is_github_bot_login(new_assignee):
            return False
        if any(a.lower() == new_assignee.lower() for a in assignees):
            return False
        assignees.append(new_assignee)
        audit_actor = new_assignee
        dedupe_key = f"issue_channel_assign:{event.repo}:{issue_number}:{new_assignee.lower()}"
    elif event.event_type == "issue_unassigned":
        if status == "closed" or _payload_issue_state_is_closed(event):
            return False
        removed = (event.github_user or "").strip()
        if not removed:
            return False
        if not any(a.lower() == removed.lower() for a in assignees):
            return False
        assignees = [a for a in assignees if a.lower() != removed.lower()]
        clear_assignee = not assignees
        audit_actor = removed
        unassigned_at = event.payload.get("unassigned_at") or event.created_at.isoformat()
        dedupe_key = (
            f"issue_channel_unassign:{event.repo}:{issue_number}:"
            f"{removed.lower()}:{unassigned_at}"
        )
    elif event.event_type == "issue_reopened":
        if status == "open":
            return False
        status = "open"
        audit_actor = author_github
        reopened_at = event.payload.get("reopened_at") or event.created_at.isoformat()
        dedupe_key = (
            f"issue_channel_lifecycle:{event.repo}:{issue_number}:open:{reopened_at}"
        )
    else:
        if status == "closed":
            return False
        status = "closed"
        closed_by_github = (
            (event.payload.get("closed_by") or "").strip()
            or (event.github_user or "").strip()
            or None
        )
        audit_actor = closed_by_github or author_github
        dedupe_key = f"issue_channel_lifecycle:{event.repo}:{issue_number}:closed"

    author_discord_id = _resolve_github_to_discord(storage, author_github)
    assignee_entries = [
        (gh, _resolve_github_to_discord(storage, gh)) for gh in assignees
    ]
    assignee_stored = _serialize_assignees(assignees)
    title = (
        event.payload.get("title")
        or tracked.get("issue_title")
        or "Untitled"
    )
    message_built = _build_issue_channel_message(
        github_org=github_org,
        repo=event.repo,
        issue_number=int(issue_number),
        title=title,
        author_github=author_github,
        author_discord_id=author_discord_id,
        assignees=assignee_entries,
        status=status,
        closed_by_github=closed_by_github,
        include_link_nudge=False,
        labels=event.payload.get("labels") or [],
        created_at=event.payload.get("created_at") or tracked.get("created_at"),
        closed_at=(
            (event.payload.get("closed_at") or event.created_at)
            if status == "closed"
            else None
        ),
    )
    if not message_built:
        return False
    message, embeds = message_built

    try:
        claimed = _claim_notification_sent(
            storage,
            dedupe_key,
            event,
            "",
            tracked.get("channel_id"),
            audit_actor,
        )
    except Exception as exc:
        logger.warning(
            "Failed to claim issue channel lifecycle update",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, "issue_number": issue_number},
        )
        return False
    if not claimed:
        return False

    edit_msg = getattr(discord_writer, "edit_message", None)
    if not callable(edit_msg):
        _release_notification_claim(storage, dedupe_key)
        return False

    try:
        edited = bool(
            edit_msg(
                str(tracked["channel_id"]),
                str(tracked["message_id"]),
                message,
                embeds=embeds,
            )
        )
    except TypeError:
        # Older DiscordWriter mocks/adapters without embeds kwarg.
        if embeds:
            emb = embeds[0]
            fallback = f"**{emb.get('title', '')}**\n\n{emb.get('description', '')}".strip()
        else:
            fallback = message or ""
        try:
            edited = bool(
                edit_msg(
                    str(tracked["channel_id"]),
                    str(tracked["message_id"]),
                    fallback,
                )
            )
        except Exception as exc:
            _release_notification_claim(storage, dedupe_key)
            logger.warning(
                "Failed to edit issue channel announcement",
                exc_info=True,
                extra={
                    "error": str(exc),
                    "repo": event.repo,
                    "issue_number": issue_number,
                },
            )
            return False
    except Exception as exc:
        _release_notification_claim(storage, dedupe_key)
        logger.warning(
            "Failed to edit issue channel announcement",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, "issue_number": issue_number},
        )
        return False

    if not edited:
        _release_notification_claim(storage, dedupe_key)
        return False

    update = getattr(storage, "update_issue_channel_announcement", None)
    if callable(update):
        try:
            if event.event_type == "issue_assigned":
                update(
                    event.repo,
                    int(issue_number),
                    assignee_github=assignee_stored,
                    issue_title=str(title) if title else None,
                )
            elif event.event_type == "issue_unassigned":
                if clear_assignee:
                    update(
                        event.repo,
                        int(issue_number),
                        clear_assignee=True,
                        issue_title=str(title) if title else None,
                    )
                else:
                    update(
                        event.repo,
                        int(issue_number),
                        assignee_github=assignee_stored,
                        issue_title=str(title) if title else None,
                    )
            elif event.event_type == "issue_reopened":
                update(
                    event.repo,
                    int(issue_number),
                    status="open",
                    issue_title=str(title) if title else None,
                )
            else:
                update(
                    event.repo,
                    int(issue_number),
                    status="closed",
                    issue_title=str(title) if title else None,
                )
        except Exception as exc:
            _release_notification_claim(storage, dedupe_key)
            logger.warning(
                "Failed to update issue channel announcement after edit",
                exc_info=True,
                extra={"error": str(exc), "repo": event.repo, "issue_number": issue_number},
            )
            return False

    _audit_notification(
        storage,
        event,
        "",
        tracked.get("channel_id"),
        audit_actor,
    )
    # Release status-/user-keyed claims so assign ↔ unassign ↔ re-assign cycles work
    # (tracked assignee_github already prevents duplicate no-op edits).
    _release_notification_claim(storage, dedupe_key)
    return True


def _payload_issue_state_is_closed(event: ContributionEvent) -> bool:
    """True when the GitHub issue payload reports state=closed."""
    state = str((event.payload or {}).get("state") or "").strip().lower()
    return state == "closed"


def _parse_assignees(raw: object) -> list[str]:
    """Parse stored assignee field (single login or comma-separated list)."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        out: list[str] = []
        seen: set[str] = set()
        for entry in raw:
            login = str(entry or "").strip()
            if not login or login.lower() in seen or _is_github_bot_login(login):
                continue
            out.append(login)
            seen.add(login.lower())
        return out
    text = str(raw).strip()
    if not text:
        return []
    out = []
    seen = set()
    for part in text.split(","):
        login = part.strip()
        if not login or login.lower() in seen or _is_github_bot_login(login):
            continue
        out.append(login)
        seen.add(login.lower())
    return out


def _serialize_assignees(assignees: list[str]) -> str | None:
    cleaned = _parse_assignees(assignees)
    return ",".join(cleaned) if cleaned else None


def _assignees_from_issue_payload(payload: dict) -> list[str]:
    """Prefer full assignees list from payload; fall back to singular assignee."""
    raw_list = payload.get("assignees")
    if isinstance(raw_list, list) and raw_list:
        return _parse_assignees(raw_list)
    return _parse_assignees(payload.get("assignee"))


# Bruno channel-announcement colors (GitHub Primer-ish hues).
_GITHUB_OPEN_YELLOW = 0xE3B341  # New PR / New Issue
_GITHUB_MERGED_GREEN = 0x1A7F37  # Merged PR
_GITHUB_CLOSED_RED = 0xCF222E  # Closed PR / Closed Issue


def _announcement_date(value: object) -> str | None:
    """Return YYYY-MM-DD (UTC) for Discord timeline lines, or None if unknown."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).date().isoformat()
    text = str(value).strip()
    if not text:
        return None
    # Date-only values have no timezone; keep as-is. Datetimes must be parsed
    # and converted to UTC (e.g. 2026-09-10T00:30:00+05:30 → 2026-09-09).
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            datetime.fromisoformat(text)  # date-only; no tz to normalize
            return text
        except ValueError:
            return None
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).date().isoformat()
    except ValueError:
        return None


def _format_github_at_person(github_user: str, discord_user_id: str | None = None) -> str:
    """Bruno-style @github handle, with Discord mention when verified."""
    gh = (github_user or "").strip().lstrip("@") or "unknown"
    if discord_user_id:
        return f"@{gh} (<@{discord_user_id}>)"
    return f"@{gh}"


def _bruno_item_header(
    *,
    kind: str,
    number: int,
    repo: str,
    title: str,
    repo_url: str,
    item_url: str,
) -> str:
    """Description header: ``PR|Issue N: [Repo](url) - [Title](url)``."""
    return f"{kind} {number}: [{repo}]({repo_url}) - [{title}]({item_url})"


def _timeline_line(action: str, person: str, when: str | None) -> str:
    if when:
        return f"{action} {person} on {when}"
    return f"{action} {person}"


def _build_issue_channel_message(
    *,
    github_org: str,
    repo: str,
    issue_number: int,
    title: str,
    author_github: str,
    author_discord_id: str | None,
    assignees: list[tuple[str, str | None]],
    status: str,
    closed_by_github: str | None,
    include_link_nudge: bool,
    labels: list[str] | None = None,
    created_at: object | None = None,
    closed_at: object | None = None,
    github_web_origin: str = "https://github.com",
) -> tuple[str, list[dict]] | None:
    """Build issue channel announcement as a colored Bruno-format embed.

    Open → yellow; closed → red. One linked header in the description only
    (no Discord embed title — that duplicated the header). /link nudge stays
    in message content.
    """
    issue_title = _sanitize_discord_title(title)
    web_origin = (github_web_origin or "https://github.com").strip().rstrip("/")
    raw_url = f"{web_origin}/{github_org}/{repo}/issues/{issue_number}"
    repo_url = f"{web_origin}/{github_org}/{repo}"

    header = _bruno_item_header(
        kind="Issue",
        number=issue_number,
        repo=repo,
        title=issue_title,
        repo_url=repo_url,
        item_url=raw_url,
    )
    created_day = _announcement_date(created_at)
    created_line = _timeline_line(
        "Created by",
        _format_github_at_person(author_github, author_discord_id),
        created_day,
    )

    if status == "closed":
        closer = (closed_by_github or "").lstrip("@").strip()
        closed_day = _announcement_date(closed_at)
        if closer:
            closed_line = _timeline_line(
                "Closed by", _format_github_at_person(closer), closed_day
            )
        else:
            closed_line = f"Closed on {closed_day}" if closed_day else "Closed"
        description = "\n".join([header, closed_line, created_line])
        embeds = [
            {
                "description": description,
                "color": _GITHUB_CLOSED_RED,
            }
        ]
        return "", embeds

    people = [
        _format_github_at_person(gh, did)
        for gh, did in assignees
        if (gh or "").strip()
    ]
    if people:
        assigned_line = f"Assigned to: {', '.join(people)}"
    else:
        assigned_line = "Assigned to: None"

    desc_lines = [header, created_line, assigned_line]

    label_names = [
        str(label).strip()
        for label in (labels or [])
        if str(label or "").strip()
    ]
    if label_names:
        safe_labels = [
            _sanitize_discord_title(label).replace("`", "\\`")
            for label in label_names
        ]
        desc_lines.append(
            f"Labels: {', '.join(f'`{label}`' for label in safe_labels)}"
        )

    embeds = [
        {
            "description": "\n".join(desc_lines),
            "color": _GITHUB_OPEN_YELLOW,
        }
    ]
    content = ""
    if include_link_nudge:
        content = (
            f"If you are `{author_github}`, please use `/link {author_github}` "
            "to link your github account to your Discord account."
        )
    return content, embeds


def _pr_lifecycle_actor(event: ContributionEvent) -> str | None:
    """Return the merge/close actor when known.

    For merges, never fall back to the PR author (`event.github_user`) — that is
    often wrong (maintainer merges contributor PRs). List-PRs omits ``merged_by``;
    ingestion should fetch the single PR. If still missing, omit the name.
    """
    payload = event.payload or {}
    if event.event_type == "pr_merged":
        actor = (payload.get("merged_by") or "").strip()
        return actor or None
    actor = (
        payload.get("closed_by")
        or payload.get("pr_author")
        or event.github_user
        or ""
    )
    actor = str(actor).strip()
    return actor or None


def _build_pr_lifecycle_channel_message(
    event: ContributionEvent,
    github_org: str,
    *,
    status: str,
    actor_github: str,
    tracked: dict,
) -> tuple[str, list[dict]] | None:
    """Build a Discord embed for a PR merge/close channel edit (Bruno format).

    Merged → green; closed → red. Plain content is empty so Discord shows one card.
    """
    pr_number = event.payload.get("pr_number")
    if pr_number is None:
        return None
    title_raw = (
        event.payload.get("title")
        or event.payload.get("pr_title")
        or tracked.get("pr_title")
        or "Untitled"
    )
    pr_title = _sanitize_discord_title(title_raw)
    repo = event.repo
    raw_url = f"https://github.com/{github_org}/{repo}/pull/{pr_number}"
    repo_url = f"https://github.com/{github_org}/{repo}"
    actor = (actor_github or "").lstrip("@").strip()
    action_day = _announcement_date(
        event.payload.get("merged_at")
        if status == "merged"
        else event.payload.get("closed_at")
    ) or _announcement_date(event.created_at)
    if status == "merged":
        if actor:
            action_line = _timeline_line(
                "Merged by", _format_github_at_person(actor), action_day
            )
        else:
            action_line = f"Merged on {action_day}" if action_day else "Merged"
        color = _GITHUB_MERGED_GREEN
    else:
        if actor:
            action_line = _timeline_line(
                "Closed by", _format_github_at_person(actor), action_day
            )
        else:
            action_line = f"Closed on {action_day}" if action_day else "Closed"
        color = _GITHUB_CLOSED_RED

    author_github = (
        (tracked.get("author_github") or "").strip()
        or (event.payload.get("pr_author") or "").strip()
        or (event.github_user or "").strip()
    )
    created_day = _announcement_date(
        event.payload.get("created_at") or tracked.get("created_at")
    )
    desc_lines = [
        _bruno_item_header(
            kind="PR",
            number=int(pr_number),
            repo=repo,
            title=pr_title,
            repo_url=repo_url,
            item_url=raw_url,
        ),
        action_line,
    ]
    if author_github:
        desc_lines.append(
            _timeline_line(
                "Created by", _format_github_at_person(author_github), created_day
            )
        )

    # No embed title — Discord would show it above the Bruno header (double title).
    embeds = [
        {
            "description": "\n".join(desc_lines),
            "color": color,
        }
    ]
    return "", embeds


def send_pr_opened_github_link_comment(
    event: ContributionEvent,
    storage: Storage,
    github_writer: Any,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
    invite_url: str | None,
) -> bool:
    """Comment on a newly opened PR asking an unverified author to /link in Discord.

    Independent of github.permissions.write (assignments) so orgs that disable
    auto-assign can still nudge contributors. Skipped in dry-run/observer.
    """
    return _send_opened_github_link_comment(
        event,
        storage,
        github_writer,
        policy,
        config,
        github_org,
        invite_url,
        enabled=bool(config.enabled and config.pr_opened_github_comment),
        expected_event_type="pr_opened",
        number_payload_key="pr_number",
        dedupe_prefix="pr_opened_github_link",
        kind="PR",
        log_label="PR",
    )


def send_issue_opened_github_link_comment(
    event: ContributionEvent,
    storage: Storage,
    github_writer: Any,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
    invite_url: str | None,
) -> bool:
    """Comment on a newly opened issue asking an unverified author to /link in Discord.

    Same behavior as ``send_pr_opened_github_link_comment``, for issues.
    """
    return _send_opened_github_link_comment(
        event,
        storage,
        github_writer,
        policy,
        config,
        github_org,
        invite_url,
        enabled=bool(config.enabled and config.issue_opened_github_comment),
        expected_event_type="issue_opened",
        number_payload_key="issue_number",
        dedupe_prefix="issue_opened_github_link",
        kind="issue",
        log_label="issue",
    )


def _send_opened_github_link_comment(
    event: ContributionEvent,
    storage: Storage,
    github_writer: Any,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
    invite_url: str | None,
    *,
    enabled: bool,
    expected_event_type: str,
    number_payload_key: str,
    dedupe_prefix: str,
    kind: str,
    log_label: str,
) -> bool:
    if not enabled:
        return False
    if event.event_type != expected_event_type:
        return False
    if not policy.allow_github_mutations:
        return False

    author_github = (event.github_user or "").strip()
    if not author_github or _is_github_bot_login(author_github):
        return False

    if _resolve_github_to_discord(storage, author_github):
        return False

    invite = (invite_url or "").strip()
    number = event.payload.get(number_payload_key)
    if not invite:
        logger.warning(
            f"Skipping {log_label} GitHub link comment: discord.invite_url is not set",
            extra={"repo": event.repo, number_payload_key: number},
        )
        return False

    if number is None:
        return False

    dedupe_key = f"{dedupe_prefix}:{event.repo}:{number}"
    try:
        claimed = _claim_notification_sent(
            storage, dedupe_key, event, "", None, author_github
        )
    except Exception as exc:
        logger.warning(
            f"Failed to claim {log_label} GitHub link comment notification",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, number_payload_key: number},
        )
        return False
    if not claimed:
        return False

    create_comment = getattr(github_writer, "create_issue_comment", None)
    if not callable(create_comment):
        _release_notification_claim(storage, dedupe_key)
        logger.warning(
            f"Skipping {log_label} GitHub link comment: github writer has no create_issue_comment",
            extra={"repo": event.repo, number_payload_key: number},
        )
        return False

    body = _build_opened_github_link_comment(author_github, invite, kind=kind)
    try:
        sent = bool(create_comment(github_org, event.repo, int(number), body))
    except Exception as exc:
        _release_notification_claim(storage, dedupe_key)
        logger.warning(
            f"Failed to post {log_label} GitHub link comment",
            exc_info=True,
            extra={"error": str(exc), "repo": event.repo, number_payload_key: number},
        )
        return False

    if sent:
        _audit_notification(storage, event, "", None, author_github)
        return True
    _release_notification_claim(storage, dedupe_key)
    return False


def _is_github_bot_login(login: str) -> bool:
    return login.strip().lower().endswith("[bot]")


def _build_pr_opened_github_link_comment(author_github: str, invite_url: str) -> str:
    """Polished GitHub markdown asking an unverified PR author to link via Discord."""
    return _build_opened_github_link_comment(author_github, invite_url, kind="PR")


def _build_opened_github_link_comment(
    author_github: str, invite_url: str, *, kind: str
) -> str:
    """Polished GitHub markdown asking an unverified author to link via Discord."""
    opened_label = "PR" if kind == "PR" else "issue"
    after_link = (
        "reviews, merges, and more"
        if kind == "PR"
        else "assignments, mentions, and more"
    )
    return (
        "### Link your account with Gitcord\n"
        "\n"
        f"Thanks for opening this {opened_label}, **@{author_github}**!\n"
        "\n"
        "To receive Discord notifications and contributor tracking for this organization:\n"
        "\n"
        f"1. **Join Discord:** {invite_url}\n"
        f"2. In Discord, run `/link {author_github}`\n"
        "3. Paste the verification code into your GitHub **bio** (or a public gist)\n"
        f"4. Click **Verify** in Discord (or run `/verify-link {author_github}`)\n"
        "\n"
        f"Once linked, Gitcord can notify you about {after_link}.\n"
        "\n"
        "— *Posted by Gitcord*"
    )


def _suppress_discord_embed(url: str) -> str:
    """Wrap a URL so Discord clients do not generate a link preview card."""
    text = (url or "").strip()
    if not text:
        return text
    if text.startswith("<") and text.endswith(">"):
        return text
    return f"<{text}>"


def _sanitize_discord_title(title: str) -> str:
    """Escape markdown link delimiters and neutralize mention tokens in titles.

    Used for PR and issue channel titles. Neutralizes ``@everyone`` / ``@here`` and
    structured Discord mentions (``<@…>``, ``<@!…>``, ``<@&…>``, ``<#…>``) so
    attacker-controlled titles cannot ping users/roles/channels. Trusted author /
    assignee ``<@id>`` lines are built separately and are not passed through here.
    """
    text = (title or "Untitled")[:100]
    text = text.replace("\\", "\\\\")
    for ch in ("[", "]", "(", ")"):
        text = text.replace(ch, f"\\{ch}")
    for mention in ("@everyone", "@here"):
        text = text.replace(mention, mention[0] + "\u200b" + mention[1:])
    # Break <@…> / <@!…> / <@&…> / <#…> openers without touching later trusted mentions.
    for opener in ("<@", "<#"):
        text = text.replace(opener, opener[0] + "\u200b" + opener[1:])
    return text


def _lookup_issue_author_fallback(
    github_reader: object | None,
    github_org: str,
    repo: str,
    issue_number: int,
) -> str | None:
    """Fetch issue author from GitHub API on local cache miss (best-effort)."""
    if github_reader is None:
        return None
    get_issue = getattr(github_reader, "get_issue", None)
    if not callable(get_issue):
        return None
    try:
        issue_data = get_issue(github_org, repo, issue_number)
    except Exception:
        logger.debug(
            "Fallback get_issue failed for linked issue",
            exc_info=True,
            extra={"repo": repo, "issue_number": issue_number},
        )
        return None
    if not isinstance(issue_data, dict) or "pull_request" in issue_data:
        return None
    login = str((issue_data.get("user") or {}).get("login") or "").strip()
    return login or None


_SQLITE_MAX_INT64 = (1 << 63) - 1


def _normalize_issue_author(author: str | None) -> str | None:
    cleaned = (author or "").strip()
    if not cleaned or cleaned.lower() == "unknown" or cleaned == "<deleted>":
        return None
    return cleaned


def _build_linked_issues_line(
    event: ContributionEvent,
    storage: Storage | None,
    github_org: str,
    *,
    max_issues: int = 2,
    github_reader: object | None = None,
) -> str | None:
    """Format a compact linked-issues summary line for PR-opened announcements."""
    raw_issues = event.payload.get("linked_issue_numbers")
    if not isinstance(raw_issues, (list, tuple)):
        return None

    unique_issues: list[int] = []
    seen: set[int] = set()
    for raw in raw_issues:
        if isinstance(raw, bool):
            continue
        try:
            num = int(raw)
        except (TypeError, ValueError):
            continue
        if 1 <= num <= _SQLITE_MAX_INT64 and num not in seen:
            seen.add(num)
            unique_issues.append(num)
            if len(unique_issues) >= max_issues:
                break

    if not unique_issues:
        return None

    get_issue_author = getattr(storage, "get_issue_author", None) if storage is not None else None
    parts: list[str] = []
    for num in unique_issues:
        issue_url = f"https://github.com/{github_org}/{event.repo}/issues/{num}"
        issue_link = f"[#{num}]({issue_url})"
        issue_author = _normalize_issue_author(
            get_issue_author(event.repo, num) if callable(get_issue_author) else None
        )
        if not issue_author:
            issue_author = _normalize_issue_author(
                _lookup_issue_author_fallback(
                    github_reader, github_org, event.repo, num
                )
            )
        if issue_author and not _is_github_bot_login(issue_author):
            issue_discord_id = (
                _resolve_github_to_discord(storage, issue_author)
                if storage is not None
                else None
            )
            person = _format_github_at_person(issue_author, issue_discord_id)
            parts.append(f"{issue_link} (opened by {person})")
        else:
            parts.append(issue_link)

    if len(parts) == 1:
        return f"Solves Issue {parts[0]}"
    return f"Solves Issues: {', '.join(parts)}"


def _build_pr_opened_channel_message(
    event: ContributionEvent,
    github_org: str,
    author_github: str,
    discord_user_id: str | None,
    *,
    storage: Storage | None = None,
    show_linked_issues: bool = False,
    github_reader: object | None = None,
) -> tuple[str, list[dict]] | None:
    """Build PR-opened channel announcement as a yellow Bruno-format embed."""
    pr_number = event.payload.get("pr_number")
    if pr_number is None:
        return None
    pr_title = _sanitize_discord_title(event.payload.get("title") or "Untitled")
    repo = event.repo
    raw_url = f"https://github.com/{github_org}/{repo}/pull/{pr_number}"
    repo_url = f"https://github.com/{github_org}/{repo}"

    created_day = _announcement_date(
        event.payload.get("created_at") or event.created_at
    )
    lines = [
        _bruno_item_header(
            kind="PR",
            number=int(pr_number),
            repo=repo,
            title=pr_title,
            repo_url=repo_url,
            item_url=raw_url,
        ),
    ]
    if show_linked_issues:
        linked_line = _build_linked_issues_line(
            event, storage, github_org, github_reader=github_reader
        )
        if linked_line:
            lines.append(linked_line)
    lines.append(
        _timeline_line(
            "Created by",
            _format_github_at_person(author_github, discord_user_id),
            created_day,
        )
    )
    description = "\n".join(lines)
    # Linked Bruno header only — skip Discord embed title to avoid duplication.
    embeds = [
        {
            "description": description,
            "color": _GITHUB_OPEN_YELLOW,
        }
    ]
    content = "" if discord_user_id else _pr_link_nudge(author_github)
    return content, embeds


def _pr_link_nudge(author_github: str) -> str:
    return (
        f"If you are `{author_github}`, please use `/link {author_github}` "
        "to link your github account to your Discord account."
    )


_PR_TIMELINE_STYLE = {
    prt.STATUS_CREATED: ("⚪", 0xD0D7DE),
    prt.STATUS_NOT_APPROVED: ("🟠", 0xFB8F44),
    prt.STATUS_REVISED: ("🟡", _GITHUB_OPEN_YELLOW),
    prt.STATUS_APPROVED: ("🟢", _GITHUB_MERGED_GREEN),
    prt.STATUS_MERGED: ("🔵", 0x0969DA),
    prt.STATUS_CLOSED: ("🔴", _GITHUB_CLOSED_RED),
}
_PR_TIMELINE_LABELS = {
    prt.CREATED: "Created by",
    prt.REVIEWED: "Reviewed by",
    prt.CHANGES_REQUESTED: "Changes requested by",
    prt.APPROVED: "Approved by",
    prt.DISMISSED: "Reviewed by",
    prt.REVISED: "Revised by",
    prt.MERGED: "Merged by",
    prt.CLOSED: "Closed by",
    prt.REOPENED: "Reopened by",
}
PR_TIMELINE_MAX_LINES = 6


def _pr_timeline_line(line: prt.TimelineLine, discord_ids: Mapping[str, str]) -> str:
    when = f"<t:{int(line.at.timestamp())}:d>"
    label = _PR_TIMELINE_LABELS[line.kind]
    suffix = ""
    if line.kind == prt.DISMISSED:
        suffix += " (dismissed)"
    if line.count > 1:
        suffix += f" (×{line.count})"
    shown = prt.display_login(line.actor)
    if not shown:
        return f"{label.removesuffix(' by')} on {when}{suffix}"
    person = _format_github_at_person(shown, discord_ids.get(line.actor.lower()))
    return f"{label} {person} on {when}{suffix}"


def build_pr_timeline_channel_message(
    timeline: prt.PRTimeline,
    *,
    github_org: str,
    repo: str,
    pr_number: int,
    discord_ids: Mapping[str, str],
) -> tuple[str, list[dict]]:
    """PR channel post: status dot + newest-first review timeline.

    ``discord_ids`` maps lowercase GitHub logins of verified users to Discord IDs.
    """
    dot, color = _PR_TIMELINE_STYLE[timeline.status]
    header = f"{dot} " + _bruno_item_header(
        kind="PR",
        number=int(pr_number),
        repo=repo,
        title=_sanitize_discord_title(timeline.title or "Untitled"),
        repo_url=f"https://github.com/{github_org}/{repo}",
        item_url=f"https://github.com/{github_org}/{repo}/pull/{pr_number}",
    )
    if timeline.draft:
        header += " · Draft"
    lines = [_pr_timeline_line(line, discord_ids) for line in prt.collapse_timeline(timeline.entries)]
    lines.reverse()
    history, created = lines[:-1], lines[-1:]
    if len(history) > PR_TIMELINE_MAX_LINES:
        hidden = len(history) - PR_TIMELINE_MAX_LINES
        plural = "s" if hidden != 1 else ""
        lines = [*history[:PR_TIMELINE_MAX_LINES], f"… {hidden} earlier update{plural}", *created]
    embeds = [{"description": "\n".join([header, *lines]), "color": color}]

    author = timeline.author
    is_open = timeline.status not in {prt.STATUS_MERGED, prt.STATUS_CLOSED}
    needs_nudge = (
        is_open
        and author
        and not _is_github_bot_login(author)
        and author.lower() not in discord_ids
    )
    return (_pr_link_nudge(author) if needs_nudge else ""), embeds


def _build_pr_opened_timeline_message(
    event: ContributionEvent,
    github_org: str,
    author_github: str,
    discord_user_id: str | None,
) -> tuple[str, list[dict]] | None:
    """First timeline post for a new PR (white, Created only)."""
    pr_number = event.payload.get("pr_number")
    if pr_number is None:
        return None
    created_at = (
        prt.parse_github_time(event.payload.get("created_at"))
        or event.created_at.astimezone(timezone.utc)
    )
    timeline = prt.PRTimeline(
        status=prt.STATUS_CREATED,
        draft=bool(event.payload.get("draft")),
        author=author_github,
        title=str(event.payload.get("title") or "Untitled"),
        entries=[prt.TimelineEntry(prt.CREATED, author_github, created_at)],
    )
    discord_ids = {author_github.lower(): discord_user_id} if discord_user_id else {}
    return build_pr_timeline_channel_message(
        timeline,
        github_org=github_org,
        repo=event.repo,
        pr_number=int(pr_number),
        discord_ids=discord_ids,
    )


def _notification_actor(event: ContributionEvent) -> str | None:
    """GitHub login of whoever performed the action behind a DM notification, if known."""
    if event.event_type == "pr_reviewed":
        return event.github_user
    actor_key = {
        "issue_assigned": "assigned_by",
        "pr_closed": "closed_by",
        "pr_reopened": "reopened_by",
        "pr_review_requested": "requested_by",
        "issue_reopened": "reopened_by",
    }.get(event.event_type)
    return event.payload.get(actor_key) if actor_key else None


def _resolve_github_to_discord(storage: Storage, github_user: str) -> str | None:
    """Resolve verified GitHub user to Discord user ID. Returns None if not verified.
    GitHub usernames are case-insensitive; comparison is done case-insensitively.
    """
    verified = getattr(storage, "list_verified_identity_mappings", None)
    if not callable(verified):
        return None
    github_lower = (github_user or "").strip().lower()
    if not github_lower:
        return None
    for mapping in verified():
        # Handle both dict and object-style mappings
        gh_user = mapping.get("github_user") if isinstance(mapping, dict) else getattr(mapping, "github_user", None)
        if (gh_user or "").strip().lower() == github_lower:
            discord_id = mapping.get("discord_user_id") if isinstance(mapping, dict) else getattr(mapping, "discord_user_id", None)
            return discord_id
    return None


def _build_dedupe_key(event: ContributionEvent, target_github_user: str) -> str:
    """Build deduplication key: event_type:repo:target:target_github_user (lowercase for case-insensitivity).

    For all pr_reviewed states, coalesce by reviewer + state (not review_id) so many
    messages from the same reviewer only produce one DM per state. A person's review also
    counts the reviewed commit, so a new round after a push sends a new DM.
    """
    target = event.payload.get("issue_number") or event.payload.get("pr_number") or "unknown"
    # Use target_github_user (who receives notification) for dedupe; normalize to lowercase (GitHub is case-insensitive)
    user_key = (target_github_user or "").strip().lower()

    if event.event_type == "pr_reviewed":
        state = (event.payload.get("state") or "").upper()
        reviewer = (event.github_user or "").strip().lower() or "unknown"
        # Normalize GitHub's COMMENTED → COMMENT for a stable key.
        if state in {"COMMENT", "COMMENTED"}:
            state = "COMMENT"
        if state:
            key = f"{event.event_type}:{event.repo}:{target}:{user_key}:{reviewer}:{state}"
            # A person reviewing newer commits is a new round, so the author should hear about it.
            # Bots review every push, so they stay at one DM per state.
            commit_id = event.payload.get("commit_id")
            if commit_id and not _is_github_bot_login(reviewer):
                return f"{key}:{commit_id}"
            return key

    if event.event_type == "pr_closed":
        closed_at = event.payload.get("closed_at") or event.created_at.isoformat()
        return f"{event.event_type}:{event.repo}:{target}:{user_key}:{closed_at}"

    if event.event_type == "pr_review_requested":
        requested_at = event.payload.get("requested_at") or event.created_at.isoformat()
        return f"{event.event_type}:{event.repo}:{target}:{user_key}:{requested_at}"

    if event.event_type in {"issue_reopened", "pr_reopened"}:
        reopened_at = event.payload.get("reopened_at") or event.created_at.isoformat()
        return f"{event.event_type}:{event.repo}:{target}:{user_key}:{reopened_at}"

    if event.event_type == "issue_assigned":
        # The same user can be unassigned and assigned again; each assignment is a new event.
        return f"{event.event_type}:{event.repo}:{target}:{user_key}:{event.created_at.isoformat()}"

    return f"{event.event_type}:{event.repo}:{target}:{user_key}"


def _was_notification_sent(storage: Storage, dedupe_key: str) -> bool:
    """Check if notification was already sent (dedupe)."""
    check = getattr(storage, "was_notification_sent", None)
    if callable(check):
        return check(dedupe_key)
    return False


def _was_sent_with_old_key(
    storage: Storage, event: ContributionEvent, target_github_user: str
) -> bool:
    """Check if this event was notified before its dedupe key had the event time or commit.

    A record older than the event belongs to an earlier assignment or review, so it does not count.
    """
    if event.event_type not in {"issue_assigned", "pr_reviewed"}:
        return False
    sent_at = getattr(storage, "notification_sent_at", None)
    if not callable(sent_at):
        return False
    if event.event_type == "pr_reviewed":
        old_payload = {**event.payload, "commit_id": None}
        old_key = _build_dedupe_key(replace(event, payload=old_payload), target_github_user)
    else:
        user_key = (target_github_user or "").strip().lower()
        old_key = f"issue_assigned:{event.repo}:{event.payload.get('issue_number')}:{user_key}"
    old_sent_at = sent_at(old_key)
    return old_sent_at is not None and old_sent_at >= event.created_at


def _supports_atomic_claim(storage: Storage) -> bool:
    """Return True when storage exposes both atomic claim and release methods.

    Only then is a claim reversible, so callers may record the key before
    sending. Storages lacking either method must keep the legacy
    was -> send -> mark flow, where a failed send leaves no key behind.
    """
    return callable(getattr(storage, "claim_notification_sent", None)) and callable(
        getattr(storage, "release_notification_claim", None)
    )


def _claim_notification_sent(
    storage: Storage,
    dedupe_key: str,
    event: ContributionEvent,
    discord_user_id: str,
    channel_id: str | None,
    target_github_user: str,
) -> bool:
    """Atomically claim a dedupe key. Only the claimant should post the notification."""
    claim = getattr(storage, "claim_notification_sent", None)
    if callable(claim):
        return bool(claim(dedupe_key, event, discord_user_id, channel_id, target_github_user))
    # Fallback for storages without claim support (non-atomic).
    if _was_notification_sent(storage, dedupe_key):
        return False
    _mark_notification_sent(storage, dedupe_key, event, discord_user_id, channel_id, target_github_user)
    return True


def _release_notification_claim(storage: Storage, dedupe_key: str) -> None:
    """Release a failed claim so a later sync can retry."""
    release = getattr(storage, "release_notification_claim", None)
    if callable(release):
        release(dedupe_key)
        return
    sent = getattr(storage, "notifications_sent", None)
    if isinstance(sent, set):
        sent.discard(dedupe_key)


# Bounded attempts to release a claim after a failed send; a stranded row
# would suppress the unsent notification on every later sync.
_RELEASE_CLAIM_MAX_ATTEMPTS = 3


def _release_claim_guarded(storage: Storage, dedupe_key: str) -> None:
    """Release a failed claim without letting release errors abort the batch.

    Retries transient storage errors (e.g. a SQLite lock timeout) a bounded
    number of times. If the claim stays stranded, the dedupe key is logged at
    error level so it can be removed manually instead of permanently
    suppressing the unsent notification.
    """
    for attempt in range(1, _RELEASE_CLAIM_MAX_ATTEMPTS + 1):
        try:
            _release_notification_claim(storage, dedupe_key)
            return
        except Exception as exc:  # noqa: BLE001
            if attempt < _RELEASE_CLAIM_MAX_ATTEMPTS:
                logger.warning(
                    "Failed to release notification claim; retrying",
                    extra={"dedupe_key": dedupe_key, "error": str(exc), "attempt": attempt},
                )
                continue
            logger.error(
                "Failed to release notification claim; dedupe key left stranded",
                exc_info=True,
                extra={"dedupe_key": dedupe_key, "error": str(exc), "attempts": attempt},
            )


def _mark_notification_sent(
    storage: Storage,
    dedupe_key: str,
    event: ContributionEvent,
    discord_user_id: str,
    channel_id: str | None,
    target_github_user: str,
) -> None:
    """Mark notification as sent (dedupe tracking)."""
    mark = getattr(storage, "mark_notification_sent", None)
    if callable(mark):
        mark(dedupe_key, event, discord_user_id, channel_id, target_github_user)


def _audit_notification(
    storage: Storage,
    event: ContributionEvent,
    discord_user_id: str,
    channel_id: str | None,
    target_github_user: str,
) -> None:
    """Append audit event for notification."""
    append = getattr(storage, "append_audit_event", None)
    if callable(append):
        target = event.payload.get("issue_number") or event.payload.get("pr_number")
        append({
            "event_type": "github_notification_sent",
            "context": {
                "github_user": target_github_user,  # Who received the notification
                "discord_user_id": discord_user_id,
                "event_type": event.event_type,
                "repo": event.repo,
                "target": target,
                "notification_type": "channel" if channel_id else "dm",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        })


def _build_notification_message(
    event: ContributionEvent,
    event_type_key: str,
    github_org: str,
    target_github_user: str,
) -> str | None:
    """Build Discord notification message for the event."""
    repo = event.repo
    payload = event.payload
    
    if event_type_key == "issue_assigned":
        issue_number = payload.get("issue_number")
        issue_title = _sanitize_discord_title(payload.get("title", "Untitled"))
        assigned_by = payload.get("assigned_by")
        assigned_by_str = f" by **{assigned_by}**" if assigned_by else ""
        return (
            f"📌 **Issue Assigned to You!**\n\n"
            f"You've been assigned to work on:\n"
            f"**#{issue_number} – {issue_title}**\n\n"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"{f'**Assigned{assigned_by_str}**' if assigned_by else ''}\n"
            f"**Link:** {_suppress_discord_embed(f'https://github.com/{github_org}/{repo}/issues/{issue_number}')}\n\n"
            f"💡 You're now responsible for this issue. Good luck!"
        )
    
    elif event_type_key == "pr_review_requested":
        pr_number = payload.get("pr_number")
        pr_title = _sanitize_discord_title(payload.get("title", "Untitled"))
        return (
            f"👀 **PR Review Requested**\n\n"
            f"**PR:** #{pr_number} – {pr_title}\n"
            f"**Repository:** {github_org}/{repo}\n"
            f"**Link:** {_suppress_discord_embed(f'https://github.com/{github_org}/{repo}/pull/{pr_number}')}\n\n"
            f"Please review when you have time."
        )
    
    elif event_type_key == "pr_approved":
        pr_number = payload.get("pr_number")
        # Reviewer is the github_user from the event (the one who reviewed)
        reviewer = event.github_user
        return (
            f"✅ **PR Approved!**\n\n"
            f"Great news! Your **PR #{pr_number}** has been approved by `{reviewer}`.\n\n"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**Status:** 🟢 Ready to merge\n"
            f"**Link:** {_suppress_discord_embed(f'https://github.com/{github_org}/{repo}/pull/{pr_number}')}\n\n"
            f"🎉 Excellent work!"
        )
    
    elif event_type_key == "pr_changes_requested":
        pr_number = payload.get("pr_number")
        # Reviewer is the github_user from the event (the one who requested changes)
        reviewer = event.github_user
        return (
            f"🛠️ **Changes Requested on Your PR**\n\n"
            f"**PR #{pr_number}** needs some updates before it can be merged.\n\n"
            f"**Reviewer:** `{reviewer}`\n"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**Link:** {_suppress_discord_embed(f'https://github.com/{github_org}/{repo}/pull/{pr_number}')}\n\n"
            f"💬 Please check the review comments on GitHub and address the feedback."
        )

    elif event_type_key == "pr_review_comment":
        pr_number = payload.get("pr_number")
        pr_title = _sanitize_discord_title(payload.get("title", "Untitled"))
        reviewer = event.github_user
        return (
            f"💬 **New Review Comments**\n\n"
            f"New review comments were added to your **PR #{pr_number}**.\n\n"
            f"**Reviewer:** `{reviewer}`\n"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**PR:** {pr_title}\n"
            f"**Link:** {_suppress_discord_embed(f'https://github.com/{github_org}/{repo}/pull/{pr_number}')}\n\n"
            f"Review the feedback and update your PR if needed."
        )
    
    elif event_type_key == "pr_merged":
        pr_number = payload.get("pr_number")
        base_branch = (payload.get("base_branch") or "").strip()
        if base_branch:
            merge_line = (
                f"Congratulations! Your **PR #{pr_number}** has been merged into "
                f"the `{base_branch}` branch. 🎉\n\n"
            )
        else:
            # Older stored events may lack base_branch; do not assume "main".
            merge_line = f"Congratulations! Your **PR #{pr_number}** has been merged. 🎉\n\n"
        return (
            f"🚀 **PR Merged Successfully!**\n\n"
            f"{merge_line}"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**Link:** {_suppress_discord_embed(f'https://github.com/{github_org}/{repo}/pull/{pr_number}')}\n\n"
            f"✨ Thank you for your contribution!"
        )

    elif event_type_key == "pr_closed":
        pr_number = payload.get("pr_number")
        raw_title = payload.get("pr_title") or payload.get("title", "Untitled")
        pr_title = _sanitize_discord_title(raw_title)
        closed_url = payload.get("html_url") or f"https://github.com/{github_org}/{repo}/pull/{pr_number}"
        return (
            f"🔒 **PR Closed**\n\n"
            f'Your PR **#{pr_number}** — *{pr_title}* was closed without being merged.\n\n'
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**Link:** {_suppress_discord_embed(str(closed_url))}\n\n"
            f"Review the discussion for more details."
        )

    elif event_type_key == "issue_reopened":
        issue_number = payload.get("issue_number")
        issue_title = _sanitize_discord_title(payload.get("title", "Untitled"))
        issue_url = payload.get("html_url") or f"https://github.com/{github_org}/{repo}/issues/{issue_number}"
        return (
            f"📌 **Issue Reopened**\n\n"
            f"Issue #{issue_number} **{issue_title}**\n\n"
            f"assigned to you has been reopened.\n\n"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**Link:** {_suppress_discord_embed(str(issue_url))}\n\n"
            f"Please review the latest discussion and continue working if needed."
        )

    elif event_type_key == "pr_reopened":
        pr_number = payload.get("pr_number")
        pr_title = _sanitize_discord_title(payload.get("title", "Untitled"))
        reopen_url = payload.get("html_url") or f"https://github.com/{github_org}/{repo}/pull/{pr_number}"
        return (
            f"🔄 **PR Reopened**\n\n"
            f"Your PR #{pr_number} **{pr_title}**\n\n"
            f"has been reopened.\n\n"
            f"**Repository:** `{github_org}/{repo}`\n"
            f"**Link:** {_suppress_discord_embed(str(reopen_url))}\n\n"
            f"Please review the discussion and continue updating your PR."
        )
    
    return None


def _send_discord_notification(
    discord_writer: DiscordWriter,
    discord_user_id: str,
    message: str,
    channel_id: str | None,
    policy: MutationPolicy,
) -> bool:
    """Send notification via DM or channel. Returns True if sent."""
    if not policy.allow_discord_mutations:
        logger.debug("Skipping notification: Discord writes disabled (dry-run/observer)")
        return False
    
    if channel_id:
        send_msg = getattr(discord_writer, "send_message", None)
        if callable(send_msg):
            try:
                sent = bool(send_msg(channel_id, message))
            except Exception as exc:
                logger.warning("Failed to send channel notification", exc_info=True, extra={"error": str(exc)})
                return False
            if not sent:
                logger.warning(
                    "Discord channel send returned False; skipping dedupe/audit so sync can retry",
                    extra={"channel_id": channel_id},
                )
            return sent
    else:
        send_dm = getattr(discord_writer, "send_dm", None)
        if callable(send_dm):
            try:
                return send_dm(discord_user_id, message)
            except Exception as exc:
                logger.warning("Failed to send DM notification", exc_info=True, extra={"error": str(exc)})
                return False
    
    return False


def run_coderabbit_reminders(
    github_reader: Any,
    storage: Storage,
    discord_writer: DiscordWriter,
    policy: MutationPolicy,
    config: NotificationConfig,
    github_org: str,
) -> None:
    """For open PRs by verified contributors, remind them if CodeRabbit left review comments older than configured hours.

    Sends at most one reminder per (repo, PR, Discord user); deduplication is stored in notifications_sent.
    No-op if coderabbit_reminders is disabled or GitHub adapter does not support review comments.
    """
    if not getattr(config, "coderabbit_reminders", False):
        return
    # Dry-run/observer mode must not touch the dedupe table: return before
    # claiming, mirroring the PR-opened/issue-opened channel paths.
    if not policy.allow_discord_mutations:
        return
    after_hours = getattr(config, "coderabbit_reminder_after_hours", 48) or 48
    bot_logins: list[str] = getattr(config, "coderabbit_bot_logins", None) or [
        "coderabbitai",
        "coderabbitai[bot]",
    ]
    bot_logins_lower = [x.strip().lower() for x in bot_logins if x]
    if not bot_logins_lower:
        return
    cutoff = datetime.now(timezone.utc) - timedelta(hours=after_hours)
    get_comments = getattr(github_reader, "get_pull_request_review_comments", None)
    if not callable(get_comments):
        logger.debug("CodeRabbit reminders: GitHub adapter has no get_pull_request_review_comments")
        return
    get_reviews = getattr(github_reader, "get_pull_request_reviews", None)
    get_threads = getattr(github_reader, "get_pull_request_review_threads", None)
    sent_count = 0
    for pr in github_reader.list_open_pull_requests():
        repo = pr.get("repo")
        pr_number = pr.get("number")
        author = pr.get("author")
        if not repo or pr_number is None or not author:
            continue
        if bool(pr.get("draft")):
            logger.debug(
                "Skipping CodeRabbit reminder for draft PR",
                extra={"repo": repo, "pr_number": pr_number},
            )
            continue
        discord_user_id = _resolve_github_to_discord(storage, author)
        if not discord_user_id:
            continue

        dedupe_key = f"coderabbit_reminder:{repo}:{pr_number}:{discord_user_id}"
        if _was_notification_sent(storage, dedupe_key):
            continue

        # Check if latest CodeRabbit review is APPROVED (ignoring non-decisive COMMENTED reviews)
        if callable(get_reviews):
            try:
                reviews = get_reviews(github_org, repo, pr_number)
                if (
                    reviews is None
                    or getattr(reviews, "incomplete", False)
                    or getattr(reviews, "truncated", False)
                ):
                    logger.warning(
                        "Reviews read failed or was incomplete; postponing CodeRabbit reminder",
                        extra={"repo": repo, "pr_number": pr_number},
                    )
                    continue
                qualifying_states = {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
                cr_reviews = [
                    r
                    for r in reviews
                    if ((r.get("user") or {}).get("login") or "").strip().lower() in bot_logins_lower
                    and (r.get("state") or "").upper() in qualifying_states
                ]
                if cr_reviews:
                    latest_cr = cr_reviews[-1]
                    if (latest_cr.get("state") or "").upper() == "APPROVED":
                        logger.debug(
                            "CodeRabbit latest qualifying review is approved; skipping reminder",
                            extra={"repo": repo, "pr_number": pr_number},
                        )
                        continue
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Failed to fetch PR reviews for CodeRabbit check; postponing reminder",
                    extra={"repo": repo, "pr_number": pr_number, "error": str(exc)},
                )
                continue

        # Check GraphQL review threads if available; fall back to REST comment filters when GraphQL fails/is unavailable
        resolved_thread_comment_ids: set[int] = set()
        if callable(get_threads):
            try:
                threads = get_threads(github_org, repo, pr_number)
                if threads is None:
                    logger.debug(
                        "Review threads unavailable for CodeRabbit check; falling back to REST comments",
                        extra={"repo": repo, "pr_number": pr_number},
                    )
                else:
                    is_incomplete = bool(
                        getattr(threads, "truncated", False) or getattr(threads, "incomplete", False)
                    )
                    if is_incomplete:
                        logger.warning(
                            "Review threads read was incomplete; postponing reminder",
                            extra={"repo": repo, "pr_number": pr_number},
                        )
                        continue
                    cr_threads = [
                        t
                        for t in threads
                        if isinstance(t, dict)
                        and any(a in bot_logins_lower for a in (t.get("authors") or []))
                    ]
                    unresolved_cr_threads = [
                        t
                        for t in cr_threads
                        if not t.get("is_resolved") and not t.get("is_outdated")
                    ]
                    if cr_threads and not unresolved_cr_threads:
                        logger.debug(
                            "All CodeRabbit review threads resolved or outdated; skipping reminder",
                            extra={"repo": repo, "pr_number": pr_number},
                        )
                        continue
                    for t in threads:
                        if isinstance(t, dict) and (t.get("is_resolved") or t.get("is_outdated")):
                            for cid in (t.get("comment_ids") or []):
                                if isinstance(cid, int):
                                    resolved_thread_comment_ids.add(cid)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Failed to fetch review threads for CodeRabbit check; falling back to REST comments",
                    extra={"repo": repo, "pr_number": pr_number, "error": str(exc)},
                )

        head_sha = pr.get("head_sha") or (pr.get("head") or {}).get("sha")
        try:
            comments = get_comments(github_org, repo, pr_number)
        except Exception as exc:
            logger.warning(
                "Failed to fetch PR review comments for CodeRabbit check",
                extra={"repo": repo, "pr_number": pr_number, "error": str(exc)},
            )
            continue
        if comments is None:
            logger.warning(
                "PR review comments read failed for CodeRabbit check; postponing reminder",
                extra={"repo": repo, "pr_number": pr_number},
            )
            continue
        old_bot_comments = [
            c
            for c in comments
            if _is_coderabbit_comment(
                c,
                bot_logins_lower,
                cutoff,
                head_sha=head_sha,
                resolved_comment_ids=resolved_thread_comment_ids,
            )
        ]
        if not old_bot_comments:
            continue
        dedupe_key = f"coderabbit_reminder:{repo}:{pr_number}:{discord_user_id}"
        event = ContributionEvent(
            github_user=author,
            event_type="coderabbit_reminder",
            repo=repo,
            created_at=datetime.now(timezone.utc),
            payload={"pr_number": pr_number},
        )
        # Storages without reversible claim/release support keep the legacy
        # was -> send -> mark flow so a failed send stays retryable.
        atomic_claim = _supports_atomic_claim(storage)
        if atomic_claim:
            try:
                claimed = _claim_notification_sent(
                    storage, dedupe_key, event, discord_user_id, config.channel_id, author
                )
            except Exception as exc:
                logger.warning(
                    "Failed to claim CodeRabbit reminder dedupe key",
                    exc_info=True,
                    extra={"error": str(exc), "repo": repo, "pr_number": pr_number},
                )
                continue
            if not claimed:
                continue
        elif _was_notification_sent(storage, dedupe_key):
            continue
        message = _build_coderabbit_reminder_message(github_org, repo, pr_number, after_hours)
        sent = _send_discord_notification(
            discord_writer, discord_user_id, message, config.channel_id, policy
        )
        if sent:
            if not atomic_claim:
                _mark_notification_sent(
                    storage, dedupe_key, event, discord_user_id, config.channel_id, author
                )
            sent_count += 1
            logger.info(
                "Sent CodeRabbit reminder",
                extra={"repo": repo, "pr_number": pr_number, "github_user": author},
            )
        elif atomic_claim:
            _release_claim_guarded(storage, dedupe_key)
    if sent_count > 0:
        logger.info("CodeRabbit reminders sent", extra={"count": sent_count})


_CHECKED_TASK_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]*\[[xX]\]")
_UNCHECKED_TASK_RE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]*\[[ \t]\]")


def is_completed_checklist_only(body: str) -> bool:
    """Return True when body has checked markdown tasks and no unchecked tasks or active prose."""
    text = (body or "").strip()
    if not text:
        return False
    clean_body = re.sub(r"```[\s\S]*?```|~~~[\s\S]*?~~~", "", text)
    clean_body = re.sub(r"`[^`\n]+`", "", clean_body)
    has_checked = False
    for line in clean_body.splitlines():
        if not line.strip():
            continue
        if _CHECKED_TASK_RE.match(line):
            has_checked = True
        elif _UNCHECKED_TASK_RE.match(line):
            return False
        else:
            return False
    return has_checked


def _is_coderabbit_comment(
    comment: dict,
    bot_logins_lower: list[str],
    cutoff: datetime,
    head_sha: str | None = None,
    resolved_comment_ids: set[int] | None = None,
) -> bool:
    """True if comment is from a configured bot login, is still active/unresolved, and was created before cutoff."""
    user = comment.get("user") or {}
    login = (user.get("login") or "").strip().lower()
    if not login or login not in bot_logins_lower:
        return False

    # Check if comment is in a thread known to be resolved or outdated
    comment_id = comment.get("id")
    if resolved_comment_ids and isinstance(comment_id, int) and comment_id in resolved_comment_ids:
        return False

    # Outdated diff check: GitHub sets position to null when code changes supersede it
    if comment.get("position") is None and comment.get("original_position") is not None:
        return False
    if comment.get("outdated") is True or comment.get("is_outdated") is True:
        return False

    # Resolved flag check
    if comment.get("resolved") is True or comment.get("is_resolved") is True:
        return False

    # Body check: all items resolved in markdown checklist (supports both unordered and ordered markers)
    if is_completed_checklist_only(comment.get("body") or ""):
        return False

    created_at = comment.get("created_at")
    if not created_at:
        return False
    try:
        dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt <= cutoff
    except (ValueError, TypeError):
        return False


def _build_coderabbit_reminder_message(
    github_org: str, repo: str, pr_number: int, after_hours: int
) -> str:
    url = _suppress_discord_embed(f"https://github.com/{github_org}/{repo}/pull/{pr_number}")
    return (
        f"📋 **CodeRabbit reminder**\n\n"
        f"You have CodeRabbit review comments on **{repo}#{pr_number}** that are over **{after_hours} hours** old.\n\n"
        f"Please address them when you can:\n{url}"
    )
