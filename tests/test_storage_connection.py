from __future__ import annotations

import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage


def test_connect_closes_connection_on_clean_exit(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    conn_ref: sqlite3.Connection | None = None
    with storage._connect() as conn:
        conn_ref = conn
        conn.execute("CREATE TABLE test (id INT)")

    assert conn_ref is not None
    with pytest.raises(sqlite3.ProgrammingError, match="Cannot operate on a closed database"):
        conn_ref.execute("SELECT 1")


def test_connect_closes_connection_on_exception(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    conn_ref: sqlite3.Connection | None = None
    with pytest.raises(RuntimeError, match="simulated error"), storage._connect() as conn:
        conn_ref = conn
        raise RuntimeError("simulated error")

    assert conn_ref is not None
    with pytest.raises(sqlite3.ProgrammingError, match="Cannot operate on a closed database"):
        conn_ref.execute("SELECT 1")


def test_connect_commits_on_clean_exit(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    with storage._connect() as conn:
        conn.execute("CREATE TABLE test (val TEXT)")

    with storage._connect() as conn:
        conn.execute("INSERT INTO test VALUES ('saved')")

    with storage._connect() as conn:
        row = conn.execute("SELECT val FROM test").fetchone()
        assert row is not None
        assert row[0] == "saved"


def test_connect_rolls_back_on_exception(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    with storage._connect() as conn:
        conn.execute("CREATE TABLE test (val TEXT)")

    with pytest.raises(RuntimeError, match="boom"), storage._connect() as conn:
        conn.execute("INSERT INTO test VALUES ('failed')")
        raise RuntimeError("boom")

    with storage._connect() as conn:
        rows = conn.execute("SELECT * FROM test").fetchall()
        assert len(rows) == 0


def test_storage_does_not_leak_file_handles_in_temp_dir() -> None:
    """Verify tempfile.TemporaryDirectory teardown does not fail due to open SQLite file handles."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        storage = SqliteStorage(tmp_dir)
        storage.init_schema()
        storage.create_identity_claim(
            "d1", "alice", "code123", datetime.now(UTC) + timedelta(minutes=10)
        )
        storage.get_identity_link("d1", "alice")


def test_storage_enables_wal_and_synchronous_normal(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    with storage._connect() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]

    assert str(journal_mode).lower() == "wal"
    # SQLite synchronous=NORMAL corresponds to integer 1.
    assert synchronous == 1


def test_existing_delete_mode_db_switches_to_wal_with_data_intact(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    raw_conn = sqlite3.connect(db_path)
    raw_conn.execute("PRAGMA journal_mode=DELETE")
    raw_conn.execute("CREATE TABLE cursors (source TEXT PRIMARY KEY, cursor TEXT NOT NULL)")
    raw_conn.execute("INSERT INTO cursors (source, cursor) VALUES ('github', '2026-01-01T00:00:00Z')")
    raw_conn.commit()
    assert str(raw_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "delete"
    raw_conn.close()

    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    assert storage.get_cursor("github") == datetime(2026, 1, 1, tzinfo=UTC)
    with storage._connect() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_wal_allows_concurrent_read_during_open_write_transaction(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    t1 = datetime(2026, 1, 1, tzinfo=UTC)
    t2 = datetime(2026, 2, 1, tzinfo=UTC)
    storage.set_cursor("github", t1)

    writer = sqlite3.connect(tmp_path / "state.db", timeout=1.0, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT OR REPLACE INTO cursors (source, cursor) VALUES ('github', ?)",
            (t2.isoformat(),),
        )
        # Reader should not block or raise "database is locked" while writer holds lock.
        assert storage.get_cursor("github") == t1
        writer.execute("COMMIT")
    finally:
        writer.close()

    assert storage.get_cursor("github") == t2


def test_wal_fallback_logs_warning_for_in_memory_db(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="ghdcbot.adapters.storage.sqlite")
    mem_conn = sqlite3.connect(":memory:")
    try:
        SqliteStorage._configure_wal(mem_conn)
        mem_conn.execute("CREATE TABLE t (x INT)")
        mem_conn.execute("INSERT INTO t VALUES (1)")
        assert mem_conn.execute("SELECT x FROM t").fetchone()[0] == 1
    finally:
        mem_conn.close()

    assert any("journal_mode" in rec.message for rec in caplog.records)
