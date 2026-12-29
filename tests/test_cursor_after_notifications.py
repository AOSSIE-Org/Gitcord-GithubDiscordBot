"""Tests for cursor advancement timing in Orchestrator.

Verifies that the GitHub ingestion cursor is NOT advanced if a crash
occurs during notification dispatch, ensuring unsent notifications are
retried on the subsequent sync cycle. Also verifies that cursor advances
normally upon successful sync completion.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import (
    AssignmentConfig,
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    NotificationConfig,
    PermissionConfig,
    RuntimeConfig,
)
from ghdcbot.core.models import ContributionEvent
from ghdcbot.engine.orchestrator import Orchestrator


class _FakeGitHubReader:
    """Minimal GitHub reader stub for cursor timing tests."""

    def __init__(
        self,
        events: list[ContributionEvent] | None = None,
        *,
        incomplete_repos: frozenset[str] = frozenset(),
    ) -> None:
        self._events = events or []
        self._repos_processed = 0
        self._incomplete_repos = incomplete_repos

    def peek_repos_for_sync(self) -> int:
        return 1

    @property
    def sync_repos_processed(self) -> int:
        return self._repos_processed

    @property
    def sync_request_count(self) -> int:
        return 0

    @property
    def sync_incomplete_repos(self) -> frozenset[str]:
        return self._incomplete_repos

    def list_contributions(
        self, since: datetime, repo_since: dict[str, datetime] | None = None
    ) -> list[ContributionEvent]:
        self._repos_processed = 1
        return list(self._events)

    def list_open_issues(self) -> list[dict]:
        return []

    def list_open_pull_requests(self) -> list[dict]:
        return []

    def close(self) -> None:
        return None


def _make_config(
    tmp_path,
    *,
    mode: str = "active",
    notifications_enabled: bool = True,
) -> BotConfig:
    """Build a minimal BotConfig with notification configuration."""
    return BotConfig(
        runtime=RuntimeConfig(
            mode=mode,
            data_dir=str(tmp_path),
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            activity_period_days=30,
            enable_discord_role_updates=False,
        ),
        github=GitHubConfig(
            org="test-org",
            token="fake-token",
            api_base="https://api.github.com",
        ),
        discord=DiscordConfig(
            token="fake-token",
            guild_id="111",
            permissions=PermissionConfig(write=True),
            notifications=NotificationConfig(
                enabled=notifications_enabled,
                pr_opened=True,
                issue_assignment=True,
                verified_only=True,
            ),
        ),
        assignments=AssignmentConfig(issue_assignees=[], review_roles=[]),
    )


def _make_orchestrator(
    tmp_path,
    events: list[ContributionEvent],
    *,
    mode: str = "active",
    notifications_enabled: bool = True,
    discord_writer: object | None = None,
    incomplete_repos: frozenset[str] = frozenset(),
) -> tuple[Orchestrator, SqliteStorage]:
    """Helper to assemble Orchestrator with fake readers/writers."""
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    github = _FakeGitHubReader(events, incomplete_repos=incomplete_repos)
    discord_reader = SimpleNamespace(
        list_member_roles=dict,
        close=lambda: None,
    )
    writer = discord_writer if discord_writer is not None else MagicMock()

    config = _make_config(tmp_path, mode=mode, notifications_enabled=notifications_enabled)
    orch = Orchestrator(
        github_reader=github,
        github_writer=github,
        discord_reader=discord_reader,
        discord_writer=writer,
        storage=storage,
        config=config,
    )
    return orch, storage


def test_cursor_not_advanced_when_notifications_crash(tmp_path) -> None:
    """When notification dispatch raises an exception, the ingestion cursor
    must NOT advance, so events are re-evaluated on the next sync cycle."""
    now = datetime.now(UTC)
    event_time = now - timedelta(hours=1)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_opened",
        repo="test-repo",
        created_at=event_time,
        payload={"number": 42},
    )

    orch, storage = _make_orchestrator(tmp_path, [event], notifications_enabled=True)

    # Prior cursor should be None initially
    assert storage.get_cursor("github") is None

    # Simulate a crash during notification dispatch
    with patch(
        "ghdcbot.engine.orchestrator._send_notifications_for_new_events",
        side_effect=RuntimeError("Discord API unavailable"),
    ), pytest.raises(RuntimeError, match="Discord API unavailable"):
        orch.run_once()

    # The cursor must NOT have advanced because the sync crashed during notifications
    assert storage.get_cursor("github") is None


def test_cursor_advanced_on_successful_sync(tmp_path) -> None:
    """When sync and notification dispatch succeed, the cursor must advance
    to the timestamp of the latest contribution event. Also verifies that
    the cursor remains unchanged while notification dispatch is in progress."""
    now = datetime.now(UTC)
    event_time = now - timedelta(hours=1)
    event = ContributionEvent(
        github_user="alice",
        event_type="pr_opened",
        repo="test-repo",
        created_at=event_time,
        payload={"number": 42},
    )

    orch, storage = _make_orchestrator(tmp_path, [event], notifications_enabled=True)

    cursor_during_dispatch: datetime | None = None

    from ghdcbot.engine.orchestrator import _send_notifications_for_new_events as real_send

    def spy_send(*args, **kwargs):
        nonlocal cursor_during_dispatch
        cursor_during_dispatch = storage.get_cursor("github")
        return real_send(*args, **kwargs)

    with patch(
        "ghdcbot.engine.orchestrator._send_notifications_for_new_events",
        side_effect=spy_send,
    ):
        orch.run_once()

    # Cursor must NOT have advanced while notifications were in progress
    assert cursor_during_dispatch is None

    # Cursor should have advanced to event_time after notifications completed
    saved_cursor = storage.get_cursor("github")
    assert saved_cursor == event_time


def test_cursor_unchanged_when_no_new_contributions(tmp_path) -> None:
    """When there are no new contributions, cursor remains at its prior state."""
    now = datetime.now(UTC)
    prior_time = now - timedelta(days=2)
    orch, storage = _make_orchestrator(tmp_path, [], notifications_enabled=True)
    storage.set_cursor("github", prior_time)

    orch.run_once()

    assert storage.get_cursor("github") == prior_time


def _verify_alice(storage: SqliteStorage) -> None:
    storage.create_identity_claim(
        "d-alice", "alice", "CODE1234", datetime.now(UTC) + timedelta(hours=1)
    )
    storage.mark_identity_verified("d-alice", "alice")


def _issue_assigned(repo: str, created_at: datetime, number: int = 1) -> ContributionEvent:
    return ContributionEvent(
        github_user="alice",
        event_type="issue_assigned",
        repo=repo,
        created_at=created_at,
        payload={"issue_number": number, "title": f"Task {number}"},
    )


@pytest.mark.parametrize("mode", ["dry-run", "observer"])
def test_non_active_mode_does_not_advance_cursor_or_clear_retry(tmp_path, mode: str) -> None:
    now = datetime.now(UTC)
    prior = now - timedelta(days=2)
    event_time = now - timedelta(hours=1)
    event = _issue_assigned("repo-a", event_time)
    writer = MagicMock()
    writer.send_dm.return_value = True

    orch, storage = _make_orchestrator(tmp_path, [event], mode=mode, discord_writer=writer)
    _verify_alice(storage)
    storage.set_cursor("github", prior)
    storage.set_cursor("github:retry:repo-stale", prior)

    orch.run_once()

    assert storage.get_cursor("github") == prior
    assert storage.get_cursor("github:retry:repo-stale") == prior
    writer.send_dm.assert_not_called()
    assert len(storage.list_contributions(prior)) == 1

    active_orch, _ = _make_orchestrator(tmp_path, [event], mode="active", discord_writer=writer)
    active_orch.run_once()

    writer.send_dm.assert_called_once()
    assert storage.get_cursor("github") == event_time
    assert storage.get_cursor("github:retry:repo-stale") is None


@pytest.mark.parametrize("mode", ["dry-run", "observer"])
def test_non_active_mode_without_prior_cursor_leaves_cursor_unset(tmp_path, mode: str) -> None:
    now = datetime.now(UTC)
    event = _issue_assigned("repo-a", now - timedelta(hours=1))

    orch, storage = _make_orchestrator(tmp_path, [event], mode=mode)
    assert storage.get_cursor("github") is None

    orch.run_once()

    assert storage.get_cursor("github") is None


@pytest.mark.parametrize("mode", ["dry-run", "observer"])
def test_non_active_mode_with_incomplete_repo_does_not_write_retry_cursor(
    tmp_path, mode: str
) -> None:
    now = datetime.now(UTC)
    prior = now - timedelta(days=2)
    event = _issue_assigned("repo-b", now - timedelta(hours=1))

    orch, storage = _make_orchestrator(
        tmp_path,
        [event],
        mode=mode,
        incomplete_repos=frozenset({"repo-a"}),
    )
    storage.set_cursor("github", prior)

    orch.run_once()

    assert storage.get_cursor("github") == prior
    assert storage.get_cursor("github:retry:repo-a") is None


@pytest.mark.parametrize("mode", ["dry-run", "observer"])
def test_repeated_dry_run_does_not_duplicate_edited_issue_event(tmp_path, mode: str) -> None:
    now = datetime.now(UTC)
    prior = now - timedelta(days=2)
    event_time = now - timedelta(hours=1)

    first = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="repo-a",
        created_at=event_time,
        payload={"issue_number": 7, "title": "Old title", "labels": ["bug"]},
    )
    edited = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="repo-a",
        created_at=event_time,
        payload={"issue_number": 7, "title": "Edited title", "labels": ["bug", "priority"]},
    )

    orch1, storage = _make_orchestrator(tmp_path, [first], mode=mode)
    storage.set_cursor("github", prior)
    orch1.run_once()

    orch2, _ = _make_orchestrator(tmp_path, [edited], mode=mode)
    orch2.run_once()

    assert storage.get_cursor("github") == prior
    stored = list(storage.list_contributions(prior))
    assert len(stored) == 1
    assert stored[0].payload["title"] == "Old title"
    assert stored[0].payload["labels"] == ["bug"]


@pytest.mark.parametrize("persisted_only", [False, True])
def test_reassignment_between_syncs_resets_stale_tracker(tmp_path, persisted_only) -> None:
    """An assignment that disappears and returns between syncs starts a new lifecycle."""
    now = datetime.now(UTC)
    old = now - timedelta(days=16)
    events = [
        ContributionEvent("alice", "issue_unassigned", "test-repo",
                          now - timedelta(minutes=2), {"issue_number": 42}),
        ContributionEvent("alice", "issue_assigned", "test-repo",
                          now - timedelta(minutes=1), {"issue_number": 42}),
    ]
    orch, storage = _make_orchestrator(tmp_path, [] if persisted_only else events)
    if persisted_only:
        # Previous sync stored the events but the lifecycle did not run successfully.
        storage.record_contributions(events)
        storage.set_cursor("github", events[-1].created_at + timedelta(seconds=1))
    orch.config.github.permissions.write = True
    config = orch.config.discord.notifications
    config.issue_assignment = False
    config.issue_inactivity_reminders = True
    config.issue_inactivity_auto_unassign = True
    orch.github_reader.list_open_issues = lambda: [
        {"repo": "test-repo", "number": 42, "assignees": [{"login": "alice"}],
         "created_at": old.isoformat()}
    ]
    orch.github_reader.has_write_access = lambda *_: False
    orch.github_reader.get_issue_comments = lambda *_: []
    orch.github_reader.get_author_prs_for_inactivity = lambda *_, **__: []
    orch.github_writer.unassign_issue = MagicMock(return_value=True)

    storage.track_issue_assignment("test-repo", 42, "alice", old)
    storage.record_issue_inactivity_reminder("test-repo", 42, "alice", now - timedelta(days=8))
    assert storage.get_issue_inactivity_record("test-repo", 42, "alice")["status"] == "reminded"

    orch.run_once()

    orch.github_writer.unassign_issue.assert_not_called()
    record = storage.get_issue_inactivity_record("test-repo", 42, "alice")
    assert record["status"] == "assigned"
    assert record["reminder_sent_at"] is None
    assert datetime.fromisoformat(record["assigned_at"]) >= now
    assert record["last_activity_at"] == record["assigned_at"]
    assert record["escalated_at"] is None

    # Simulate another sync with the same persisted events.
    orch.run_once()
    orch.github_writer.unassign_issue.assert_not_called()
    assert storage.get_issue_inactivity_record("test-repo", 42, "alice") == record
