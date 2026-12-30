"""Contributions are stored once even when the event at the sync cursor is re-fetched."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.core.models import ContributionEvent

T0 = datetime(2026, 9, 29, 3, 25, 34, tzinfo=timezone.utc)
EPOCH = T0 - timedelta(days=365)


def _event(user: str = "alice", kind: str = "pr_reviewed", at: datetime = T0, **payload) -> ContributionEvent:
    return ContributionEvent(
        github_user=user,
        event_type=kind,
        repo="Gluon-EVM",
        created_at=at,
        payload={"pr_number": 40, **payload},
    )


def _row_count(tmp_path) -> int:
    with sqlite3.connect(tmp_path / "state.db") as conn:
        return conn.execute("SELECT COUNT(*) FROM contributions").fetchone()[0]


def test_refetched_events_are_not_stored_again(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    batch = [_event(), _event(kind="comment")]

    assert storage.record_contributions(batch) == 2
    assert storage.record_contributions(batch) == 0
    assert storage.record_contributions([_event(), _event(user="bob")]) == 1

    assert _row_count(tmp_path) == 3
    assert len(storage.list_contributions(EPOCH)) == 3


def test_same_event_with_different_payload_is_kept(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    assert storage.record_contributions([_event(state="open")]) == 1
    assert storage.record_contributions([_event(state="closed")]) == 1
    assert len(storage.list_contributions(EPOCH)) == 2


def _legacy_db_with_duplicates(tmp_path) -> None:
    """Pre-fix schema (no dedupe_key) holding repeated rows, as on the live volumes."""
    rows = []
    for _ in range(17):
        rows.append(("alice", "pr_reviewed", "Gluon-EVM", T0.isoformat(), json.dumps({"pr_number": 40})))
        rows.append(("alice", "comment", "Gluon-EVM", T0.isoformat(), json.dumps({"pr_number": 40})))
    rows.append(("bob", "pr_opened", "Other", (T0 - timedelta(days=1)).isoformat(), json.dumps({"pr_number": 7})))
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute(
            """
            CREATE TABLE contributions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                github_user TEXT NOT NULL,
                event_type TEXT NOT NULL,
                repo TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.executemany(
            "INSERT INTO contributions (github_user, event_type, repo, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            rows,
        )


def test_migration_removes_duplicates_without_changing_reads(tmp_path) -> None:
    _legacy_db_with_duplicates(tmp_path)
    storage = SqliteStorage(str(tmp_path))
    period_end = T0 + timedelta(days=1)

    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.row_factory = sqlite3.Row
        before_rows = conn.execute(
            "SELECT DISTINCT github_user, event_type, repo, created_at, payload_json "
            "FROM contributions ORDER BY created_at, event_type"
        ).fetchall()
    before = [tuple(r) for r in before_rows]
    assert _row_count(tmp_path) == 35

    storage.init_schema()
    storage.init_schema()

    assert _row_count(tmp_path) == 3
    after = [
        (e.github_user, e.event_type, e.repo, e.created_at.isoformat(), json.dumps(e.payload))
        for e in storage.list_contributions(EPOCH)
    ]
    assert sorted(after) == sorted(before)

    summaries = {s.github_user: s for s in storage.list_contribution_summaries(EPOCH, period_end)}
    assert summaries["alice"].prs_reviewed == 1
    assert summaries["alice"].comments == 1
    assert summaries["bob"].prs_opened == 1

    with sqlite3.connect(tmp_path / "state.db") as conn:
        kept_ids = [r[0] for r in conn.execute("SELECT id FROM contributions ORDER BY id")]
        assert kept_ids == [1, 2, 35]
        indexes = {r[1] for r in conn.execute("PRAGMA index_list('contributions')")}
        assert "idx_contributions_dedupe_key" in indexes


def test_rows_written_without_key_are_keyed_on_next_init(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    storage.record_contributions([_event()])

    stored = storage.list_contributions(EPOCH)[0]
    with sqlite3.connect(tmp_path / "state.db") as conn:
        for _ in range(2):
            conn.execute(
                "INSERT INTO contributions (github_user, event_type, repo, created_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    stored.github_user,
                    stored.event_type,
                    stored.repo,
                    stored.created_at.isoformat(),
                    json.dumps(stored.payload, separators=(",", ":")),
                ),
            )
    assert _row_count(tmp_path) == 3

    storage.init_schema()

    assert _row_count(tmp_path) == 1
    assert storage.record_contributions([_event()]) == 0


def test_list_contributions_tie_breaks_by_id_on_equal_created_at(tmp_path, monkeypatch) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    events = [
        _event(user="alice", kind="pr_opened", at=T0, pr_number=10),
        _event(user="alice", kind="pr_closed", at=T0, pr_number=10),
        _event(user="alice", kind="pr_reopened", at=T0, pr_number=10),
    ]
    storage.record_contributions(events)

    captured_sql: list[str] = []
    orig_connect = storage._connect

    @contextmanager
    def capturing_connect():
        with orig_connect() as conn:
            conn.set_trace_callback(captured_sql.append)
            yield conn

    monkeypatch.setattr(storage, "_connect", capturing_connect)
    listed = storage.list_contributions(EPOCH)

    assert any("ORDER BY created_at ASC, id ASC" in sql for sql in captured_sql)
    assert [e.event_type for e in listed] == ["pr_opened", "pr_closed", "pr_reopened"]


def test_issue_opened_with_edited_payload_keeps_first_row(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    first = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="repo-a",
        created_at=T0,
        payload={
            "issue_number": 7,
            "title": "Old title",
            "state": "open",
            "labels": ["bug"],
            "assignees": [],
        },
    )
    edited = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="repo-a",
        created_at=T0,
        payload={
            "issue_number": 7,
            "title": "New title",
            "state": "closed",
            "labels": ["bug", "priority"],
            "assignees": ["bob"],
        },
    )
    other_issue = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="repo-a",
        created_at=T0,
        payload={"issue_number": 8, "title": "Another issue"},
    )

    assert storage.record_contributions([first]) == 1
    assert storage.record_contributions([edited]) == 0
    assert storage.record_contributions([other_issue]) == 1

    stored = list(storage.list_contributions(EPOCH))
    assert len(stored) == 2
    by_num = {e.payload["issue_number"]: e.payload for e in stored}
    assert by_num[7]["title"] == "Old title"
    assert by_num[7]["labels"] == ["bug"]
    assert by_num[8]["title"] == "Another issue"


@pytest.mark.parametrize(
    ("event_type", "number_key"),
    [
        ("issue_closed", "issue_number"),
        ("issue_assigned", "issue_number"),
        ("issue_unassigned", "issue_number"),
        ("issue_reopened", "issue_number"),
        ("pr_closed", "pr_number"),
        ("pr_reopened", "pr_number"),
    ],
)
def test_mutable_lifecycle_event_with_edited_payload_is_deduped(
    tmp_path, event_type: str, number_key: str
) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    first = ContributionEvent(
        github_user="alice",
        event_type=event_type,
        repo="repo-a",
        created_at=T0,
        payload={
            number_key: 12,
            "title": "Original",
            "state": "open",
            "labels": ["bug"],
            "assignees": ["alice"],
        },
    )
    edited = ContributionEvent(
        github_user="alice",
        event_type=event_type,
        repo="repo-a",
        created_at=T0,
        payload={
            number_key: 12,
            "title": "Edited",
            "state": "closed",
            "labels": ["enhancement"],
            "assignees": ["alice", "bob"],
        },
    )

    assert storage.record_contributions([first]) == 1
    assert storage.record_contributions([edited]) == 0

    stored = list(storage.list_contributions(EPOCH))
    assert len(stored) == 1
    assert stored[0].payload["title"] == "Original"


@pytest.mark.parametrize("event_type", ["issue_assigned", "issue_unassigned"])
def test_same_second_assignment_events_are_deduped_by_event_id(tmp_path, event_type):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    first = _event(kind=event_type, issue_number=12, assignment_event_id="1", title="Original")
    second = _event(kind=event_type, issue_number=12, assignment_event_id="3", title="Original")
    edited = _event(kind=event_type, issue_number=12, assignment_event_id=3, title="Edited")

    assert storage.record_contributions([first, second]) == 2
    assert storage.record_contributions([first, second, edited]) == 0
    stored = list(storage.list_contributions(EPOCH))
    assert [event.payload["assignment_event_id"] for event in stored] == ["1", "3"]
    assert all(event.payload["title"] == "Original" for event in stored)


@pytest.mark.parametrize("event_type", ["issue_assigned", "issue_unassigned"])
def test_legacy_assignment_gains_id_without_duplicate_or_payload_edit(tmp_path, event_type):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    legacy = _event(kind=event_type, issue_number=12, title="Original")
    edited = _event(kind=event_type, issue_number=12, assignment_event_id=None, title="Edited")
    assert storage.record_contributions([legacy]) == 1
    assert storage.record_contributions([edited]) == 0

    with sqlite3.connect(tmp_path / "state.db") as conn:
        row_id, old_key = conn.execute("SELECT id, dedupe_key FROM contributions").fetchone()

    identified = _event(kind=event_type, issue_number=12, assignment_event_id=3, title="Edited")
    assert storage.record_contributions([identified]) == 0
    stored = list(storage.list_contributions(EPOCH))
    assert len(stored) == 1
    assert stored[0].payload == {**legacy.payload, "assignment_event_id": "3"}
    with sqlite3.connect(tmp_path / "state.db") as conn:
        updated_id, updated_key = conn.execute("SELECT id, dedupe_key FROM contributions").fetchone()
    assert updated_id == row_id
    assert updated_key != old_key

    # The legacy row claims one ID, not every same-second occurrence.
    distinct = _event(kind=event_type, issue_number=12, assignment_event_id="5")
    assert storage.record_contributions([distinct]) == 1
    storage.init_schema()
    assert storage.record_contributions([legacy, edited, identified, distinct]) == 0
    assert [e.payload["assignment_event_id"] for e in storage.list_contributions(EPOCH)] == ["3", "5"]


@pytest.mark.parametrize(("event_type", "actor_key"), [
    ("issue_assigned", "assigned_by"), ("issue_unassigned", "unassigned_by"),
])
def test_legacy_assignment_only_adopts_compatible_actor(tmp_path, event_type, actor_key):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    legacy = _event(kind=event_type, issue_number=12, **{actor_key: "Maintainer"})
    other = _event(kind=event_type, issue_number=12, assignment_event_id="5",
                   **{actor_key: "other-actor"})
    matching = _event(kind=event_type, issue_number=12, assignment_event_id="3",
                      **{actor_key: "maintainer"})

    assert storage.record_contributions([legacy]) == 1
    assert storage.record_contributions([other]) == 1
    # An already identified event must never consume the legacy row on replay.
    known_replay = _event(kind=event_type, issue_number=12, assignment_event_id=5,
                          **{actor_key: "Maintainer"})
    assert storage.record_contributions([known_replay]) == 0
    assert storage.list_contributions(EPOCH)[0].payload.get("assignment_event_id") is None
    assert storage.record_contributions([matching]) == 0
    assert storage.record_contributions([matching, other]) == 0
    stored = list(storage.list_contributions(EPOCH))
    assert [e.payload["assignment_event_id"] for e in stored] == ["3", "5"]
    assert [e.payload[actor_key] for e in stored] == ["Maintainer", "other-actor"]


def test_ambiguous_legacy_assignment_rows_are_not_overwritten(tmp_path):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    legacy = _event(kind="issue_assigned", issue_number=12, title="First")
    assert storage.record_contributions([legacy]) == 1
    # Older storage versions could have kept more than one ID-less payload.
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute(
            "INSERT INTO contributions (github_user, event_type, repo, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (legacy.github_user, legacy.event_type, legacy.repo, legacy.created_at.isoformat(),
             json.dumps({**legacy.payload, "title": "Second"})),
        )
    storage.init_schema()
    identified = _event(kind="issue_assigned", issue_number=12, assignment_event_id="3")
    assert storage.record_contributions([identified]) == 1
    assert storage.record_contributions([identified]) == 0
    stored = list(storage.list_contributions(EPOCH))
    assert [e.payload.get("assignment_event_id") for e in stored] == [None, None, "3"]
    assert [e.payload["title"] for e in stored[:2]] == ["First", "Second"]


def test_concurrent_assignment_replays_only_enrich_legacy_row_once(tmp_path):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    legacy = _event(kind="issue_assigned", issue_number=12)
    assert storage.record_contributions([legacy]) == 1
    events = [
        _event(kind="issue_assigned", issue_number=12, assignment_event_id="1"),
        _event(kind="issue_assigned", issue_number=12, assignment_event_id="3"),
    ]
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(storage.record_contributions, events)
        second = executor.submit(storage.record_contributions, events)
        assert sorted([first.result(), second.result()]) == [0, 1]
    assert [e.payload["assignment_event_id"] for e in storage.list_contributions(EPOCH)] == ["1", "3"]


def test_review_stored_without_commit_id_is_not_stored_again(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    before_upgrade = _event(review_id=1, state="APPROVED")
    after_upgrade = _event(review_id=1, state="APPROVED", commit_id="aaa")
    next_review = _event(review_id=2, state="APPROVED", commit_id="aaa")

    assert storage.record_contributions([before_upgrade]) == 1
    assert storage.record_contributions([after_upgrade]) == 0
    assert storage.record_contributions([next_review]) == 1


def test_distinct_lifecycle_occurrences_are_preserved(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    later = T0 + timedelta(hours=1)

    events = [
        # Same issue closed twice at different timestamps (e.g., reopened then re-closed)
        ContributionEvent(
            github_user="alice",
            event_type="issue_closed",
            repo="repo-a",
            created_at=T0,
            payload={"issue_number": 5, "title": "First close"},
        ),
        ContributionEvent(
            github_user="alice",
            event_type="issue_closed",
            repo="repo-a",
            created_at=later,
            payload={"issue_number": 5, "title": "Second close"},
        ),
        # Two different assignees assigned to the same issue at the same timestamp
        ContributionEvent(
            github_user="alice",
            event_type="issue_assigned",
            repo="repo-a",
            created_at=T0,
            payload={"issue_number": 5, "title": "Task"},
        ),
        ContributionEvent(
            github_user="bob",
            event_type="issue_assigned",
            repo="repo-a",
            created_at=T0,
            payload={"issue_number": 5, "title": "Task"},
        ),
        # Same PR closed twice at different timestamps
        ContributionEvent(
            github_user="alice",
            event_type="pr_closed",
            repo="repo-a",
            created_at=T0,
            payload={"pr_number": 9, "title": "PR first close"},
        ),
        ContributionEvent(
            github_user="alice",
            event_type="pr_closed",
            repo="repo-a",
            created_at=later,
            payload={"pr_number": 9, "title": "PR second close"},
        ),
    ]

    assert storage.record_contributions(events) == 6
    assert len(storage.list_contributions(EPOCH)) == 6
