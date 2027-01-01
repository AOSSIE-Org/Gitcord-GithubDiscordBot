"""Tests for verified-only GitHub → Discord notifications."""

import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier, Thread
from unittest.mock import MagicMock

import httpx
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import NotificationConfig
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.engine.digest import build_digest_report
from ghdcbot.engine.notifications import (
    _build_dedupe_key,
    _build_notification_message,
    _build_pr_opened_channel_message,
    _build_pr_opened_github_link_comment,
    _sanitize_discord_title,
    send_issue_opened_channel_notification,
    send_issue_opened_github_link_comment,
    send_notification_for_event,
    send_pr_opened_channel_notification,
    send_pr_opened_github_link_comment,
    update_issue_channel_announcement_for_event,
    update_pr_channel_announcement_for_event,
)


class MockStorage:
    """Mock storage for testing."""
    
    def __init__(self) -> None:
        self.verified_mappings: list[dict] = []
        self.notifications_sent: set[str] = set()
        self.audit_events: list[dict] = []
        self.pr_channel_announcements: dict[tuple[str, int], dict] = {}
        self.issue_channel_announcements: dict[tuple[str, int], dict] = {}
    
    def list_verified_identity_mappings(self) -> list[dict]:
        return self.verified_mappings
    
    def was_notification_sent(self, dedupe_key: str) -> bool:
        return dedupe_key in self.notifications_sent
    
    def claim_notification_sent(self, *args: object, **kwargs: object) -> bool:
        dedupe_key = args[0] if args else kwargs.get("dedupe_key", "")
        if dedupe_key in self.notifications_sent:
            return False
        self.notifications_sent.add(str(dedupe_key))
        return True

    def release_notification_claim(self, dedupe_key: str) -> None:
        self.notifications_sent.discard(dedupe_key)

    def mark_notification_sent(self, *args: object, **kwargs: object) -> None:
        dedupe_key = args[0] if args else kwargs.get("dedupe_key", "")
        self.notifications_sent.add(dedupe_key)
    
    def append_audit_event(self, event: dict) -> None:
        self.audit_events.append(event)

    def save_pr_channel_announcement(self, **kwargs: object) -> None:
        repo = str(kwargs["repo"])
        pr_number = int(kwargs["pr_number"])  # type: ignore[arg-type]
        created_at = kwargs.get("created_at")
        if isinstance(created_at, datetime):
            created_at = created_at.astimezone(UTC).isoformat() if created_at.tzinfo else created_at.replace(tzinfo=UTC).isoformat()
        self.pr_channel_announcements[(repo, pr_number)] = {
            "repo": repo,
            "pr_number": pr_number,
            "channel_id": str(kwargs["channel_id"]),
            "message_id": str(kwargs["message_id"]),
            "status": str(kwargs.get("status") or "open"),
            "pr_title": kwargs.get("pr_title"),
            "author_github": kwargs.get("author_github"),
            "created_at": created_at,
        }

    def get_pr_channel_announcement(self, repo: str, pr_number: int) -> dict | None:
        return self.pr_channel_announcements.get((repo, int(pr_number)))

    def mark_pr_channel_announcement_status(
        self, repo: str, pr_number: int, status: str
    ) -> None:
        row = self.pr_channel_announcements.get((repo, int(pr_number)))
        if row:
            row["status"] = status

    def save_issue_channel_announcement(self, **kwargs: object) -> None:
        repo = str(kwargs["repo"])
        issue_number = int(kwargs["issue_number"])  # type: ignore[arg-type]
        created_at = kwargs.get("created_at")
        if isinstance(created_at, datetime):
            created_at = created_at.astimezone(UTC).isoformat() if created_at.tzinfo else created_at.replace(tzinfo=UTC).isoformat()
        self.issue_channel_announcements[(repo, issue_number)] = {
            "repo": repo,
            "issue_number": issue_number,
            "channel_id": str(kwargs["channel_id"]),
            "message_id": str(kwargs["message_id"]),
            "status": str(kwargs.get("status") or "open"),
            "issue_title": kwargs.get("issue_title"),
            "author_github": kwargs.get("author_github"),
            "assignee_github": kwargs.get("assignee_github"),
            "created_at": created_at,
        }

    def get_issue_channel_announcement(self, repo: str, issue_number: int) -> dict | None:
        return self.issue_channel_announcements.get((repo, int(issue_number)))

    def update_issue_channel_announcement(
        self,
        repo: str,
        issue_number: int,
        *,
        status: str | None = None,
        assignee_github: str | None = None,
        clear_assignee: bool = False,
        issue_title: str | None = None,
    ) -> None:
        row = self.issue_channel_announcements.get((repo, int(issue_number)))
        if not row:
            return
        if status is not None:
            row["status"] = status
        if clear_assignee:
            row["assignee_github"] = None
        elif assignee_github is not None:
            row["assignee_github"] = assignee_github
        if issue_title is not None:
            row["issue_title"] = issue_title


class MockDiscordWriter:
    """Mock Discord writer for testing."""
    
    def __init__(self) -> None:
        self.dms_sent: list[tuple[str, str]] = []
        self.messages_sent: list[tuple[str, str]] = []
        self.message_embeds: list[list[dict] | None] = []
        self.messages_edited: list[tuple[str, str, str, list[dict] | None]] = []
        self._next_message_id = 1000
    
    def send_dm(self, discord_user_id: str, content: str) -> bool:
        self.dms_sent.append((discord_user_id, content))
        return True
    
    def send_message(self, channel_id: str, content: str) -> bool:
        self.messages_sent.append((channel_id, content))
        self.message_embeds.append(None)
        return True

    def create_message(
        self,
        channel_id: str,
        content: str,
        *,
        embeds: list[dict] | None = None,
    ) -> str | None:
        if not content and not embeds:
            return ""
        self.messages_sent.append((channel_id, content))
        self.message_embeds.append(embeds)
        self._next_message_id += 1
        return str(self._next_message_id)

    def edit_message(
        self,
        channel_id: str,
        message_id: str,
        content: str,
        *,
        embeds: list[dict] | None = None,
    ) -> bool:
        self.messages_edited.append((channel_id, message_id, content, embeds))
        return True


def test_build_dedupe_key() -> None:
    """Test deduplication key building."""
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123},
    )
    assigned_at = event.created_at.isoformat()
    key = _build_dedupe_key(event, "alice")
    assert key == f"issue_assigned:test-repo:123:alice:{assigned_at}"
    
    # Different target user (for pr_reviewed)
    key2 = _build_dedupe_key(event, "bob")
    assert key2 == f"issue_assigned:test-repo:123:bob:{assigned_at}"


def test_build_notification_message_issue_assigned() -> None:
    """Test building notification message for issue assignment."""
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 123,
            "title": "Fix bug",
            "assigned_by": "mentor",
        },
    )
    msg = _build_notification_message(event, "issue_assigned", "test-org", "alice")
    assert "Issue Assigned" in msg
    assert "#123" in msg
    assert "Fix bug" in msg
    assert "test-org/test-repo" in msg
    assert "mentor" in msg
    assert "Assigned" in msg


def test_build_notification_message_pr_approved() -> None:
    """Test building notification message for PR approval."""
    event = ContributionEvent(
        github_user="reviewer",
        event_type="pr_reviewed",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "state": "APPROVED",
            "pr_author": "contributor",
        },
    )
    msg = _build_notification_message(event, "pr_approved", "test-org", "contributor")
    assert "PR Approved" in msg
    assert "#456" in msg
    assert "reviewer" in msg
    assert "Ready to merge" in msg


def test_build_notification_message_pr_changes_requested() -> None:
    """Test building notification message for changes requested."""
    event = ContributionEvent(
        github_user="reviewer",
        event_type="pr_reviewed",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 789,
            "state": "CHANGES_REQUESTED",
            "pr_author": "contributor",
        },
    )
    msg = _build_notification_message(event, "pr_changes_requested", "test-org", "contributor")
    assert "Changes Requested" in msg
    assert "#789" in msg
    assert "reviewer" in msg
    assert "needs some updates" in msg


def test_build_notification_message_pr_review_comment() -> None:
    """Test building notification message for review comments."""
    event = ContributionEvent(
        github_user="bhavik",
        event_type="pr_reviewed",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 123,
            "state": "COMMENT",
            "pr_author": "contributor",
            "title": "Fix onboarding validation",
        },
    )
    msg = _build_notification_message(event, "pr_review_comment", "AOSSIE", "contributor")
    assert "New Review Comments" in msg
    assert "#123" in msg
    assert "bhavik" in msg
    assert "AOSSIE/Gitcord" in msg
    assert "Fix onboarding validation" in msg
    assert "Review the feedback" in msg


def test_build_notification_message_pr_merged() -> None:
    """Test building notification message for PR merge."""
    event = ContributionEvent(
        github_user="contributor",
        event_type="pr_merged",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"pr_number": 999, "base_branch": "dev"},
    )
    msg = _build_notification_message(event, "pr_merged", "test-org", "contributor")
    assert "PR Merged" in msg
    assert "#999" in msg
    assert "merged into the `dev` branch" in msg
    assert "main branch" not in msg
    assert "Thank you for your contribution" in msg


def test_build_notification_message_pr_merged_without_base_branch() -> None:
    """Older events without base_branch must not claim merge into main."""
    event = ContributionEvent(
        github_user="contributor",
        event_type="pr_merged",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"pr_number": 100},
    )
    msg = _build_notification_message(event, "pr_merged", "test-org", "contributor")
    assert "has been merged" in msg
    assert "main branch" not in msg
    assert "main`" not in msg


def test_build_notification_message_pr_closed_template() -> None:
    """Test building notification message for PR closed without merge."""
    event = ContributionEvent(
        github_user="contributor",
        event_type="pr_closed",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 123,
            "pr_title": "Improve onboarding validation",
            "pr_author": "contributor",
            "html_url": "https://github.com/AOSSIE/Gitcord/pull/123",
        },
    )
    msg = _build_notification_message(event, "pr_closed", "AOSSIE", "contributor")
    assert "PR Closed" in msg
    assert "#123" in msg
    assert "Improve onboarding validation" in msg
    assert "AOSSIE/Gitcord" in msg
    assert "closed without being merged" in msg
    assert "Review the discussion" in msg


def test_send_notification_pr_closed() -> None:
    """Test notification for PR closed without merge."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_closed=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="contributor",
        event_type="pr_closed",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 123,
            "pr_title": "Improve onboarding validation",
            "pr_author": "contributor",
            "html_url": "https://github.com/AOSSIE/Gitcord/pull/123",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is True
    assert len(discord_writer.dms_sent) == 1
    assert "PR Closed" in discord_writer.dms_sent[0][1]


def test_pr_closed_disabled() -> None:
    """Test that pr_closed notifications are skipped when disabled."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_closed=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="contributor",
        event_type="pr_closed",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 123,
            "pr_author": "contributor",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_pr_closed_dedupe() -> None:
    """Test that duplicate pr_closed notifications are not sent."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_closed=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="contributor",
        event_type="pr_closed",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 123,
            "pr_author": "contributor",
            "closed_at": "2024-06-26T09:00:00Z",
        },
    )
    storage.notifications_sent.add(_build_dedupe_key(event, "contributor"))

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_unverified_user() -> None:
    """Test that unverified users don't receive notifications."""
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="unverified",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_verified_user() -> None:
    """Test that verified users receive notifications."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is True
    assert len(discord_writer.dms_sent) == 1
    assert discord_writer.dms_sent[0][0] == "discord123"
    assert "Issue Assigned" in discord_writer.dms_sent[0][1]
    assert "123" in discord_writer.dms_sent[0][1]


def test_send_notification_disabled_config() -> None:
    """Test that notifications are skipped when config is disabled."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=False, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_event_type_disabled() -> None:
    """Test that specific event types can be disabled."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=False, pr_merged=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_deduplication() -> None:
    """Test that duplicate notifications are not sent."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    storage.notifications_sent.add(_build_dedupe_key(event, "alice"))

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_when_issue_is_assigned_again() -> None:
    """A second assignment of the same issue is a new event, so it gets its own DM."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    first = datetime(2026, 1, 1, tzinfo=UTC)

    def assign(when: datetime) -> bool:
        event = ContributionEvent(
            github_user="alice",
            event_type="issue_assigned",
            repo="test-repo",
            created_at=when,
            payload={"issue_number": 123, "title": "Test", "assigned_by": "mentor"},
        )
        return send_notification_for_event(event, storage, discord_writer, policy, config, "test-org")

    assert assign(first) is True
    assert assign(first) is False  # same event read again by the next sync
    assert assign(first + timedelta(days=20)) is True
    assert len(discord_writer.dms_sent) == 2


def test_notification_sent_at(tmp_path) -> None:
    storage = SqliteStorage(tmp_path / "state.db")
    storage.init_schema()
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123},
    )
    assert storage.notification_sent_at("key") is None

    before = datetime.now(UTC)
    storage.claim_notification_sent("key", event, "discord123", None)
    assert before <= storage.notification_sent_at("key") <= datetime.now(UTC)


def test_assignment_sent_with_old_key_is_not_sent_again(tmp_path) -> None:
    """Records saved before the key had the event time still stop a repeat DM."""
    storage = SqliteStorage(tmp_path / "state.db")
    storage.init_schema()
    storage.list_verified_identity_mappings = lambda: [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    def assigned(when: datetime) -> ContributionEvent:
        return ContributionEvent(
            github_user="alice",
            event_type="issue_assigned",
            repo="test-repo",
            created_at=when,
            payload={"issue_number": 123, "title": "Test", "assigned_by": "mentor"},
        )

    now = datetime.now(UTC)
    old = assigned(now - timedelta(hours=1))
    storage.claim_notification_sent("issue_assigned:test-repo:123:alice", old, "discord123", None)

    def send(event: ContributionEvent) -> bool:
        return send_notification_for_event(event, storage, discord_writer, policy, config, "test-org")

    assert send(old) is False  # already sent with the old key
    assert send(assigned(now + timedelta(hours=1))) is True  # assigned again later
    assert len(discord_writer.dms_sent) == 1


def test_review_sent_with_old_key_is_not_sent_again(tmp_path) -> None:
    """Records saved before the key had the commit still stop a repeat DM."""
    storage = SqliteStorage(tmp_path / "state.db")
    storage.init_schema()
    storage.list_verified_identity_mappings = lambda: [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_result=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    def reviewed(when: datetime, commit_id: str) -> ContributionEvent:
        return ContributionEvent(
            github_user="mentor",
            event_type="pr_reviewed",
            repo="test-repo",
            created_at=when,
            payload={
                "pr_number": 56,
                "state": "CHANGES_REQUESTED",
                "pr_author": "alice",
                "commit_id": commit_id,
            },
        )

    now = datetime.now(UTC)
    old = reviewed(now - timedelta(hours=1), "aaa")
    storage.claim_notification_sent(
        "pr_reviewed:test-repo:56:alice:mentor:CHANGES_REQUESTED", old, "discord123", None
    )

    def send(event: ContributionEvent) -> bool:
        return send_notification_for_event(event, storage, discord_writer, policy, config, "test-org")

    assert send(old) is False  # already sent with the old key
    assert send(reviewed(now + timedelta(hours=1), "bbb")) is True  # reviewed again after a push
    assert len(discord_writer.dms_sent) == 1


def test_send_notification_dry_run() -> None:
    """Test that notifications are skipped in dry-run mode."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.DRY_RUN, github_write_allowed=True, discord_write_allowed=False)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_dry_run_does_not_claim_dedupe_key() -> None:
    """Dry-run returns before claiming, so the dedupe key stays absent from notifications_sent."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.DRY_RUN, github_write_allowed=True, discord_write_allowed=False)

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )

    claim_calls: list[str] = []
    original_claim = storage.claim_notification_sent

    def spy_claim(*args: object, **kwargs: object) -> bool:
        claim_calls.append(str(args[0] if args else kwargs.get("dedupe_key", "")))
        return original_claim(*args, **kwargs)

    storage.claim_notification_sent = spy_claim

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0
    assert claim_calls == []
    assert _build_dedupe_key(event, "alice") not in storage.notifications_sent
    assert storage.notifications_sent == set()


def test_send_notification_release_failure_does_not_escape_and_logs_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing claim release must not escape (it would abort the remaining
    event batch); the stranded dedupe key is logged at error level instead."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    discord_writer.send_dm = lambda *args: False  # type: ignore[assignment]
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    dedupe_key = _build_dedupe_key(event, "alice")

    def failing_release(key: str) -> None:
        raise sqlite3.OperationalError("database is locked")

    storage.release_notification_claim = failing_release

    with caplog.at_level(logging.ERROR, logger="ghdcbot.engine.notifications"):
        result = send_notification_for_event(
            event, storage, discord_writer, policy, config, "test-org"
        )

    assert result is False
    # The claim stayed stranded because every release attempt failed.
    assert dedupe_key in storage.notifications_sent
    assert any(
        record.levelno == logging.ERROR and getattr(record, "dedupe_key", None) == dedupe_key
        for record in caplog.records
    )


def test_send_notification_pr_reviewed_approved() -> None:
    """Test notification for PR approved review."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_result=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="reviewer",
        event_type="pr_reviewed",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "state": "APPROVED",
            "pr_author": "contributor",
        },
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is True
    assert len(discord_writer.dms_sent) == 1
    assert "PR Approved" in discord_writer.dms_sent[0][1]
    assert "reviewer" in discord_writer.dms_sent[0][1]


def test_send_notification_pr_reviewed_comment() -> None:
    """Comment-only reviews never DM, even when pr_review_comment is true."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="reviewer",
        event_type="pr_reviewed",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "state": "COMMENT",
            "pr_author": "contributor",
            "review_id": 9001,
            "title": "Fix onboarding validation",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )

    assert result is False
    assert discord_writer.dms_sent == []


def test_send_notification_skips_self_review_comment() -> None:
    """PR author replies show up as COMMENTED reviews — do not DM them as reviewer."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "Sashang-debug"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="Sashang-debug",
        event_type="pr_reviewed",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 51,
            "state": "COMMENTED",
            "pr_author": "sashang-debug",  # case differs from github_user
            "review_id": 4999427982,
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE-Org"
    )

    assert result is False
    assert discord_writer.dms_sent == []


_OWN_ACTION_EVENTS = [
    ("issue_assigned", "assigned_by", {"issue_number": 7, "title": "Fix login"}, {"issue_assignment": True}),
    ("pr_closed", "closed_by", {"pr_number": 8, "pr_author": "alice"}, {"pr_closed": True}),
    ("pr_reopened", "reopened_by", {"pr_number": 8, "pr_author": "alice"}, {"pr_reopened": True}),
    ("issue_reopened", "reopened_by", {"issue_number": 7, "assignee": "alice"}, {"issue_reopened": True}),
]


@pytest.mark.parametrize(("event_type", "actor_key", "payload", "flags"), _OWN_ACTION_EVENTS)
def test_send_notification_skips_recipients_own_action(event_type, actor_key, payload, flags) -> None:
    """Assigning yourself or closing/reopening your own PR or issue must not DM you."""
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "discord123", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, **flags)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type=event_type,
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={**payload, actor_key: "Alice"},  # login casing differs
    )

    result = send_notification_for_event(event, storage, discord_writer, policy, config, "AOSSIE")

    assert result is False
    assert discord_writer.dms_sent == []
    assert storage.audit_events == []


@pytest.mark.parametrize(("event_type", "actor_key", "payload", "flags"), _OWN_ACTION_EVENTS)
def test_send_notification_for_someone_elses_action(event_type, actor_key, payload, flags) -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "discord123", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, **flags)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type=event_type,
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={**payload, actor_key: "mentor"},
    )

    result = send_notification_for_event(event, storage, discord_writer, policy, config, "AOSSIE")

    assert result is True
    assert len(discord_writer.dms_sent) == 1


def test_send_notification_pr_reviewed_comment_disabled() -> None:
    """Test that COMMENT reviews are skipped when pr_review_comment is false."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_comment=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="reviewer",
        event_type="pr_reviewed",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "state": "COMMENT",
            "pr_author": "contributor",
            "review_id": 9001,
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_pr_reviewed_comment_dedupe() -> None:
    """Test that duplicate COMMENT review notifications are not sent."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    storage.notifications_sent.add(
        "pr_reviewed:test-repo:456:contributor:reviewer:COMMENT"
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="reviewer",
        event_type="pr_reviewed",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "state": "COMMENT",
            "pr_author": "contributor",
            "review_id": 9001,
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_pr_review_comment_coalesces_multiple_review_ids_from_same_reviewer() -> None:
    """Comment-only reviews are hard-disabled; no DMs even across many review_ids."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    def _event(review_id: int) -> ContributionEvent:
        return ContributionEvent(
            github_user="coderabbitai[bot]",
            event_type="pr_reviewed",
            repo="Gitcord-GithubDiscordBot",
            created_at=datetime.now(UTC),
            payload={
                "pr_number": 56,
                "state": "COMMENTED",
                "pr_author": "contributor",
                "review_id": review_id,
            },
        )

    assert send_notification_for_event(
        _event(1001), storage, discord_writer, policy, config, "AOSSIE-Org"
    ) is False
    assert send_notification_for_event(
        _event(1002), storage, discord_writer, policy, config, "AOSSIE-Org"
    ) is False
    assert discord_writer.dms_sent == []


def test_changes_requested_coalesces_multiple_reviews_from_same_reviewer() -> None:
    """Many CHANGES_REQUESTED rounds / messages from one reviewer → one DM."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_result=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    def _event(review_id: int) -> ContributionEvent:
        return ContributionEvent(
            github_user="mentor1",
            event_type="pr_reviewed",
            repo="Gitcord-GithubDiscordBot",
            created_at=datetime.now(UTC),
            payload={
                "pr_number": 56,
                "state": "CHANGES_REQUESTED",
                "pr_author": "contributor",
                "review_id": review_id,
            },
        )

    assert send_notification_for_event(
        _event(2001), storage, discord_writer, policy, config, "AOSSIE-Org"
    )
    assert send_notification_for_event(
        _event(2002), storage, discord_writer, policy, config, "AOSSIE-Org"
    ) is False
    assert len(discord_writer.dms_sent) == 1
    assert "Changes Requested" in discord_writer.dms_sent[0][1]


@pytest.mark.parametrize(("reviewer", "expected_dms"), [("mentor1", 2), ("coderabbitai[bot]", 1)])
def test_changes_requested_again_after_new_commits(reviewer: str, expected_dms: int) -> None:
    """A person's second round on new commits sends a DM; a bot's does not."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "contributor"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_result=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    for review_id, commit_id in [(1, "aaa"), (2, "aaa"), (3, "bbb")]:
        event = ContributionEvent(
            github_user=reviewer,
            event_type="pr_reviewed",
            repo="test-repo",
            created_at=datetime.now(UTC),
            payload={
                "pr_number": 56,
                "state": "CHANGES_REQUESTED",
                "pr_author": "contributor",
                "review_id": review_id,
                "commit_id": commit_id,
            },
        )
        send_notification_for_event(event, storage, discord_writer, policy, config, "test-org")

    assert len(discord_writer.dms_sent) == expected_dms


def test_build_dedupe_key_comment_reviews_ignore_review_id() -> None:
    base = {
        "pr_number": 56,
        "state": "COMMENT",
        "pr_author": "contributor",
    }
    e1 = ContributionEvent(
        github_user="coderabbitai[bot]",
        event_type="pr_reviewed",
        repo="r",
        created_at=datetime.now(UTC),
        payload={**base, "review_id": 1},
    )
    e2 = ContributionEvent(
        github_user="coderabbitai[bot]",
        event_type="pr_reviewed",
        repo="r",
        created_at=datetime.now(UTC),
        payload={**base, "review_id": 2, "state": "COMMENTED"},
    )
    key1 = _build_dedupe_key(e1, "contributor")
    key2 = _build_dedupe_key(e2, "contributor")
    assert key1 == key2
    assert key1 == "pr_reviewed:r:56:contributor:coderabbitai[bot]:COMMENT"


def test_send_notification_channel_mode() -> None:
    """Test that notifications can be sent to a channel instead of DM."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True, channel_id="channel123")
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )
    
    assert result is True
    assert len(discord_writer.messages_sent) == 1
    assert discord_writer.messages_sent[0][0] == "channel123"
    assert len(discord_writer.dms_sent) == 0


def test_send_notification_channel_failure_does_not_dedupe() -> None:
    """Regression: a False return from the channel adapter must propagate so the
    engine does not mark a never-delivered notification as sent.

    The DiscordApiAdapter returns False when create_message returns None (429,
    404, 403, httpx transport errors). Before the fix _send_discord_notification
    discarded that bool in the channel branch and unconditionally returned True,
    so the dedupe row went in and the next sync's retry never happened.
    """

    class FailingChannelWriter(MockDiscordWriter):
        def send_message(self, channel_id: str, content: str) -> bool:
            # Record the attempt but report failure the way the real adapter would
            # on a non-raising 429/5xx response.
            self.messages_sent.append((channel_id, content))
            self.message_embeds.append(None)
            return False

    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = FailingChannelWriter()
    config = NotificationConfig(
        enabled=True, issue_assignment=True, channel_id="channel123"
    )
    policy = MutationPolicy(
        mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True
    )

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "test-org"
    )

    # The send was attempted.
    assert len(discord_writer.messages_sent) == 1
    assert discord_writer.messages_sent[0][0] == "channel123"
    # But the adapter said no, so the dispatcher must report failure.
    assert result is False
    # And must not pollute dedupe or audit — otherwise the retry never fires.
    assert storage.notifications_sent == set()
    assert storage.audit_events == []


def test_send_notification_audit_logging() -> None:
    """Test that notifications are audited."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Test"},
    )
    
    send_notification_for_event(event, storage, discord_writer, policy, config, "test-org")
    
    assert len(storage.audit_events) == 1
    audit = storage.audit_events[0]
    assert audit["event_type"] == "github_notification_sent"
    assert audit["context"]["github_user"] == "alice"
    assert audit["context"]["discord_user_id"] == "discord123"
    assert audit["context"]["event_type"] == "issue_assigned"
    assert audit["context"]["notification_type"] == "dm"


def test_send_notification_issue_reopened() -> None:
    """Test notification for issue reopened."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_reopened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 123,
            "title": "Improve onboarding",
            "assignee": "alice",
            "repository": "Gitcord",
            "html_url": "https://github.com/AOSSIE/Gitcord/issues/123",
            "reopened_at": "2024-06-26T10:30:00Z",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is True
    assert len(discord_writer.dms_sent) == 1
    assert "Issue Reopened" in discord_writer.dms_sent[0][1]
    assert "123" in discord_writer.dms_sent[0][1]
    assert "Improve onboarding" in discord_writer.dms_sent[0][1]


def test_send_notification_pr_reopened() -> None:
    """Test notification for PR reopened."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord456", "github_user": "bob"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_reopened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="bob",
        event_type="pr_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "title": "Improve onboarding validation",
            "pr_author": "bob",
            "repository": "Gitcord",
            "html_url": "https://github.com/AOSSIE/Gitcord/pull/456",
            "reopened_at": "2024-06-26T11:00:00Z",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is True
    assert len(discord_writer.dms_sent) == 1
    assert "PR Reopened" in discord_writer.dms_sent[0][1]
    assert "456" in discord_writer.dms_sent[0][1]
    assert "Improve onboarding validation" in discord_writer.dms_sent[0][1]


def test_issue_reopened_disabled() -> None:
    """Test that issue_reopened notifications are skipped when disabled."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_reopened=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 123,
            "title": "Improve onboarding",
            "assignee": "alice",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_pr_reopened_disabled() -> None:
    """Test that pr_reopened notifications are skipped when disabled."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord456", "github_user": "bob"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_reopened=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="bob",
        event_type="pr_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "title": "Improve onboarding validation",
            "pr_author": "bob",
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_issue_reopened_dedupe() -> None:
    """Test that duplicate issue_reopened notifications are not sent."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_reopened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="alice",
        event_type="issue_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 123,
            "title": "Improve onboarding",
            "assignee": "alice",
            "reopened_at": "2024-06-26T10:30:00Z",
        },
    )
    storage.notifications_sent.add(_build_dedupe_key(event, "alice"))

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_pr_reopened_dedupe() -> None:
    """Test that duplicate pr_reopened notifications are not sent."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord456", "github_user": "bob"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_reopened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="bob",
        event_type="pr_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "pr_number": 456,
            "title": "Improve onboarding validation",
            "pr_author": "bob",
            "reopened_at": "2024-06-26T11:00:00Z",
        },
    )
    storage.notifications_sent.add(_build_dedupe_key(event, "bob"))

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_issue_reopened_without_assignee() -> None:
    """Test that issue_reopened notifications are skipped for unassigned issues."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "discord123", "github_user": "alice"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_reopened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    event = ContributionEvent(
        github_user="",
        event_type="issue_reopened",
        repo="Gitcord",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 123,
            "title": "Improve onboarding",
            "assignee": None,  # No assignee
        },
    )

    result = send_notification_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE"
    )

    assert result is False
    assert len(discord_writer.dms_sent) == 0


def test_pr_opened_channel_notification_posts_to_mapped_channel() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_opened",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"pr_number": 42, "title": "Test PR"},
    )

    result = send_pr_opened_channel_notification(
        event,
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is True
    assert len(discord_writer.messages_sent) == 1
    channel_id, message = discord_writer.messages_sent[0]
    assert channel_id == "1465995983791063140"
    assert message == ""
    embeds = discord_writer.message_embeds[0]
    assert embeds and embeds[0]["color"] == 0xE3B341
    assert "title" not in embeds[0]
    desc = embeds[0]["description"]
    assert "PR 42: [Gitcord-GithubDiscordBot](" in desc
    assert "Created by @alice (<@999>)" in desc
    assert "pull/42" in desc
    assert "/link" not in message


def test_pr_opened_channel_notification_skips_unmapped_repo() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_opened",
        repo="EduAid",
        created_at=datetime.now(UTC),
        payload={"pr_number": 1, "title": "Other"},
    )

    result = send_pr_opened_channel_notification(
        event,
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is False
    assert discord_writer.messages_sent == []


def _pr_opened_event(*, github_user: str = "alice", repo: str = "Gitcord-GithubDiscordBot") -> ContributionEvent:
    return ContributionEvent(
        github_user=github_user,
        event_type="pr_opened",
        repo=repo,
        created_at=datetime.now(UTC),
        payload={"pr_number": 42, "title": "Test PR"},
    )


def test_pr_opened_channel_notification_skips_when_pr_opened_disabled() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_channel_notification(
        _pr_opened_event(),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is False
    assert discord_writer.messages_sent == []


def test_pr_opened_channel_notification_skips_bots() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_channel_notification(
        _pr_opened_event(github_user="dependabot[bot]"),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is False
    assert discord_writer.messages_sent == []


def test_pr_opened_channel_notification_posts_unverified_author() -> None:
    storage = MockStorage()
    storage.verified_mappings = []
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_channel_notification(
        _pr_opened_event(github_user="stranger"),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is True
    assert len(discord_writer.messages_sent) == 1
    _, message = discord_writer.messages_sent[0]
    assert "If you are `stranger`, please use `/link stranger`" in message
    embeds = discord_writer.message_embeds[0]
    assert embeds and embeds[0]["color"] == 0xE3B341
    desc = embeds[0]["description"]
    assert "PR 42: [Gitcord-GithubDiscordBot](" in desc
    assert "Created by @stranger" in desc
    assert "<@" not in desc


def test_pr_opened_channel_notification_skips_duplicate() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    storage.notifications_sent.add(
        "pr_opened_channel:Gitcord-GithubDiscordBot:42:1465995983791063140"
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_channel_notification(
        _pr_opened_event(),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is False
    assert discord_writer.messages_sent == []


def test_pr_opened_channel_notification_skips_when_discord_mutations_disallowed() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.DRY_RUN, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_channel_notification(
        _pr_opened_event(),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is False
    assert discord_writer.messages_sent == []
    assert policy.allow_discord_mutations is False


def test_pr_opened_channel_notification_tracks_message_id() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    assert send_pr_opened_channel_notification(
        _pr_opened_event(),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )
    tracked = storage.get_pr_channel_announcement("Gitcord-GithubDiscordBot", 42)
    assert tracked is not None
    assert tracked["channel_id"] == "1465995983791063140"
    assert tracked["message_id"]
    assert tracked["status"] == "open"


def test_update_pr_channel_announcement_edits_on_merge() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        pr_number=42,
        channel_id="chan-1",
        message_id="msg-9",
        pr_title="Test PR",
        author_github="alice",
        status="open",
    )
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_merged",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"pr_number": 42, "title": "Test PR", "merged_by": "mentor1"},
    )

    assert update_pr_channel_announcement_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE-Org"
    )
    assert len(discord_writer.messages_edited) == 1
    channel_id, message_id, content, embeds = discord_writer.messages_edited[0]
    assert channel_id == "chan-1"
    assert message_id == "msg-9"
    assert content == ""
    assert embeds
    assert embeds[0]["color"] == 0x1A7F37
    assert "title" not in embeds[0]
    assert "Merged:" not in embeds[0]["description"]
    assert "Merged by @mentor1" in embeds[0]["description"]
    assert "PR 42: [Gitcord-GithubDiscordBot](" in embeds[0]["description"]
    assert storage.get_pr_channel_announcement("Gitcord-GithubDiscordBot", 42)["status"] == "merged"


def test_update_pr_channel_announcement_merge_does_not_blame_author() -> None:
    """Missing merged_by must not attribute the merge to the PR author."""
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="OrgExplorer",
        pr_number=214,
        channel_id="chan-org",
        message_id="msg-org",
        pr_title="feat: add organization filter",
        author_github="jikrana1",
        status="open",
    )
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="jikrana1",
        event_type="pr_merged",
        repo="OrgExplorer",
        created_at=datetime.now(UTC),
        payload={"pr_number": 214, "title": "feat: add organization filter"},
    )

    assert update_pr_channel_announcement_for_event(
        event, storage, discord_writer, policy, config, "AOSSIE-Org"
    )
    embeds = discord_writer.messages_edited[0][3]
    assert embeds
    desc = embeds[0]["description"]
    assert "Merged by" not in desc
    assert "Merged by @jikrana1" not in desc
    assert "Merged on " in desc or desc.splitlines()[1] == "Merged"
    assert "Created by @jikrana1" in desc


def test_update_pr_channel_announcement_edits_on_close() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="MiniChain",
        pr_number=7,
        channel_id="chan-2",
        message_id="msg-2",
        pr_title="WIP",
        author_github="bob",
        status="open",
    )
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="pr_closed",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 7, "title": "WIP", "closed_by": "bob"},
    )

    assert update_pr_channel_announcement_for_event(
        event, storage, discord_writer, policy, config, "StabilityNexus"
    )
    assert len(discord_writer.messages_edited) == 1
    embeds = discord_writer.messages_edited[0][3]
    assert embeds
    assert embeds[0]["color"] == 0xCF222E
    assert "title" not in embeds[0]
    assert "Closed:" not in embeds[0]["description"]
    assert "Closed by @bob" in embeds[0]["description"]


def test_update_pr_channel_announcement_reopened() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.verified_mappings = [{"github_user": "bob", "discord_user_id": "d-bob"}]
    storage.save_pr_channel_announcement(
        repo="MiniChain",
        pr_number=7,
        channel_id="chan-2",
        message_id="msg-2",
        pr_title="WIP",
        author_github="bob",
        status="closed",
    )
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="pr_reopened",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 7, "title": "WIP"},
    )

    assert update_pr_channel_announcement_for_event(
        event, storage, discord_writer, policy, config, "StabilityNexus"
    )
    assert len(discord_writer.messages_edited) == 1
    edited_msg = discord_writer.messages_edited[0][2]
    embeds = discord_writer.messages_edited[0][3]
    assert edited_msg == ""
    assert embeds and embeds[0]["color"] == 0xE3B341
    desc = embeds[0]["description"]
    assert "PR 7: [MiniChain](" in desc
    assert "WIP" in desc
    assert "Created by @bob (<@d-bob>)" in desc


def test_update_pr_channel_announcement_reopened_fallback() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="MiniChain",
        pr_number=7,
        channel_id="chan-2",
        message_id="msg-2",
        pr_title="TrackedTitle",
        author_github="bob",
        status="closed",
    )
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="pr_reopened",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 7},  # No title here
    )

    assert update_pr_channel_announcement_for_event(
        event, storage, discord_writer, policy, config, "StabilityNexus"
    )
    assert len(discord_writer.messages_edited) == 1
    embeds = discord_writer.messages_edited[0][3]
    assert embeds
    assert "TrackedTitle" in embeds[0]["description"]
    assert "title" not in embeds[0]


def test_update_pr_channel_announcement_close_reopen_close() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="MiniChain",
        pr_number=7,
        channel_id="chan-2",
        message_id="msg-2",
        pr_title="WIP",
        author_github="bob",
        status="open",
    )
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    close_event1 = ContributionEvent(
        github_user="bob",
        event_type="pr_closed",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 7, "closed_by": "bob"},
    )
    assert update_pr_channel_announcement_for_event(close_event1, storage, discord_writer, policy, config, "test")
    assert storage.get_pr_channel_announcement("MiniChain", 7)["status"] == "closed"
    
    reopen_event = ContributionEvent(
        github_user="bob",
        event_type="pr_reopened",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 7},
    )
    assert update_pr_channel_announcement_for_event(reopen_event, storage, discord_writer, policy, config, "test")
    assert storage.get_pr_channel_announcement("MiniChain", 7)["status"] == "open"

    close_event2 = ContributionEvent(
        github_user="bob",
        event_type="pr_closed",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 7, "closed_by": "bob"},
    )
    assert update_pr_channel_announcement_for_event(close_event2, storage, discord_writer, policy, config, "test")
    assert storage.get_pr_channel_announcement("MiniChain", 7)["status"] == "closed"
    
    assert len(discord_writer.messages_edited) == 3


def test_update_pr_channel_announcement_skips_untracked_old_messages() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_merged",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"pr_number": 99, "title": "Old PR", "merged_by": "alice"},
    )

    assert (
        update_pr_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []


def test_update_pr_channel_announcement_releases_claim_when_status_mark_fails() -> None:
    """If Discord edit succeeds but status persistence fails, release claim for retry."""
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        pr_number=42,
        channel_id="chan-1",
        message_id="msg-9",
        pr_title="Test PR",
        author_github="alice",
        status="open",
    )

    def _boom(repo: str, pr_number: int, status: str) -> None:
        raise RuntimeError("db locked")

    storage.mark_pr_channel_announcement_status = _boom  # type: ignore[method-assign]
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_merged",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"pr_number": 42, "title": "Test PR", "merged_by": "mentor1"},
    )

    assert (
        update_pr_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert len(discord_writer.messages_edited) == 1
    dedupe_key = "pr_channel_lifecycle:Gitcord-GithubDiscordBot:42:merged"
    assert not storage.was_notification_sent(dedupe_key)
    # Status stayed open so a later sync can retry mark after claim release.
    assert storage.get_pr_channel_announcement("Gitcord-GithubDiscordBot", 42)["status"] == "open"


def test_update_pr_channel_announcement_releases_claim_when_audit_fails() -> None:
    """If audit appending fails, release claim for the closed event so reopen can still happen."""
    import pytest

    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    storage.save_pr_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        pr_number=42,
        channel_id="chan-1",
        message_id="msg-9",
        pr_title="Test PR",
        author_github="alice",
        status="open",
    )

    def _boom(*args, **kwargs) -> None:
        raise RuntimeError("audit failed")

    storage.append_audit_event = _boom  # type: ignore[method-assign]
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    # 1. Simulate pr_closed
    close_event = ContributionEvent(
        github_user="alice",
        event_type="pr_closed",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"pr_number": 42, "title": "Test PR", "closed_by": "mentor1"},
    )

    with pytest.raises(RuntimeError, match="audit failed"):
        update_pr_channel_announcement_for_event(
            close_event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )

    # Discord was edited and DB was marked closed, but dedupe was released.
    assert len(discord_writer.messages_edited) == 1
    assert discord_writer.messages_edited[0][2] == ""
    closed_embed = discord_writer.messages_edited[0][3][0]
    assert "title" not in closed_embed
    assert "PR 42: [Gitcord-GithubDiscordBot](" in closed_embed["description"]
    assert "Closed:" not in closed_embed["description"]
    assert "Closed 🔴" not in closed_embed["description"]
    assert (
        "pr_channel_lifecycle:Gitcord-GithubDiscordBot:42:closed"
        not in storage.notifications_sent
    )

    # 2. Simulate pr_reopened
    reopen_event = ContributionEvent(
        github_user="alice",
        event_type="pr_reopened",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"pr_number": 42, "title": "Test PR"},
    )

    # Even if audit fails again, the Discord edit happens and DB marks it reopened.
    with pytest.raises(RuntimeError, match="audit failed"):
        update_pr_channel_announcement_for_event(
            reopen_event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )

    assert len(discord_writer.messages_edited) == 2
    reopen_content, reopen_embeds = (
        discord_writer.messages_edited[1][2],
        discord_writer.messages_edited[1][3],
    )
    assert reopen_embeds and "title" not in reopen_embeds[0]
    assert "PR 42: [Gitcord-GithubDiscordBot](" in reopen_embeds[0]["description"]
    assert "Test PR" in reopen_embeds[0]["description"]
    assert reopen_embeds[0]["color"] == 0xE3B341
    # Unverified author → /link nudge stays in plain content.
    assert "/link" in reopen_content
    assert storage.get_pr_channel_announcement("Gitcord-GithubDiscordBot", 42)["status"] == "open"
    assert (
        "pr_channel_lifecycle:Gitcord-GithubDiscordBot:42:open"
        not in storage.notifications_sent
    )


def test_sqlite_pr_channel_announcement_roundtrip(tmp_path) -> None:
    storage = SqliteStorage(tmp_path / "state.db")
    storage.init_schema()
    storage.save_pr_channel_announcement(
        repo="RepoA",
        pr_number=3,
        channel_id="c1",
        message_id="m1",
        pr_title="Hello",
        author_github="alice",
    )
    row = storage.get_pr_channel_announcement("RepoA", 3)
    assert row is not None
    assert row["message_id"] == "m1"
    assert storage.get_pr_channel_announcement("RepoA", 4) is None
    storage.mark_pr_channel_announcement_status("RepoA", 3, "merged")
    assert storage.get_pr_channel_announcement("RepoA", 3)["status"] == "merged"


@pytest.mark.parametrize("event_type, status", [("pr_merged", "merged"), ("pr_closed", "closed")])
def test_mixed_case_pr_lifecycle_tracks_digest(tmp_path, event_type, status) -> None:
    storage = SqliteStorage(tmp_path)
    storage.init_schema()
    writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)
    now = datetime.now(UTC)
    opened_at = now - timedelta(hours=1)
    for repo, number, message_id in [
        ("RepoA", 3, "msg-3"),
        ("RepoA", 4, "msg-4"),
        ("RepoB", 3, "other-msg-3"),
    ]:
        storage.save_pr_channel_announcement(
            repo=repo, pr_number=number, channel_id="chan", message_id=message_id,
            pr_title="Test PR", author_github="alice", created_at=opened_at,
        )
    opened = ContributionEvent(
        github_user="alice", event_type="pr_opened", repo="RepoA",
        created_at=opened_at, payload={"pr_number": 3, "title": "Test PR"},
    )
    closed = ContributionEvent(
        github_user="alice", event_type=event_type, repo="repoa", created_at=now,
        payload={"pr_number": 3, "title": "Test PR", "merged_by": "mentor", "closed_by": "mentor"},
    )
    storage.record_contributions([opened, closed])

    assert update_pr_channel_announcement_for_event(
        closed, storage, writer, policy, config, "Org"
    )
    assert storage.get_pr_channel_announcement("REPOA", 3)["status"] == status
    assert storage.get_pr_channel_announcement("RepoA", 3)["repo"] == "RepoA"
    assert writer.messages_edited[0][:2] == ("chan", "msg-3")
    assert not update_pr_channel_announcement_for_event(
        closed, storage, writer, policy, config, "Org"
    )
    assert len(writer.messages_edited) == 1

    report = build_digest_report(
        storage, org="Org", period_start=now - timedelta(days=1),
        period_end=now, top_n=5,
    )
    assert report.attention.new_prs_still_open == 0
    assert report.attention.open_tracked_prs == 2
    assert {(pr.repo, pr.pr_number) for pr in report.attention.oldest_open} == {
        ("RepoA", 4), ("RepoB", 3),
    }

    if event_type == "pr_closed":
        reopened = ContributionEvent(
            github_user="alice", event_type="pr_reopened", repo="REPOA",
            created_at=now + timedelta(seconds=1), payload={"pr_number": 3, "title": "Test PR"},
        )
        assert update_pr_channel_announcement_for_event(
            reopened, storage, writer, policy, config, "Org"
        )
        assert storage.get_pr_channel_announcement("RepoA", 3)["status"] == "open"
        assert writer.messages_edited[-1][:2] == ("chan", "msg-3")


def test_mixed_case_ambiguous_pr_announcement_is_not_guessed(tmp_path, caplog) -> None:
    storage = SqliteStorage(tmp_path)
    storage.init_schema()
    for repo, message_id in [("RepoA", "original"), ("repoa", "duplicate")]:
        storage.save_pr_channel_announcement(
            repo=repo, pr_number=3, channel_id="chan", message_id=message_id,
            pr_title="PR", author_github="alice",
        )
    # Legacy duplicates may each track a real Discord message. Do not guess which
    # message a non-exact alias refers to or mark both messages after editing one.
    assert storage.get_pr_channel_announcement("REPOA", 3) is None
    assert "Ambiguous case-insensitive PR announcement" in caplog.text
    assert storage.get_pr_channel_announcement("RepoA", 3)["message_id"] == "original"
    assert storage.get_pr_channel_announcement("repoa", 3)["message_id"] == "duplicate"

    writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)
    merged = ContributionEvent(
        github_user="alice", event_type="pr_merged", repo="REPOA",
        created_at=datetime.now(UTC), payload={"pr_number": 3, "title": "PR", "merged_by": "mentor"},
    )
    assert not update_pr_channel_announcement_for_event(
        merged, storage, writer, policy, config, "Org"
    )
    assert writer.messages_edited == []
    assert storage.count_pr_channel_announcements() == 2

    merged = replace(merged, repo="RepoA")
    assert update_pr_channel_announcement_for_event(
        merged, storage, writer, policy, config, "Org"
    )
    assert [edit[:2] for edit in writer.messages_edited] == [("chan", "original")]
    assert storage.get_pr_channel_announcement("RepoA", 3)["status"] == "merged"
    assert storage.get_pr_channel_announcement("repoa", 3)["status"] == "open"


def _issue_opened_event(
    *,
    github_user: str = "alice",
    repo: str = "Gitcord-GithubDiscordBot",
    issue_number: int = 7,
    title: str = "Fix docs",
    assignee: str | None = None,
    assignees: list[str] | None = None,
    labels: list[str] | None = None,
) -> ContributionEvent:
    payload: dict = {
        "issue_number": issue_number,
        "title": title,
        "state": "open",
        "labels": list(labels or []),
    }
    logins = list(assignees or [])
    if assignee and assignee not in logins:
        logins.insert(0, assignee)
    if logins:
        payload["assignee"] = logins[0]
        payload["assignees"] = logins
    return ContributionEvent(
        github_user=github_user,
        event_type="issue_opened",
        repo=repo,
        created_at=datetime.now(UTC),
        payload=payload,
    )


def test_issue_opened_channel_notification_posts_with_assigned_none() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_channel_notification(
        _issue_opened_event(),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is True
    assert len(discord_writer.messages_sent) == 1
    channel_id, message = discord_writer.messages_sent[0]
    assert channel_id == "1465995983791063140"
    assert message == ""
    embeds = discord_writer.message_embeds[0]
    assert embeds and embeds[0]["color"] == 0xE3B341
    desc = embeds[0]["description"]
    assert "Issue 7: [Gitcord-GithubDiscordBot](" in desc
    assert "Created by @alice (<@999>)" in desc
    assert "Assigned to: None" in desc
    assert "Labels:" not in desc
    tracked = storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)
    assert tracked is not None
    assert tracked["status"] == "open"
    assert tracked["assignee_github"] is None


def test_issue_opened_channel_notification_includes_labels() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"}
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_opened=True)
    policy = MutationPolicy(
        mode=RunMode.ACTIVE,
        github_write_allowed=True,
        discord_write_allowed=True,
    )

    result = send_issue_opened_channel_notification(
        _issue_opened_event(labels=["enhancement", "good first issue"]),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "chan"},
        "AOSSIE-Org",
    )

    assert result is True
    desc = discord_writer.message_embeds[0][0]["description"]
    assert "Labels: `enhancement`, `good first issue`" in desc



def test_issue_opened_channel_notification_includes_existing_assignee() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_channel_notification(
        _issue_opened_event(assignee="bob"),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "chan"},
        "AOSSIE-Org",
    )

    assert result is True
    desc = discord_writer.message_embeds[0][0]["description"]
    assert "Assigned to: @bob (<@888>)" in desc
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob"


def test_issue_opened_channel_notification_includes_multiple_assignees() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
        {"discord_user_id": "777", "github_user": "carol"},
    ]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_channel_notification(
        _issue_opened_event(assignees=["bob", "carol"]),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "chan"},
        "AOSSIE-Org",
    )

    assert result is True
    desc = discord_writer.message_embeds[0][0]["description"]
    assert "Assigned to: @bob (<@888>), @carol (<@777>)" in desc
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob,carol"


def test_issue_opened_channel_notification_skips_when_disabled() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_opened=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    assert (
        send_issue_opened_channel_notification(
            _issue_opened_event(),
            storage,
            discord_writer,
            policy,
            config,
            {"Gitcord-GithubDiscordBot": "chan"},
            "AOSSIE-Org",
        )
        is False
    )
    assert discord_writer.messages_sent == []


def test_update_issue_channel_announcement_edits_on_assign() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs", "assigned_by": "mentor", "labels": ["enhancement"]},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    assert len(discord_writer.messages_edited) == 1
    channel_id, message_id, content, embeds = discord_writer.messages_edited[0]
    assert channel_id == "chan"
    assert message_id == "m42"
    assert content == ""
    assert embeds and embeds[0]["color"] == 0xE3B341
    desc = embeds[0]["description"]
    assert "Created by @alice (<@999>)" in desc
    assert "Assigned to: @bob (<@888>)" in desc
    assert "Labels: `enhancement`" in desc
    assert "Closed" not in desc
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob"


def test_update_issue_channel_announcement_edits_on_unassign() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "unassigned_by": "mentor",
            "unassigned_at": "2026-09-09T12:00:00Z",
        },
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    assert len(discord_writer.messages_edited) == 1
    content, embeds = discord_writer.messages_edited[0][2], discord_writer.messages_edited[0][3]
    assert content == ""
    desc = embeds[0]["description"]
    assert "Created by @alice (<@999>)" in desc
    assert "Assigned to: None" in desc
    assert "Closed" not in desc
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] is None


def test_update_issue_channel_announcement_adds_second_assignee() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
        {"discord_user_id": "777", "github_user": "carol"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="carol",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs", "assigned_by": "mentor"},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    desc = discord_writer.messages_edited[0][3][0]["description"]
    assert "Assigned to: @bob (<@888>), @carol (<@777>)" in desc
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob,carol"


def test_update_issue_channel_announcement_reassigns_to_someone_else() -> None:
    """Unassign current person then assign another → channel ends on the new assignee."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
        {"discord_user_id": "777", "github_user": "carol"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    assert update_issue_channel_announcement_for_event(
        ContributionEvent(
            github_user="bob",
            event_type="issue_unassigned",
            repo="Gitcord-GithubDiscordBot",
            created_at=datetime.now(UTC),
            payload={
                "issue_number": 7,
                "title": "Fix docs",
                "unassigned_at": "2026-09-09T12:00:00Z",
            },
        ),
        storage,
        discord_writer,
        policy,
        config,
        "AOSSIE-Org",
    )
    assert "Assigned to: None" in discord_writer.messages_edited[-1][3][0]["description"]

    assert update_issue_channel_announcement_for_event(
        ContributionEvent(
            github_user="carol",
            event_type="issue_assigned",
            repo="Gitcord-GithubDiscordBot",
            created_at=datetime.now(UTC),
            payload={"issue_number": 7, "title": "Fix docs"},
        ),
        storage,
        discord_writer,
        policy,
        config,
        "AOSSIE-Org",
    )
    assert "Assigned to: @carol (<@777>)" in discord_writer.messages_edited[-1][3][0]["description"]
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "carol"


def test_update_issue_channel_announcement_assign_unassign_reassign_same_user() -> None:
    """Same assignee after unassign must update Discord again (claim released)."""
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    assign = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs"},
    )
    unassign = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "unassigned_at": "2026-09-09T12:00:00Z",
        },
    )
    reassign = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs"},
    )

    assert update_issue_channel_announcement_for_event(
        assign, storage, discord_writer, policy, config, "AOSSIE-Org"
    )
    assert "Assigned to: @bob (<@888>)" in discord_writer.messages_edited[-1][3][0]["description"]
    assert "issue_channel_assign:Gitcord-GithubDiscordBot:7:bob" not in storage.notifications_sent

    assert update_issue_channel_announcement_for_event(
        unassign, storage, discord_writer, policy, config, "AOSSIE-Org"
    )
    assert "Assigned to: None" in discord_writer.messages_edited[-1][3][0]["description"]

    assert update_issue_channel_announcement_for_event(
        reassign, storage, discord_writer, policy, config, "AOSSIE-Org"
    )
    assert "Assigned to: @bob (<@888>)" in discord_writer.messages_edited[-1][3][0]["description"]
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob"
    assert len(discord_writer.messages_edited) == 3


def test_update_issue_channel_announcement_unassign_keeps_remaining() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
        {"discord_user_id": "777", "github_user": "carol"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob,carol",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "unassigned_at": "2026-09-09T12:00:00Z",
        },
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    desc = discord_writer.messages_edited[0][3][0]["description"]
    assert "Assigned to: @carol (<@777>)" in desc
    assigned = desc.split("Assigned to:", 1)[1]
    assert "bob" not in assigned
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "carol"


def test_update_issue_channel_announcement_skips_unassign_mismatched_assignee() -> None:
    storage = MockStorage()
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="other",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs"},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob"


def test_update_issue_channel_announcement_skips_unassign_when_none() -> None:
    storage = MockStorage()
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs"},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []


def test_update_issue_channel_announcement_skips_unassign_when_closed() -> None:
    storage = MockStorage()
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="closed",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs"},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []


def test_update_issue_channel_announcement_edits_on_close() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="mentor1",
        event_type="issue_closed",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "state": "closed",
            "closed_by": "mentor1",
        },
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    channel_id, message_id, content, embeds = discord_writer.messages_edited[0]
    assert channel_id == "chan"
    assert message_id == "m42"
    assert content == ""
    assert embeds
    assert embeds[0]["color"] == 0xCF222E
    assert "title" not in embeds[0]
    assert "Closed:" not in embeds[0]["description"]
    assert "**Opened by:**" not in embeds[0]["description"]
    assert "**Assigned to:**" not in (embeds[0].get("description") or "")
    assert "Closed by @mentor1" in embeds[0]["description"]
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["status"] == "closed"


def test_update_issue_channel_announcement_close_omits_opened_and_assigned() -> None:
    storage = MockStorage()
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_closed",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs", "closed_by": "alice"},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    content, embeds = discord_writer.messages_edited[0][2], discord_writer.messages_edited[0][3]
    assert content == ""
    assert embeds
    assert embeds[0]["color"] == 0xCF222E
    assert "title" not in embeds[0]
    assert "**Opened by:**" not in embeds[0]["description"]
    assert "**Assigned to:**" not in (embeds[0].get("description") or "")
    assert "Closed by @alice" in embeds[0]["description"]


def test_update_issue_channel_announcement_reopen_restores_opened_and_assigned() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="closed",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_reopened",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "assignee": "bob",
            "reopened_at": "2026-09-11T08:00:00Z",
        },
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is True
    )
    content, embeds = discord_writer.messages_edited[0][2], discord_writer.messages_edited[0][3]
    assert content == ""
    assert embeds and embeds[0]["color"] == 0xE3B341
    desc = embeds[0]["description"]
    assert "Issue 7: [Gitcord-GithubDiscordBot](" in desc
    assert "Created by @alice (<@999>)" in desc
    assert "Assigned to: @bob (<@888>)" in desc
    assert "Closed" not in desc
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["status"] == "open"


def test_update_issue_channel_announcement_skips_untracked() -> None:
    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 99, "title": "Old"},
    )
    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []


def test_sqlite_issue_channel_announcement_roundtrip(tmp_path) -> None:
    storage = SqliteStorage(tmp_path / "state.db")
    storage.init_schema()
    storage.save_issue_channel_announcement(
        repo="RepoA",
        issue_number=9,
        channel_id="c1",
        message_id="m1",
        issue_title="Hello",
        author_github="alice",
        assignee_github=None,
    )
    row = storage.get_issue_channel_announcement("RepoA", 9)
    assert row is not None
    assert row["message_id"] == "m1"
    assert row["assignee_github"] is None
    storage.update_issue_channel_announcement("RepoA", 9, assignee_github="bob")
    assert storage.get_issue_channel_announcement("RepoA", 9)["assignee_github"] == "bob"
    storage.update_issue_channel_announcement("RepoA", 9, status="closed")
    assert storage.get_issue_channel_announcement("RepoA", 9)["status"] == "closed"


def test_issue_payload_includes_assignee_and_closed_by() -> None:
    from ghdcbot.adapters.github.rest import _issue_payload

    payload = _issue_payload(
        {
            "number": 1,
            "title": "T",
            "state": "closed",
            "labels": [{"name": "bug"}],
            "assignee": {"login": "bob"},
            "closed_by": {"login": "mentor1"},
        }
    )
    assert payload["assignee"] == "bob"
    assert payload["closed_by"] == "mentor1"


class MockGithubWriter:
    def __init__(self, *, succeed: bool = True) -> None:
        self.comments: list[tuple[str, str, int, str]] = []
        self.succeed = succeed

    def create_issue_comment(self, owner: str, repo: str, issue_number: int, body: str) -> bool:
        self.comments.append((owner, repo, issue_number, body))
        return self.succeed


def test_build_pr_opened_github_link_comment_format() -> None:
    body = _build_pr_opened_github_link_comment("alice", "https://discord.gg/invite")
    assert "### Link your account with Gitcord" in body
    assert "**@alice**" in body
    assert "https://discord.gg/invite" in body
    assert "`/link alice`" in body
    assert "`/verify-link alice`" in body
    assert "bio" in body.lower()
    assert "opening this PR" in body


def test_issue_opened_github_link_comment_posts_for_unverified() -> None:
    storage = MockStorage()
    storage.verified_mappings = []
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, issue_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_github_link_comment(
        _issue_opened_event(github_user="stranger", issue_number=77),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is True
    assert len(github_writer.comments) == 1
    owner, repo, number, body = github_writer.comments[0]
    assert owner == "AOSSIE-Org"
    assert repo == "Gitcord-GithubDiscordBot"
    assert number == 77
    assert "opening this issue" in body
    assert "/link stranger" in body
    assert "issue_opened_github_link:Gitcord-GithubDiscordBot:77" in storage.notifications_sent


def test_issue_opened_github_link_comment_skips_verified() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, issue_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_github_link_comment(
        _issue_opened_event(github_user="alice"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is False
    assert github_writer.comments == []


def test_issue_opened_github_link_comment_skips_when_disabled() -> None:
    storage = MockStorage()
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, issue_opened_github_comment=False)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_github_link_comment(
        _issue_opened_event(),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is False
    assert github_writer.comments == []


def test_pr_opened_github_link_comment_posts_for_unverified() -> None:
    storage = MockStorage()
    storage.verified_mappings = []
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_github_link_comment(
        _pr_opened_event(github_user="stranger"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is True
    assert len(github_writer.comments) == 1
    owner, repo, number, body = github_writer.comments[0]
    assert owner == "AOSSIE-Org"
    assert repo == "Gitcord-GithubDiscordBot"
    assert number == 42
    assert "/link stranger" in body
    assert "pr_opened_github_link:Gitcord-GithubDiscordBot:42" in storage.notifications_sent


@pytest.mark.parametrize(
    "mode, github_write_allowed",
    [
        (RunMode.ACTIVE, False),
        (RunMode.OBSERVER, True),
        (RunMode.DRY_RUN, True),
    ],
)
def test_opened_github_link_comments_respect_mutation_policy(mode, github_write_allowed) -> None:
    storage = MockStorage()
    storage.verified_mappings = []
    github_writer = MockGithubWriter()
    config = NotificationConfig(
        enabled=True,
        issue_opened_github_comment=True,
        pr_opened_github_comment=True,
    )
    policy = MutationPolicy(
        mode=mode, github_write_allowed=github_write_allowed, discord_write_allowed=True
    )

    issue_result = send_issue_opened_github_link_comment(
        _issue_opened_event(github_user="stranger", issue_number=77),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )
    pr_result = send_pr_opened_github_link_comment(
        _pr_opened_event(github_user="stranger"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert issue_result is False
    assert pr_result is False
    assert github_writer.comments == []
    assert storage.notifications_sent == set()


def test_pr_opened_github_link_comment_skips_verified() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_github_link_comment(
        _pr_opened_event(),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is False
    assert github_writer.comments == []


def test_pr_opened_github_link_comment_skips_bots() -> None:
    storage = MockStorage()
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_github_link_comment(
        _pr_opened_event(github_user="dependabot[bot]"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is False
    assert github_writer.comments == []


def test_pr_opened_github_link_comment_skips_without_invite() -> None:
    storage = MockStorage()
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_github_link_comment(
        _pr_opened_event(github_user="stranger"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        None,
    )

    assert result is False
    assert github_writer.comments == []


def test_pr_opened_github_link_comment_skips_duplicate() -> None:
    storage = MockStorage()
    storage.notifications_sent.add("pr_opened_github_link:Gitcord-GithubDiscordBot:42")
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_github_link_comment(
        _pr_opened_event(github_user="stranger"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is False
    assert github_writer.comments == []


def test_sanitize_discord_title_neutralizes_injection() -> None:
    dirty = "fix](https://evil.example) @everyone <@999> <@!888> <@&777> <#666> @here"
    clean = _sanitize_discord_title(dirty)
    assert "\\]" in clean
    assert "@everyone" not in clean
    assert "@\u200beveryone" in clean
    assert "@here" not in clean
    assert "<@" not in clean
    assert "<#" not in clean
    assert "<\u200b@" in clean
    assert "<\u200b#" in clean

    message = _build_pr_opened_channel_message(
        ContributionEvent(
            github_user="alice",
            event_type="pr_opened",
            repo="repo",
            created_at=datetime.now(UTC),
            payload={"pr_number": 7, "title": dirty},
        ),
        "AOSSIE-Org",
        "alice",
        None,
    )
    assert message is not None
    content, embeds = message
    blob = content + embeds[0]["description"]
    assert "](https://evil.example)" not in blob
    assert "https://github.com/AOSSIE-Org/repo/pull/7" in blob
    assert "@everyone" not in blob

    normal = _build_pr_opened_channel_message(
        ContributionEvent(
            github_user="alice",
            event_type="pr_opened",
            repo="repo",
            created_at=datetime.now(UTC),
            payload={"pr_number": 8, "title": "Normal title"},
        ),
        "AOSSIE-Org",
        "alice",
        "123",
    )
    assert normal is not None
    n_content, n_embeds = normal
    assert n_content == ""
    assert "Normal title" in n_embeds[0]["description"]
    assert "Created by @alice (<@123>)" in n_embeds[0]["description"]


def test_issue_channel_title_neutralizes_mentions_but_keeps_trusted_assignee() -> None:
    from ghdcbot.engine.notifications import _build_issue_channel_message

    msg_built = _build_issue_channel_message(
        github_org="AOSSIE-Org",
        repo="Repo",
        issue_number=1,
        title="Ping <@999> and <@&111>",
        author_github="alice",
        author_discord_id="222",
        assignees=[("bob", "333")],
        status="open",
        closed_by_github=None,
        include_link_nudge=False,
    )
    assert msg_built is not None
    msg, embeds = msg_built
    assert embeds and embeds[0]["color"] == 0xE3B341
    desc = embeds[0]["description"]
    assert "title" not in embeds[0]
    assert "<@" not in desc.split("Created by")[0]  # header must not raw-ping
    assert "Ping <\u200b@999>" in desc
    assert "Created by @alice (<@222>)" in desc
    assert "Assigned to: @bob (<@333>)" in desc
    assert msg == ""


def test_update_issue_channel_announcement_skips_assign_when_closed() -> None:
    storage = MockStorage()
    storage.verified_mappings = [
        {"discord_user_id": "999", "github_user": "alice"},
        {"discord_user_id": "888", "github_user": "bob"},
    ]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="closed",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={"issue_number": 7, "title": "Fix docs", "assigned_by": "mentor"},
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []
    tracked = storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)
    assert tracked is not None
    assert tracked["status"] == "closed"
    assert tracked["assignee_github"] is None


def test_update_issue_channel_announcement_skips_assign_when_payload_closed() -> None:
    """Missed close must not reopen the channel card via a late assign (payload state=closed)."""
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "888", "github_user": "bob"}]
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="open",  # tracked never got the close update
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "state": "closed",
            "assigned_by": "mentor",
        },
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] is None


def test_update_issue_channel_announcement_skips_unassign_when_payload_closed() -> None:
    storage = MockStorage()
    storage.save_issue_channel_announcement(
        repo="Gitcord-GithubDiscordBot",
        issue_number=7,
        channel_id="chan",
        message_id="m42",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github="bob",
        status="open",
    )
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 7,
            "title": "Fix docs",
            "state": "closed",
            "unassigned_at": "2026-09-11T08:00:00Z",
        },
    )

    assert (
        update_issue_channel_announcement_for_event(
            event, storage, discord_writer, policy, config, "AOSSIE-Org"
        )
        is False
    )
    assert discord_writer.messages_edited == []
    assert storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)["assignee_github"] == "bob"


def test_notification_sort_preserves_equal_timestamp_ingest_order() -> None:
    """Same-second unassign→assign must not be reordered by event_type alphabetically."""
    from ghdcbot.engine.orchestrator import _notification_event_sort_key

    ts = datetime(2026, 9, 11, 8, 0, 0, tzinfo=UTC)
    unassign = ContributionEvent(
        github_user="bob",
        event_type="issue_unassigned",
        repo="Repo",
        created_at=ts,
        payload={"issue_number": 1, "unassigned_at": ts.isoformat()},
    )
    assign = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Repo",
        created_at=ts,
        payload={"issue_number": 1},
    )
    # Timeline / ingest order: unassign then assign (reassignment).
    ordered = sorted([unassign, assign], key=_notification_event_sort_key)
    assert [e.event_type for e in ordered] == ["issue_unassigned", "issue_assigned"]
    # Opposite ingest order stays opposite (stable sort on equal created_at).
    ordered_rev = sorted([assign, unassign], key=_notification_event_sort_key)
    assert [e.event_type for e in ordered_rev] == ["issue_assigned", "issue_unassigned"]


def _status_after_same_second_close_and_reopen(tmp_path, state: str, event_types: list[str]) -> str:
    """Process both events at one timestamp and return the stored announcement status."""
    from ghdcbot.engine.orchestrator import _send_notifications_for_new_events

    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    storage.save_issue_channel_announcement(
        repo="Repo",
        issue_number=1,
        channel_id="chan",
        message_id="m1",
        issue_title="Fix docs",
        author_github="alice",
        assignee_github=None,
        status="closed",
    )
    ts = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
    events = [
        ContributionEvent("mentor", event_type, "Repo", ts, {"issue_number": 1, "state": state})
        for event_type in event_types
    ]
    discord_writer = MockDiscordWriter()
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    _send_notifications_for_new_events(
        events, storage, discord_writer, policy, NotificationConfig(enabled=True), "AOSSIE-Org"
    )
    _, _, _, embeds = discord_writer.messages_edited[-1]
    assert ("Closed" in embeds[0]["description"]) is (state == "closed")
    return storage.get_issue_channel_announcement("Repo", 1)["status"]


def test_same_second_reopen_and_close_ends_closed(tmp_path) -> None:
    status = _status_after_same_second_close_and_reopen(
        tmp_path, "closed", ["issue_closed", "issue_reopened"]
    )
    assert status == "closed"


def test_same_second_close_and_reopen_ends_open(tmp_path) -> None:
    status = _status_after_same_second_close_and_reopen(
        tmp_path, "open", ["issue_reopened", "issue_closed"]
    )
    assert status == "open"


def test_pr_opened_github_link_comment_concurrent_claim(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = _pr_opened_event(github_user="stranger")
    barrier = Barrier(2)
    results: list[bool] = []

    def _run() -> None:
        barrier.wait()
        results.append(
            send_pr_opened_github_link_comment(
                event,
                storage,
                github_writer,
                policy,
                config,
                "AOSSIE-Org",
                "https://discord.gg/hjUhu33uAn",
            )
        )

    threads = [Thread(target=_run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(results) == [False, True]
    assert len(github_writer.comments) == 1
    assert storage.was_notification_sent("pr_opened_github_link:Gitcord-GithubDiscordBot:42")


def test_pr_opened_github_link_comment_claim_storage_failure() -> None:
    storage = MockStorage()
    storage.claim_notification_sent = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("database is locked")
    )
    github_writer = MockGithubWriter()
    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_github_link_comment(
        _pr_opened_event(github_user="stranger"),
        storage,
        github_writer,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert result is False
    assert github_writer.comments == []


def test_link_comment_timeout_preserves_claim_prevents_duplicate(tmp_path) -> None:
    """Timeout after GitHub may have accepted must not create a duplicate /link comment."""
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    client = MagicMock()
    client.post.side_effect = httpx.TimeoutException(
        "timeout",
        request=httpx.Request("POST", "https://api.github.com/repos/o/r/issues/1/comments"),
    )
    adapter._client = client  # type: ignore[assignment]

    config = NotificationConfig(enabled=True, pr_opened_github_comment=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    event = _pr_opened_event(github_user="stranger")

    first = send_pr_opened_github_link_comment(
        event,
        storage,
        adapter,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )
    second = send_pr_opened_github_link_comment(
        event,
        storage,
        adapter,
        policy,
        config,
        "AOSSIE-Org",
        "https://discord.gg/hjUhu33uAn",
    )

    assert first is True
    assert second is False
    assert client.post.call_count == 1
    assert storage.was_notification_sent("pr_opened_github_link:Gitcord-GithubDiscordBot:42")


def test_batch_pr_opened_notifications_sent_oldest_first() -> None:
    """Batch sync must post channel PR-open notices in created_at order (not API newest-first)."""
    from ghdcbot.engine.orchestrator import _send_notifications_for_new_events

    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(
        mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True
    )
    channels = {"Gitcord-GithubDiscordBot": "1465995983791063140"}

    newer = ContributionEvent(
        github_user="alice",
        event_type="pr_opened",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime(2026, 8, 4, 18, 57, tzinfo=UTC),
        payload={"pr_number": 42, "title": "Week 11 remote config"},
    )
    older = ContributionEvent(
        github_user="alice",
        event_type="pr_opened",
        repo="Gitcord-GithubDiscordBot",
        created_at=datetime(2026, 8, 4, 18, 13, tzinfo=UTC),
        payload={"pr_number": 41, "title": "CI mock fix"},
    )

    # Newest-first (GitHub list order) — notifications should still post #41 then #42.
    events = [newer, older]
    _send_notifications_for_new_events(
        events,
        storage,
        discord_writer,
        policy,
        config,
        "AOSSIE-Org",
        channels,
    )

    # Notification pass must not mutate the caller's ingestion list.
    assert events[0] is newer
    assert events[1] is older
    assert events == [newer, older]

    assert len(discord_writer.messages_sent) == 2
    assert "PR 41:" in discord_writer.message_embeds[0][0]["description"]
    assert "PR 42:" in discord_writer.message_embeds[1][0]["description"]
    assert "title" not in discord_writer.message_embeds[0][0]
    assert "title" not in discord_writer.message_embeds[1][0]


def test_closed_issue_embed_title_omits_closed_prefix() -> None:
    """Bruno: one linked header in description; no Discord embed title."""
    from ghdcbot.engine.notifications import _build_issue_channel_message

    msg_built = _build_issue_channel_message(
        github_org="AOSSIE-Org",
        repo="Gitcord-GithubDiscordBot",
        issue_number=83,
        title="SQLite leak & Windows file locking",
        author_github="alice",
        author_discord_id=None,
        assignees=[],
        status="closed",
        closed_by_github="shubham5080",
        include_link_nudge=False,
    )
    assert msg_built is not None
    content, embeds = msg_built
    assert content == ""
    assert len(embeds) == 1
    assert "title" not in embeds[0]
    desc = embeds[0]["description"]
    assert "Closed:" not in desc
    assert "Closed by @shubham5080" in desc
    assert "Issue 83: [Gitcord-GithubDiscordBot](" in desc
    assert embeds[0]["color"] == 0xCF222E


def test_pr_lifecycle_embed_titles_omit_status_prefix() -> None:
    """Bruno: Merged/Closed appear only as timeline lines, not as a second title."""
    from ghdcbot.engine.notifications import _build_pr_lifecycle_channel_message

    merged_event = ContributionEvent(
        github_user="alice",
        event_type="pr_merged",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 10, "title": "Add filters", "merged_by": "mentor1"},
    )
    merged_built = _build_pr_lifecycle_channel_message(
        merged_event,
        "StabilityNexus",
        status="merged",
        actor_github="mentor1",
        tracked={"pr_title": "Add filters"},
    )
    assert merged_built is not None
    _, merged_embeds = merged_built
    assert "title" not in merged_embeds[0]
    assert "Merged:" not in merged_embeds[0]["description"]
    assert "Merged by @mentor1" in merged_embeds[0]["description"]
    assert merged_embeds[0]["color"] == 0x1A7F37
    assert "PR 10: [MiniChain](" in merged_embeds[0]["description"]

    closed_event = ContributionEvent(
        github_user="bob",
        event_type="pr_closed",
        repo="MiniChain",
        created_at=datetime.now(UTC),
        payload={"pr_number": 11, "title": "WIP", "closed_by": "bob"},
    )
    closed_built = _build_pr_lifecycle_channel_message(
        closed_event,
        "StabilityNexus",
        status="closed",
        actor_github="bob",
        tracked={"pr_title": "WIP"},
    )
    assert closed_built is not None
    _, closed_embeds = closed_built
    assert "title" not in closed_embeds[0]
    assert "Closed:" not in closed_embeds[0]["description"]
    assert "Closed by @bob" in closed_embeds[0]["description"]
    assert closed_embeds[0]["color"] == 0xCF222E
    assert "PR 11: [MiniChain](" in closed_embeds[0]["description"]


def test_announcement_date_normalizes_offset_datetimes_to_utc() -> None:
    """Offset-aware ISO strings must use the UTC calendar date, not the local date."""
    from ghdcbot.engine.notifications import _announcement_date

    assert _announcement_date("2026-09-10") == "2026-09-10"
    assert _announcement_date("2026-09-10T00:30:00+05:30") == "2026-09-09"
    assert _announcement_date("2026-09-10T22:00:00Z") == "2026-09-10"
    assert _announcement_date(datetime(2026, 9, 10, 0, 30, tzinfo=UTC)) == "2026-09-10"


def test_pr_open_to_merge_preserves_source_created_at() -> None:
    """Lifecycle merge embed must show the PR open date stored at announcement time."""
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True, update_pr_channel_on_lifecycle=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    opened_at = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    merged_at = datetime(2026, 9, 13, 15, 0, tzinfo=UTC)

    assert send_pr_opened_channel_notification(
        ContributionEvent(
            github_user="alice",
            event_type="pr_opened",
            repo="Gitcord-GithubDiscordBot",
            created_at=opened_at,
            payload={"pr_number": 42, "title": "P1"},
        ),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "chan-1"},
        "AOSSIE-Org",
    )
    tracked = storage.get_pr_channel_announcement("Gitcord-GithubDiscordBot", 42)
    assert tracked is not None
    assert "2026-08-10" in str(tracked["created_at"])

    assert update_pr_channel_announcement_for_event(
        ContributionEvent(
            github_user="alice",
            event_type="pr_merged",
            repo="Gitcord-GithubDiscordBot",
            created_at=merged_at,
            payload={"pr_number": 42, "title": "P1", "merged_by": "mentor1"},
        ),
        storage,
        discord_writer,
        policy,
        config,
        "AOSSIE-Org",
    )
    desc = discord_writer.messages_edited[-1][3][0]["description"]
    assert "Created by @alice on 2026-08-10" in desc
    assert "Merged by @mentor1 on 2026-09-13" in desc


def test_issue_open_to_close_preserves_source_created_at() -> None:
    """Lifecycle close embed must use tracked issue creation time (payload lacks it)."""
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(
        enabled=True, issue_opened=True, update_issue_channel_on_lifecycle=True
    )
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
    opened_at = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    closed_at = datetime(2026, 9, 13, 15, 0, tzinfo=UTC)

    assert send_issue_opened_channel_notification(
        ContributionEvent(
            github_user="alice",
            event_type="issue_opened",
            repo="Gitcord-GithubDiscordBot",
            created_at=opened_at,
            payload={"issue_number": 7, "title": "Bug", "labels": []},
        ),
        storage,
        discord_writer,
        policy,
        config,
        {"Gitcord-GithubDiscordBot": "chan-1"},
        "AOSSIE-Org",
    )
    tracked = storage.get_issue_channel_announcement("Gitcord-GithubDiscordBot", 7)
    assert tracked is not None
    assert "2026-08-10" in str(tracked["created_at"])

    assert update_issue_channel_announcement_for_event(
        ContributionEvent(
            github_user="mentor1",
            event_type="issue_closed",
            repo="Gitcord-GithubDiscordBot",
            created_at=closed_at,
            payload={"issue_number": 7, "title": "Bug", "closed_by": "mentor1"},
        ),
        storage,
        discord_writer,
        policy,
        config,
        "AOSSIE-Org",
    )
    desc = discord_writer.messages_edited[-1][3][0]["description"]
    assert "Created by @alice (<@999>) on 2026-08-10" in desc
    assert "Closed by @mentor1 on 2026-09-13" in desc


def test_sqlite_save_channel_announcement_persists_source_created_at(tmp_path) -> None:
    storage = SqliteStorage(tmp_path / "state.db")
    storage.init_schema()
    opened_at = datetime(2026, 8, 10, 12, 0, tzinfo=UTC)
    storage.save_pr_channel_announcement(
        repo="RepoA",
        pr_number=1,
        channel_id="c1",
        message_id="m1",
        pr_title="Hello",
        author_github="alice",
        created_at=opened_at,
    )
    row = storage.get_pr_channel_announcement("RepoA", 1)
    assert row is not None
    assert row["created_at"].startswith("2026-08-10T12:00:00")

    storage.save_issue_channel_announcement(
        repo="RepoA",
        issue_number=2,
        channel_id="c1",
        message_id="m2",
        issue_title="Issue",
        author_github="bob",
        created_at="2026-07-01T09:00:00Z",
    )
    issue_row = storage.get_issue_channel_announcement("RepoA", 2)
    assert issue_row is not None
    assert issue_row["created_at"].startswith("2026-07-01T09:00:00")


def test_notification_message_title_sanitization() -> None:
    """Ensure issue and PR titles with mass mentions and markdown links are sanitized in all templates."""
    malicious_title = "@everyone Urgent Security Fix [Click Here](https://evil.example) & @here"
    
    # 1. issue_assigned
    event_issue = ContributionEvent(
        event_type="issue_assigned",
        repo="Gitcord",
        github_user="testuser",
        created_at=datetime.now(UTC),
        payload={"issue_number": 42, "title": malicious_title, "assigned_by": "mentor"},
    )
    msg_issue = _build_notification_message(event_issue, "issue_assigned", "AOSSIE-Org", "testuser")
    assert msg_issue is not None
    assert "@everyone" not in msg_issue
    assert "@here" not in msg_issue
    assert "\\[Click Here\\]" in msg_issue

    # 2. pr_review_requested
    event_review_req = ContributionEvent(
        event_type="pr_review_requested",
        repo="Gitcord",
        github_user="reviewer",
        created_at=datetime.now(UTC),
        payload={"pr_number": 10, "title": malicious_title},
    )
    msg_review_req = _build_notification_message(event_review_req, "pr_review_requested", "AOSSIE-Org", "reviewer")
    assert msg_review_req is not None
    assert "@everyone" not in msg_review_req
    assert "\\[Click Here\\]" in msg_review_req

    # 3. pr_review_comment
    event_comment = ContributionEvent(
        event_type="pr_review_comment",
        repo="Gitcord",
        github_user="reviewer",
        created_at=datetime.now(UTC),
        payload={"pr_number": 10, "title": malicious_title},
    )
    msg_comment = _build_notification_message(event_comment, "pr_review_comment", "AOSSIE-Org", "author")
    assert msg_comment is not None
    assert "@everyone" not in msg_comment
    assert "\\[Click Here\\]" in msg_comment

    # 4. pr_closed
    event_closed = ContributionEvent(
        event_type="pr_closed",
        repo="Gitcord",
        github_user="author",
        created_at=datetime.now(UTC),
        payload={"pr_number": 10, "title": malicious_title, "pr_author": "author"},
    )
    msg_closed = _build_notification_message(event_closed, "pr_closed", "AOSSIE-Org", "author")
    assert msg_closed is not None
    assert "@everyone" not in msg_closed
    assert "\\[Click Here\\]" in msg_closed

    # 5. issue_reopened & pr_reopened
    event_reopened = ContributionEvent(
        event_type="issue_reopened",
        repo="Gitcord",
        github_user="author",
        created_at=datetime.now(UTC),
        payload={"issue_number": 10, "title": malicious_title},
    )
    msg_reopened = _build_notification_message(event_reopened, "issue_reopened", "AOSSIE-Org", "author")
    assert msg_reopened is not None
    assert "@everyone" not in msg_reopened
    assert "\\[Click Here\\]" in msg_reopened


def test_pr_opened_channel_notification_matches_repo_key_case_insensitively() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_pr_opened_channel_notification(
        _pr_opened_event(repo="Gitcord-GithubDiscordBot"),
        storage,
        discord_writer,
        policy,
        config,
        {"gitcord-githubdiscordbot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is True
    assert discord_writer.messages_sent[0][0] == "1465995983791063140"


def test_issue_opened_channel_notification_matches_repo_key_case_insensitively() -> None:
    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "999", "github_user": "alice"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_opened=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)

    result = send_issue_opened_channel_notification(
        _issue_opened_event(),
        storage,
        discord_writer,
        policy,
        config,
        {"gitcord-githubdiscordbot": "1465995983791063140"},
        "AOSSIE-Org",
    )

    assert result is True
    assert discord_writer.messages_sent[0][0] == "1465995983791063140"


def _review_requested_event(requested_at: str) -> ContributionEvent:
    return ContributionEvent(
        github_user="Bob",
        event_type="pr_review_requested",
        repo="Gitcord",
        created_at=datetime.fromisoformat(requested_at),
        payload={
            "pr_number": 30,
            "title": "Add review DMs",
            "pr_title": "Add review DMs",
            "pr_author": "alice",
            "requested_at": requested_at,
            "requested_by": "alice",
        },
    )


def _dispatch_review_requested(
    events: list[ContributionEvent], *, enabled: bool = True
) -> tuple[MockStorage, MockDiscordWriter]:
    from ghdcbot.engine.orchestrator import _send_notifications_for_new_events

    storage = MockStorage()
    storage.verified_mappings = [{"discord_user_id": "discord-bob", "github_user": "bob"}]
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_requested=enabled)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)
    for event in events:
        _send_notifications_for_new_events([event], storage, discord_writer, policy, config, "AOSSIE-Org")
    return storage, discord_writer


def test_sync_sends_pr_review_requested_dm_to_reviewer() -> None:
    _, discord_writer = _dispatch_review_requested([_review_requested_event("2024-01-05T10:00:00Z")])

    assert len(discord_writer.dms_sent) == 1
    assert discord_writer.dms_sent[0][0] == "discord-bob"
    assert "PR Review Requested" in discord_writer.dms_sent[0][1]


def test_sync_does_not_repeat_pr_review_requested_dm() -> None:
    event = _review_requested_event("2024-01-05T10:00:00Z")
    _, discord_writer = _dispatch_review_requested([event, event])

    assert len(discord_writer.dms_sent) == 1


def test_sync_sends_new_dm_when_review_requested_again() -> None:
    _, discord_writer = _dispatch_review_requested(
        [
            _review_requested_event("2024-01-05T10:00:00Z"),
            _review_requested_event("2024-01-08T10:00:00Z"),
        ]
    )

    assert len(discord_writer.dms_sent) == 2


def test_sync_skips_pr_review_requested_when_disabled() -> None:
    _, discord_writer = _dispatch_review_requested(
        [_review_requested_event("2024-01-05T10:00:00Z")], enabled=False
    )

    assert discord_writer.dms_sent == []


def test_sync_skips_pr_review_requested_for_unlinked_reviewer() -> None:
    from ghdcbot.engine.orchestrator import _send_notifications_for_new_events

    storage = MockStorage()
    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, pr_review_requested=True)
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)

    _send_notifications_for_new_events(
        [_review_requested_event("2024-01-05T10:00:00Z")],
        storage,
        discord_writer,
        policy,
        config,
        "AOSSIE-Org",
    )

    assert discord_writer.dms_sent == []


def test_send_notification_for_event_atomic_claim_prevents_duplicate_dm(tmp_path) -> None:
    """Concurrent /sync + scheduler runs must not double-DM the same event.

    The scheduler (``scripts/sync-loop.sh`` → ``scheduler run-once``) and a
    mentor-triggered ``/sync`` (``bot.sync_cmd`` → ``asyncio.to_thread(orchestrator.run_once)``)
    run in separate processes against the same SQLite state.db. The scheduler's
    flock only covers scheduler-vs-scheduler, so the two paths can race on the same
    dedupe key. ``send_notification_for_event`` must therefore use the atomic
    ``claim_notification_sent`` pattern (same as ``send_pr_opened_channel_notification``):
    exactly one caller should win the claim and send the DM, the other should see
    the claim and return False without sending.
    """
    storage = SqliteStorage(str(tmp_path / "state.db"))
    storage.init_schema()
    storage.create_identity_claim(
        "discord123", "alice", "tok", datetime.now(UTC) + timedelta(hours=1)
    )
    storage.mark_identity_verified("discord123", "alice")

    discord_writer = MockDiscordWriter()
    config = NotificationConfig(enabled=True, issue_assignment=True)  # DM mode
    policy = MutationPolicy(
        mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True
    )
    event = ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo="test-repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 123, "title": "Fix bug"},
    )
    # Interlock both threads on the dedupe operations themselves: each read of
    # the dedupe state returns only after both threads have read it, and both
    # threads reach the atomic claim together. Against the old
    # was -> send -> mark implementation both reads observe the unsent key and
    # both threads send, so this test deterministically fails there; an entry
    # barrier alone would let one thread finish check-send-mark before the
    # other checks.
    barrier = Barrier(2)
    real_notification_sent_at = storage.notification_sent_at
    real_was_notification_sent = storage.was_notification_sent
    real_claim_notification_sent = storage.claim_notification_sent

    def _synced_notification_sent_at(dedupe_key: str):
        result = real_notification_sent_at(dedupe_key)
        barrier.wait(timeout=10)
        return result

    def _synced_was_notification_sent(dedupe_key: str) -> bool:
        result = real_was_notification_sent(dedupe_key)
        barrier.wait(timeout=10)
        return result

    def _synced_claim_notification_sent(*args, **kwargs) -> bool:
        barrier.wait(timeout=10)
        return real_claim_notification_sent(*args, **kwargs)

    storage.notification_sent_at = _synced_notification_sent_at
    storage.was_notification_sent = _synced_was_notification_sent
    storage.claim_notification_sent = _synced_claim_notification_sent
    results: list[bool] = []

    def _run() -> None:
        results.append(
            send_notification_for_event(
                event, storage, discord_writer, policy, config, "test-org"
            )
        )

    threads = [Thread(target=_run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    # Restore the unwrapped storage methods for the assertions below.
    storage.notification_sent_at = real_notification_sent_at
    storage.was_notification_sent = real_was_notification_sent
    storage.claim_notification_sent = real_claim_notification_sent

    # Exactly one claimant wins, exactly one DM leaves the bot.
    assert sorted(results) == [False, True]
    assert len(discord_writer.dms_sent) == 1
    assert discord_writer.dms_sent[0][0] == "discord123"
    # The dedupe row persists so a later sync on the same event is skipped.
    # _build_dedupe_key appends created_at for issue_assigned events, so the
    # stored key is the event's, not a static literal.
    assert storage.was_notification_sent(
        "issue_assigned:test-repo:123:alice:" + event.created_at.isoformat()
    )

