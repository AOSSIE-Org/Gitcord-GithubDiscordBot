"""Regression tests for PR-number lookups on new and upgraded databases."""

from datetime import UTC, datetime

import pytest

from ghdcbot.adapters.storage.sqlite import _PR_EXISTS_SQL, SqliteStorage
from ghdcbot.core.models import ContributionEvent


def event(kind, repo="demo", number=7, title="Original"):
    return ContributionEvent(
        "alice",
        kind,
        repo,
        datetime(2026, 1, 1, tzinfo=UTC),
        {"pr_number": number, "title": title},
    )


@pytest.mark.parametrize("kind", ["pr_opened", "pr_merged"])
def test_pr_lookup_uses_index_and_preserves_identity(tmp_path, kind):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    with storage._connect() as db:
        plan = db.execute("EXPLAIN QUERY PLAN " + _PR_EXISTS_SQL, (kind, "demo", 7))
        assert any("idx_contributions_pr_number" in row[3] for row in plan)

    other = "pr_merged" if kind == "pr_opened" else "pr_opened"
    assert storage.record_contributions([event(kind)]) == 1
    assert storage.record_contributions([event(kind, title="Edited")]) == 0
    assert (
        storage.record_contributions(
            [event(other), event(kind, repo="second"), event(kind, number=8)]
        )
        == 3
    )


def test_upgrade_with_malformed_legacy_payload_is_repeatable(tmp_path):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    with storage._connect() as db:
        db.execute("DROP INDEX idx_contributions_pr_number")
        db.execute("""
            INSERT INTO contributions
                (github_user, event_type, repo, created_at, payload_json, dedupe_key)
            VALUES ('alice', 'pr_opened', 'demo', '2026-01-01', 'bad json', 'old-key')
        """)
    assert storage.record_contributions([event("pr_opened")]) == 1
    storage.init_schema()
    storage.init_schema()
    assert storage.record_contributions([event("pr_opened", title="Changed")]) == 0
    with storage._connect() as db:
        assert db.execute("SELECT count(*) FROM contributions").fetchone()[0] == 2
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
