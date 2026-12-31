"""Offline OOO timing tests with real SQLite and fake GitHub/Discord clients."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import NotificationConfig
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.engine.inactivity import _available_age, run_issue_inactivity_lifecycle

START = datetime(2026, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
def store(tmp_path: Path) -> SqliteStorage:
    db = SqliteStorage(str(tmp_path))
    db.init_schema()
    db.create_identity_claim("12345", "Alex", "test", datetime.now(UTC) + DAY)
    db.mark_identity_verified("12345", "Alex")
    db.track_issue_assignment("repo", 1, "alex", START)
    return db


def _leave(db: SqliteStorage, day: int, until: int | None) -> None:
    with patch("ghdcbot.adapters.storage.sqlite.datetime", wraps=datetime) as clock:
        clock.now.return_value = START + day * DAY
        if until is None:
            assert db.clear_contributor_ooo("12345", preserve_inactivity=True)
        else:
            db.set_contributor_ooo("12345", "Alex", START + until * DAY, preserve_inactivity=True)


def _due(db: SqliteStorage, day: int, *, enabled: bool = True, auto: bool = True) -> bool:
    reader = MagicMock()
    reader.has_write_access.return_value = False
    reader.check_user_permission.return_value = "none"
    config = NotificationConfig(
        issue_inactivity_reminders=True,
        issue_inactivity_pause_ooo=enabled,
        issue_inactivity_auto_unassign=auto,
    )
    policy = MutationPolicy(
        mode=RunMode.DRY_RUN, github_write_allowed=False, discord_write_allowed=False
    )
    with patch(
        "ghdcbot.engine.inactivity.has_contributor_activity", return_value=(False, None)
    ) as activity:
        run_issue_inactivity_lifecycle(
            reader,
            MagicMock(),
            MagicMock(),
            db,
            policy,
            config,
            "org",
            now=START + day * DAY,
            open_issues=[{"repo": "repo", "number": 1, "assignees": ["alex"]}],
        )
        if activity.called:
            assert activity.call_args.kwargs["since"] == START
        return activity.called


def test_renew_clear_and_restart_without_intermediate_sync(
    store: SqliteStorage, tmp_path: Path
) -> None:
    _leave(store, 4, 9)
    _leave(store, 6, 15)
    _leave(store, 8, None)
    reopened = SqliteStorage(str(tmp_path))
    reopened.init_schema()
    assert not _due(reopened, 10)
    assert _due(reopened, 11)
    reopened.update_issue_inactivity_activity("repo", 1, "alex", START + 12 * DAY)
    assert not reopened.list_inactivity_ooo_windows()


@pytest.mark.parametrize("auto", [True, False])
def test_escalation_and_recheck_resume_after_expiry(store: SqliteStorage, auto: bool) -> None:
    store.record_issue_inactivity_reminder("repo", 1, "alex", START + 7 * DAY)
    _leave(store, 12, 16)
    assert not _due(store, 15, auto=auto)
    assert not _due(store, 17, auto=auto)
    assert _due(store, 18, auto=auto)
    if not auto:
        assert not _due(store, 18, auto=False)


def test_default_disabled_and_overdue_leave(store: SqliteStorage) -> None:
    assert not NotificationConfig().issue_inactivity_pause_ooo
    _leave(store, 8, 10)
    assert not _due(store, 9)
    assert _due(store, 9, enabled=False)
    assert _due(store, 10)


def test_overlap_clipping_and_cap() -> None:
    intervals = [(START + DAY, START + 4 * DAY), (START - DAY, START + 2 * DAY)]
    assert _available_age(START, START + 7 * DAY, intervals) == 3 * DAY
    intervals.append((START + 3 * DAY, START + 93 * DAY))
    assert _available_age(START, START + 89 * DAY, intervals) is None
    assert _available_age(START, START + 91 * DAY, intervals) == DAY


def test_failed_snapshot_defers_actions(store: SqliteStorage) -> None:
    with patch.object(store, "list_inactivity_ooo_windows", side_effect=RuntimeError):
        assert not _due(store, 10)


def test_unlinked_identity_cannot_pause(store: SqliteStorage) -> None:
    _leave(store, 3, 10)
    store.unlink_identity("12345", cooldown_hours=0)
    assert _due(store, 8)


def test_expired_window_survives_new_leave_after_gap(store: SqliteStorage) -> None:
    _leave(store, 2, 4)
    _leave(store, 6, 8)
    assert not _due(store, 10)
    assert _due(store, 11)
