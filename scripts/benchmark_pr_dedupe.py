"""Run python scripts/benchmark_pr_dedupe.py from an editable Gitcord install.

Measure raw insert cost, logical database size and 100 unsuccessful PR lookups.
Each sample uses a new temporary database. No GitHub or Discord access is needed.
"""

import json
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from ghdcbot.adapters.storage.sqlite import _PR_EXISTS_SQL, SqliteStorage

BASELINE = """
    SELECT 1 FROM contributions
    WHERE event_type = ? AND repo = ?
      AND json_extract(payload_json, '$.pr_number') = ?
    LIMIT 1
"""


def measure(rows, indexed):
    with TemporaryDirectory() as directory:
        storage = SqliteStorage(directory)
        storage.init_schema()
        with storage._connect() as db:
            if not indexed:
                db.execute("DROP INDEX idx_contributions_pr_number")
            sql = _PR_EXISTS_SQL if indexed else BASELINE
            start = perf_counter()
            db.executemany(
                """
                INSERT INTO contributions
                    (github_user, event_type, repo, created_at, payload_json, dedupe_key)
                VALUES ('alice', 'pr_opened', 'demo', '2026-01-01', ?, ?)
            """,
                rows,
            )
            db.commit()
            write_ms = 1000 * (perf_counter() - start)
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            page_bytes = db.execute("PRAGMA page_size").fetchone()[0]
            args = ("pr_opened", "demo", len(rows) - 1)
            if db.execute(sql, args).fetchone() is None:
                raise RuntimeError("Expected a match for the last stored PR")
            start = perf_counter()
            for number in range(len(rows), len(rows) + 100):
                if db.execute(sql, ("pr_opened", "demo", number)).fetchone():
                    raise RuntimeError("Unexpected match")
            read_ms = 1000 * (perf_counter() - start)
            return write_ms, pages * page_bytes / 1024, read_ms


if __name__ == "__main__":
    print(f"SQLite {sqlite3.sqlite_version}, medians of five runs")
    print("PRs | variant | insert ms | DB KiB | 100 misses ms")
    for count in (1000, 10000):
        rows = [(json.dumps({"pr_number": n}), str(n)) for n in range(count)]
        for indexed in (False, True):
            samples = [measure(rows, indexed) for _ in range(5)]
            write, size, read = map(median, zip(*samples))
            name = "indexed" if indexed else "baseline"
            print(f"{count} | {name} | {write:.2f} | {size:.0f} | {read:.3f}")
