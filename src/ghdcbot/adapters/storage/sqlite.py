from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from ghdcbot.config.models import IdentityMapping
from ghdcbot.core.models import ContributionEvent, ContributionSummary, Score

logger = logging.getLogger(__name__)


class IdentityClaimExpiredError(ValueError):
    """Raised when a pending identity claim expires before verification commits."""


class IdentityClaimChangedError(ValueError):
    """Raised when a pending identity claim changes or is replaced during verification."""


class SqliteStorage:
    def __init__(self, data_dir: str, *, read_only: bool = False) -> None:
        self._db_path = Path(data_dir) / "state.db"
        self._read_only = read_only
        if not read_only:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _connect_inspect(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only SQLite connection without mutating journal_mode or PRAGMAs."""
        conn = sqlite3.connect(f"{self._db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._read_only:
            conn = sqlite3.connect(f"{self._db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0)
        else:
            conn = sqlite3.connect(self._db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            if not self._read_only:
                self._configure_wal(conn)
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _configure_wal(conn: sqlite3.Connection) -> None:
        try:
            row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            mode = str(row[0]).lower() if row else ""
            if mode != "wal":
                logger.warning("SQLite journal_mode is %r (expected 'wal')", mode)
            conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error as exc:
            logger.warning("Failed to configure SQLite WAL mode: %s", exc)

    def init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS contributions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    github_user TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scores (
                    github_user TEXT NOT NULL,
                    period_start TEXT NOT NULL,
                    period_end TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (github_user, period_start, period_end)
                );
                CREATE TABLE IF NOT EXISTS cursors (
                    source TEXT PRIMARY KEY,
                    cursor TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS identity_links (
                    discord_user_id TEXT NOT NULL,
                    github_user TEXT NOT NULL,
                    verified INTEGER NOT NULL DEFAULT 0,
                    verification_code TEXT,
                    expires_at TEXT,
                    created_at TEXT NOT NULL,
                    verified_at TEXT,
                    PRIMARY KEY (discord_user_id, github_user)
                );
                CREATE INDEX IF NOT EXISTS idx_identity_links_github_user
                    ON identity_links (github_user);
                CREATE INDEX IF NOT EXISTS idx_identity_links_verified
                    ON identity_links (verified);
                """
            )
            # Additive: unlinked_at for unlink flow (preserve history, no row delete).
            try:
                conn.execute("ALTER TABLE identity_links ADD COLUMN unlinked_at TEXT")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
            # Case-insensitive github_user: normalized column for uniqueness and lookups.
            try:
                conn.execute("ALTER TABLE identity_links ADD COLUMN github_user_normalized TEXT")
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise
            conn.execute(
                "UPDATE identity_links SET github_user_normalized = lower(github_user) WHERE github_user_normalized IS NULL"
            )
            # De-duplicate: keep one row per (discord_user_id, github_user_normalized), prefer verified then newest.
            conn.execute(
                """
                DELETE FROM identity_links
                WHERE rowid IN (
                    SELECT rowid FROM (
                        SELECT rowid,
                               ROW_NUMBER() OVER (
                                   PARTITION BY discord_user_id, COALESCE(github_user_normalized, '')
                                   ORDER BY verified DESC, created_at DESC
                               ) AS rn
                        FROM identity_links
                    ) WHERE rn > 1
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_identity_links_discord_github_norm "
                "ON identity_links (discord_user_id, github_user_normalized)"
            )
            _dedupe_contributions(conn)
            # Issue requests: contributor requests for assignment, mentor reviews
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS issue_requests (
                    request_id TEXT PRIMARY KEY,
                    discord_user_id TEXT NOT NULL,
                    github_user TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    issue_url TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE INDEX IF NOT EXISTS idx_issue_requests_status ON issue_requests (status);
                CREATE INDEX IF NOT EXISTS idx_issue_requests_created ON issue_requests (created_at);
                CREATE TABLE IF NOT EXISTS notifications_sent (
                    dedupe_key TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    github_user TEXT NOT NULL,
                    discord_user_id TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    target TEXT NOT NULL,
                    channel_id TEXT,
                    sent_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_notifications_sent_github_user ON notifications_sent (github_user);
                CREATE INDEX IF NOT EXISTS idx_notifications_sent_discord_user ON notifications_sent (discord_user_id);
                CREATE TABLE IF NOT EXISTS social_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    discord_user_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    profile_handle TEXT NOT NULL,
                    display_value TEXT NOT NULL,
                    verified INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(discord_user_id, platform)
                );
                CREATE INDEX IF NOT EXISTS idx_social_profiles_discord_user 
                    ON social_profiles (discord_user_id);
                CREATE INDEX IF NOT EXISTS idx_social_profiles_platform 
                    ON social_profiles (platform);
                CREATE TABLE IF NOT EXISTS pr_channel_announcements (
                    repo TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    channel_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    pr_title TEXT,
                    author_github TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (repo, pr_number)
                );
                CREATE INDEX IF NOT EXISTS idx_pr_channel_announcements_status
                    ON pr_channel_announcements (status);
                CREATE TABLE IF NOT EXISTS issue_channel_announcements (
                    repo TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    channel_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    issue_title TEXT,
                    author_github TEXT,
                    assignee_github TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (repo, issue_number)
                );
                CREATE INDEX IF NOT EXISTS idx_issue_channel_announcements_status
                    ON issue_channel_announcements (status);
                CREATE INDEX IF NOT EXISTS idx_contributions_created_at
                    ON contributions (created_at);
                CREATE INDEX IF NOT EXISTS idx_notifications_sent_sent_at
                    ON notifications_sent (sent_at);
                CREATE INDEX IF NOT EXISTS idx_identity_links_verified_expires_at
                    ON identity_links (verified, expires_at);

                CREATE TABLE IF NOT EXISTS issue_inactivity_tracking (
                    repo TEXT NOT NULL,
                    issue_number INTEGER NOT NULL,
                    github_user TEXT NOT NULL,
                    assigned_at TEXT NOT NULL,
                    last_activity_at TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL,
                    reminder_sent_at TEXT,
                    escalated_at TEXT,
                    status TEXT NOT NULL DEFAULT 'assigned',
                    PRIMARY KEY (repo, issue_number, github_user)
                );
                CREATE INDEX IF NOT EXISTS idx_issue_inactivity_status
                    ON issue_inactivity_tracking (status);
                CREATE TABLE IF NOT EXISTS repo_channel_routes (
                    repo TEXT PRIMARY KEY COLLATE NOCASE,
                    channel_id TEXT NOT NULL,
                    set_by_discord_id TEXT,
                    set_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pr_head_observations (
                    repo TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    first_seen_after TEXT NOT NULL,
                    PRIMARY KEY (repo, pr_number, head_sha)
                );
                CREATE TABLE IF NOT EXISTS inactivity_ooo_intervals (
                    discord_user_id TEXT NOT NULL,
                    github_user TEXT NOT NULL COLLATE NOCASE,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    PRIMARY KEY (discord_user_id, github_user, started_at)
                );
                CREATE TABLE IF NOT EXISTS contributor_availability (
                    discord_user_id TEXT PRIMARY KEY,
                    github_user TEXT,
                    unavailable_until TEXT NOT NULL,
                    reason TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_contributor_availability_until
                    ON contributor_availability (unavailable_until);
                """
            )
            _add_pr_timeline_columns(conn)

    def record_contributions(self, events: Iterable[ContributionEvent]) -> int:
        """Store new events; events already stored (e.g. re-fetched at the sync cursor) are skipped.

        Returns the number of rows actually inserted.
        """
        stored = 0
        with self._connect() as conn:
            for event in events:
                created_at = _ensure_utc(event.created_at).isoformat()
                if _contribution_event_already_stored(conn, event, created_at):
                    continue
                payload_json = json.dumps(event.payload, separators=(",", ":"))
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO contributions
                        (github_user, event_type, repo, created_at, payload_json, dedupe_key)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.github_user,
                        event.event_type,
                        event.repo,
                        created_at,
                        payload_json,
                        _contribution_dedupe_key(
                            event.github_user, event.event_type, event.repo, created_at, payload_json
                        ),
                    ),
                )
                stored += cur.rowcount
        return stored

    def list_contributions(self, since: datetime) -> Sequence[ContributionEvent]:
        since_utc = _ensure_utc(since)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT github_user, event_type, repo, created_at, payload_json
                FROM contributions
                WHERE created_at >= ?
                ORDER BY created_at ASC, id ASC
                """,
                (since_utc.isoformat(),),
            ).fetchall()
        return [
            ContributionEvent(
                github_user=row["github_user"],
                event_type=row["event_type"],
                repo=row["repo"],
                created_at=_parse_utc(row["created_at"]),
                payload=json.loads(row["payload_json"]),
            )
            for row in rows
        ]

    def list_contribution_summaries(
        self,
        period_start: datetime,
        period_end: datetime,
        weights: dict[str, int] | None = None,
        difficulty_weights: dict[str, int] | None = None,
    ) -> Sequence[ContributionSummary]:
        if weights is not None or difficulty_weights is not None:
            raise ValueError(
                "Score arguments are deprecated in SqliteStorage.list_contribution_summaries; "
                "pass no scoring arguments."
            )
        start_utc = _ensure_utc(period_start)
        end_utc = _ensure_utc(period_end)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT github_user, event_type, repo, created_at, payload_json
                FROM contributions
                WHERE created_at >= ? AND created_at <= ?
                ORDER BY github_user ASC, created_at ASC
                """,
                (start_utc.isoformat(), end_utc.isoformat()),
            ).fetchall()

            display_users: dict[str, str] = {}
            summaries: dict[str, dict[str, int]] = {}
            for row in rows:
                raw_user = (row["github_user"] or "").strip()
                user_key = raw_user.lower()
                if not user_key:
                    continue
                if user_key not in display_users or (
                    raw_user != user_key and display_users[user_key] == user_key
                ):
                    display_users[user_key] = raw_user

                event_type = row["event_type"]
                bucket = summaries.setdefault(
                    user_key,
                    {
                        "issues_opened": 0,
                        "prs_opened": 0,
                        "prs_merged": 0,
                        "prs_reviewed": 0,
                        "comments": 0,
                        "total_score": 0,
                    },
                )
                if event_type == "issue_opened":
                    bucket["issues_opened"] += 1
                elif event_type == "pr_opened":
                    bucket["prs_opened"] += 1
                elif event_type == "pr_merged":
                    bucket["prs_merged"] += 1
                elif event_type == "pr_reviewed":
                    bucket["prs_reviewed"] += 1
                elif event_type == "comment":
                    bucket["comments"] += 1

            if display_users:
                placeholders = ",".join("?" for _ in display_users)
                try:
                    id_rows = conn.execute(
                        f"""
                        SELECT github_user, github_user_normalized
                        FROM identity_links
                        WHERE github_user_normalized IN ({placeholders}) AND verified = 1
                        """,
                        list(display_users.keys()),
                    ).fetchall()
                    for id_row in id_rows:
                        canon = (id_row["github_user"] or "").strip()
                        norm = (id_row["github_user_normalized"] or "").strip().lower()
                        if canon and norm in display_users:
                            display_users[norm] = canon
                except (sqlite3.OperationalError, sqlite3.DatabaseError):
                    pass

        return [
            ContributionSummary(
                github_user=display_users.get(user_key, user_key),
                issues_opened=counts["issues_opened"],
                prs_opened=counts["prs_opened"],
                prs_merged=counts["prs_merged"],
                prs_reviewed=counts["prs_reviewed"],
                comments=counts["comments"],
                total_score=counts["total_score"],
                period_start=start_utc,
                period_end=end_utc,
            )
            for user_key, counts in sorted(summaries.items(), key=lambda item: item[0])
        ]

    def upsert_scores(self, scores: Sequence[Score]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO scores (github_user, period_start, period_end, points, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(github_user, period_start, period_end)
                DO UPDATE SET points = excluded.points, updated_at = excluded.updated_at
                """,
                [
                    (
                        score.github_user,
                        _ensure_utc(score.period_start).isoformat(),
                        _ensure_utc(score.period_end).isoformat(),
                        score.points,
                        now,
                    )
                    for score in scores
                ],
            )

    def get_scores(self) -> Sequence[Score]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT github_user, period_start, period_end, points
                FROM scores
                ORDER BY points DESC
                """
            ).fetchall()
        return [
            Score(
                github_user=row["github_user"],
                period_start=_parse_utc(row["period_start"]),
                period_end=_parse_utc(row["period_end"]),
                points=row["points"],
            )
            for row in rows
        ]

    def get_cursor(self, source: str) -> datetime | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT cursor FROM cursors WHERE source = ?", (source,)
            ).fetchone()
        if not row:
            return None
        return _parse_utc(row["cursor"])

    def set_cursor(self, source: str, cursor: datetime) -> None:
        cursor_utc = _ensure_utc(cursor)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cursors (source, cursor)
                VALUES (?, ?)
                ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor
                """,
                (source, cursor_utc.isoformat()),
            )

    def list_cursors(self, prefix: str) -> dict[str, datetime]:
        """Return every cursor whose source starts with ``prefix``, keyed by source."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT source, cursor FROM cursors WHERE substr(source, 1, ?) = ?",
                (len(prefix), prefix),
            ).fetchall()
        return {row["source"]: _parse_utc(row["cursor"]) for row in rows}

    def delete_cursor(self, source: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM cursors WHERE source = ?", (source,))

    def commit_sync_cursors(
        self,
        *,
        inflight_key: str | None,
        github_cursor: datetime | None,
        expected_prior_github: datetime | None = None,
        save_retry_cursors: dict[str, datetime] | None = None,
        clear_retry_repos: Iterable[str] = (),
    ) -> bool:
        """Atomically verify inflight lease and commit sync cursors without moving 'github' backwards."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if inflight_key is not None:
                lease_row = conn.execute(
                    "SELECT 1 FROM cursors WHERE source = ?",
                    (inflight_key,),
                ).fetchone()
                if lease_row is None:
                    return False
            existing_github: datetime | None = None
            existing_row = conn.execute(
                "SELECT cursor FROM cursors WHERE source = 'github'"
            ).fetchone()
            if existing_row and isinstance(existing_row["cursor"], str) and existing_row["cursor"].strip():
                try:
                    existing_github = _parse_utc(existing_row["cursor"])
                except ValueError:
                    existing_github = None

            stale_against_newer_sync = False
            if existing_github is not None and expected_prior_github is not None:
                if existing_github > _ensure_utc(expected_prior_github):
                    stale_against_newer_sync = True

            if github_cursor is not None:
                target_utc = _ensure_utc(github_cursor)
                should_update = existing_github is None or existing_github < target_utc
                if existing_github is not None and existing_github > target_utc:
                    stale_against_newer_sync = True
                if should_update:
                    conn.execute(
                        """
                        INSERT INTO cursors (source, cursor)
                        VALUES ('github', ?)
                        ON CONFLICT(source) DO UPDATE SET cursor = excluded.cursor
                        """,
                        (target_utc.isoformat(),),
                    )
            for repo, restart in (save_retry_cursors or {}).items():
                conn.execute(
                    """
                    INSERT INTO cursors (source, cursor)
                    VALUES (?, ?)
                    ON CONFLICT(source) DO UPDATE SET cursor = CASE
                        WHEN excluded.cursor < cursors.cursor THEN excluded.cursor
                        ELSE cursors.cursor
                    END
                    """,
                    (f"github:retry:{repo}", _ensure_utc(restart).isoformat()),
                )
            if not stale_against_newer_sync:
                for repo in clear_retry_repos:
                    conn.execute(
                        "DELETE FROM cursors WHERE source = ?",
                        (f"github:retry:{repo}",),
                    )
            return True

    def create_identity_claim(
        self,
        discord_user_id: str,
        github_user: str,
        verification_code: str,
        expires_at: datetime,
        *,
        max_age_days: int | None = None,
    ) -> None:
        """Create or refresh an identity claim for (discord_user_id, github_user).

        Impersonation protection:
        - If github_user is already verified for a different discord_user_id, reject.
        - Pending claims by different Discord users for the same github_user may coexist, each with
          its own verification code. Only the user who proves control of the GitHub account can
          verify, and verifying removes the competing pending claims (see mark_identity_verified).
          Allowing them keeps one user from locking the real owner out by re-running /link.
        - Expired pending claims for github_user under a different discord_user_id are removed.

        Stale refresh:
        - If already verified for same pair and stale (per max_age_days), allow creating new claim to refresh.
        """
        now = datetime.now(timezone.utc)
        expires_utc = _ensure_utc(expires_at)
        gh_norm = github_user.strip().lower()
        with self._connect() as conn:
            # Verified github_user (case-insensitive) owned by someone else -> reject
            row = conn.execute(
                """
                SELECT discord_user_id
                FROM identity_links
                WHERE github_user_normalized = ? AND verified = 1
                """,
                (gh_norm,),
            ).fetchone()
            if row and row["discord_user_id"] != discord_user_id:
                raise ValueError("github_user is already verified for another Discord user")

            # Delete only expired pending rows for this github_user; active claims and unlinked history stay
            conn.execute(
                """
                DELETE FROM identity_links
                WHERE github_user_normalized = ?
                  AND verified = 0
                  AND unlinked_at IS NULL
                  AND (expires_at IS NULL OR expires_at <= ?)
                """,
                (gh_norm, now.isoformat()),
            )

            # Enforce one verified mapping per discord user (prevent accidental multi-link)
            # Exception: allow refresh if verified identity is stale
            row = conn.execute(
                """
                SELECT github_user, github_user_normalized, verified, verified_at
                FROM identity_links
                WHERE discord_user_id = ? AND github_user_normalized = ?
                """,
                (discord_user_id, gh_norm),
            ).fetchone()
            if row and int(row["verified"] or 0) == 1:
                # Check if stale
                is_stale = False
                if max_age_days is not None and max_age_days > 0:
                    verified_at_raw = row["verified_at"]
                    if verified_at_raw:
                        verified_at = _parse_utc(verified_at_raw)
                        age_days = (now - verified_at).days
                        if age_days >= max_age_days:
                            is_stale = True
                if not is_stale:
                    raise ValueError("This Discord user and GitHub user are already verified; cannot create a new claim")

            row = conn.execute(
                """
                SELECT github_user_normalized
                FROM identity_links
                WHERE discord_user_id = ? AND verified = 1
                """,
                (discord_user_id,),
            ).fetchone()
            if row and row["github_user_normalized"] != gh_norm:
                raise ValueError("discord_user_id is already verified for another GitHub user")

            conn.execute(
                """
                INSERT INTO identity_links (
                    discord_user_id, github_user, github_user_normalized, verified, verification_code, expires_at, created_at, verified_at
                )
                VALUES (?, ?, ?, 0, ?, ?, ?, NULL)
                ON CONFLICT(discord_user_id, github_user_normalized)
                DO UPDATE SET
                    github_user = excluded.github_user,
                    verified = 0,
                    verification_code = excluded.verification_code,
                    expires_at = excluded.expires_at,
                    created_at = excluded.created_at,
                    verified_at = NULL,
                    unlinked_at = NULL
                """,
                (
                    discord_user_id,
                    github_user,
                    gh_norm,
                    verification_code,
                    expires_utc.isoformat(),
                    now.isoformat(),
                ),
            )

    def get_identity_link(self, discord_user_id: str, github_user: str) -> dict | None:
        if not self._read_only:
            self.init_schema()
        gh_norm = github_user.strip().removeprefix("@").strip().lower()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT discord_user_id, github_user, verified, verification_code,
                       expires_at, created_at, verified_at, unlinked_at
                FROM identity_links
                WHERE discord_user_id = ? AND github_user_normalized = ?
                """,
                (discord_user_id, gh_norm),
            ).fetchone()
        return dict(row) if row else None

    def mark_identity_verified(
        self,
        discord_user_id: str,
        github_user: str,
        *,
        expected_verification_code: str | None = None,
    ) -> None:
        gh_norm = github_user.strip().lower()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT discord_user_id
                FROM identity_links
                WHERE github_user_normalized = ? AND verified = 1 AND discord_user_id != ?
                """,
                (gh_norm, discord_user_id),
            ).fetchone()
            if row:
                raise ValueError("github_user is already verified for another Discord user")
            row = conn.execute(
                """
                SELECT github_user_normalized
                FROM identity_links
                WHERE discord_user_id = ? AND verified = 1 AND github_user_normalized != ?
                """,
                (discord_user_id, gh_norm),
            ).fetchone()
            if row:
                raise ValueError("discord_user_id is already verified for another GitHub user")
            now_dt = datetime.now(timezone.utc)
            now = now_dt.isoformat()
            if expected_verification_code is not None:
                cursor = conn.execute(
                    """
                    UPDATE identity_links
                    SET verified = 1,
                        verified_at = ?,
                        verification_code = NULL,
                        expires_at = NULL,
                        unlinked_at = NULL
                    WHERE discord_user_id = ?
                      AND github_user_normalized = ?
                      AND verified = 0
                      AND unlinked_at IS NULL
                      AND verification_code = ?
                      AND expires_at IS NOT NULL
                      AND expires_at > ?
                    """,
                    (now, discord_user_id, gh_norm, expected_verification_code, now),
                )
                if cursor.rowcount != 1:
                    current = conn.execute(
                        """
                        SELECT verified, verification_code, expires_at, unlinked_at
                        FROM identity_links
                        WHERE discord_user_id = ? AND github_user_normalized = ?
                        """,
                        (discord_user_id, gh_norm),
                    ).fetchone()
                    if (
                        current
                        and int(current["verified"] or 0) == 1
                        and current["unlinked_at"] is None
                    ):
                        return
                    if (
                        current
                        and int(current["verified"] or 0) == 0
                        and current["unlinked_at"] is None
                        and current["verification_code"] == expected_verification_code
                        and (
                            not current["expires_at"]
                            or _parse_utc(current["expires_at"]) <= now_dt
                        )
                    ):
                        raise IdentityClaimExpiredError(
                            "Identity verification code expired during verification; please try again."
                        )
                    raise IdentityClaimChangedError(
                        "Pending identity claim changed or was replaced during verification; please try again."
                    )
            else:
                conn.execute(
                    """
                    UPDATE identity_links
                    SET verified = 1,
                        verified_at = ?,
                        verification_code = NULL,
                        expires_at = NULL,
                        unlinked_at = NULL
                    WHERE discord_user_id = ? AND github_user_normalized = ?
                    """,
                    (now, discord_user_id, gh_norm),
                )
            # The owner proved control of the account: drop competing pending claims for it,
            # while preserving historical unlinked rows (unlinked_at IS NOT NULL).
            conn.execute(
                """
                DELETE FROM identity_links
                WHERE github_user_normalized = ?
                  AND verified = 0
                  AND unlinked_at IS NULL
                  AND discord_user_id != ?
                """,
                (gh_norm, discord_user_id),
            )

    def unlink_identity(
        self, discord_user_id: str, cooldown_hours: int
    ) -> dict | None:
        """Unlink the verified identity for this Discord user (set verified=0, unlinked_at=now).
        Rows are never deleted. Returns unlink info for audit, or None if no verified link.
        Raises ValueError if inside cooldown window.
        Read-check-write is done in a single connection to avoid TOCTOU races.
        """
        from datetime import timedelta

        self.init_schema()
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT discord_user_id, github_user, verified_at
                FROM identity_links
                WHERE discord_user_id = ? AND verified = 1
                """,
                (discord_user_id,),
            ).fetchone()
            if not row:
                return None
            verified_at_raw = row["verified_at"]
            if not verified_at_raw:
                return None
            verified_at = _parse_utc(verified_at_raw)
            cooldown = timedelta(hours=cooldown_hours)
            if now - verified_at < cooldown:
                remaining = (verified_at + cooldown) - now
                total_seconds = int(remaining.total_seconds())
                hours, rem = divmod(total_seconds, 3600)
                minutes, _ = divmod(rem, 60)
                if hours > 0:
                    remaining_str = f"{hours}h {minutes}m"
                else:
                    remaining_str = f"{minutes}m"
                raise ValueError(
                    f"Identity was verified recently. You can unlink after {remaining_str}."
                )
            github_user = row["github_user"]
            conn.execute(
                """
                UPDATE identity_links
                SET verified = 0, unlinked_at = ?
                WHERE discord_user_id = ? AND github_user = ?
                """,
                (now_iso, discord_user_id, github_user),
            )
        return {
            "discord_user_id": discord_user_id,
            "github_user": github_user,
            "verified_at": verified_at_raw,
            "unlinked_at": now_iso,
        }

    def list_verified_identity_mappings(self) -> list[IdentityMapping]:
        """Return verified identity mappings for engine usage."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT discord_user_id, github_user
                FROM identity_links
                WHERE verified = 1
                ORDER BY discord_user_id ASC
                """
            ).fetchall()
        return [
            IdentityMapping(github_user=row["github_user"], discord_user_id=row["discord_user_id"])
            for row in rows
        ]

    def get_identity_links_for_discord_user(self, discord_user_id: str) -> list[dict]:
        """Return all identity link rows for a Discord user (verified and pending).
        Optional method; not part of the Storage protocol. Used for /profile and identity commands.
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT discord_user_id, github_user, verified, verification_code,
                       expires_at, created_at, verified_at, unlinked_at
                FROM identity_links
                WHERE discord_user_id = ? AND unlinked_at IS NULL
                ORDER BY verified DESC, created_at DESC
                """,
                (discord_user_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_identity_status(self, discord_user_id: str, max_age_days: int | None = None) -> dict:
        """Read-only: return current identity status for a Discord user.
        Returns dict with github_user, status ('verified'|'verified_stale'|'pending'|'not_linked'),
        verified_at (UTC ISO or None), is_stale (bool).
        Does not modify data, auto-verify, or clean expired claims.
        
        Args:
            discord_user_id: Discord user ID to check
            max_age_days: Optional max age in days for verified identities. If set and verified_at
                         is older than this, status will be 'verified_stale' and is_stale=True.
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT discord_user_id, github_user, verified, verified_at
                FROM identity_links
                WHERE discord_user_id = ? AND (unlinked_at IS NULL)
                ORDER BY verified DESC, created_at DESC
                LIMIT 1
                """,
                (discord_user_id,),
            ).fetchone()
        if not row:
            return {"github_user": None, "status": "not_linked", "verified_at": None, "is_stale": False}
        if int(row["verified"] or 0) == 1:
            verified_at_raw = row["verified_at"]
            is_stale = False
            status = "verified"
            if verified_at_raw and max_age_days is not None and max_age_days > 0:
                verified_at = _parse_utc(verified_at_raw)
                age_days = (datetime.now(timezone.utc) - verified_at).days
                if age_days >= max_age_days:
                    is_stale = True
                    status = "verified_stale"
            return {
                "github_user": row["github_user"],
                "status": status,
                "verified_at": verified_at_raw,
                "is_stale": is_stale,
            }
        return {
            "github_user": row["github_user"],
            "status": "pending",
            "verified_at": None,
            "is_stale": False,
        }

    def insert_issue_request(
        self,
        request_id: str,
        discord_user_id: str,
        github_user: str,
        owner: str,
        repo: str,
        issue_number: int,
        issue_url: str,
    ) -> None:
        """Store a new issue assignment request. Status is pending."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO issue_requests (
                    request_id, discord_user_id, github_user, owner, repo,
                    issue_number, issue_url, created_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (request_id, discord_user_id, github_user, owner, repo, issue_number, issue_url, now),
            )

    def list_pending_issue_requests(self) -> list[dict]:
        """Return all issue requests with status pending, ordered by created_at ascending."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT request_id, discord_user_id, github_user, owner, repo,
                       issue_number, issue_url, created_at, status
                FROM issue_requests
                WHERE status = 'pending'
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_issue_request(self, request_id: str) -> dict | None:
        """Return a single issue request by request_id, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT request_id, discord_user_id, github_user, owner, repo, issue_number, issue_url, created_at, status FROM issue_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
        return dict(row) if row else None

    def update_issue_request_status(self, request_id: str, status: str) -> None:
        """Update request status to approved, rejected, or cancelled."""
        if status not in ("pending", "approved", "rejected", "cancelled"):
            raise ValueError(f"Invalid status: {status}")
        with self._connect() as conn:
            conn.execute("UPDATE issue_requests SET status = ? WHERE request_id = ?", (status, request_id))

    def append_audit_event(self, event: dict) -> None:
        """Append a single audit event (append-only) to data_dir/audit_events.jsonl.
        Optional method; not part of the Storage protocol.
        """
        path = self._db_path.parent / "audit_events.jsonl"
        payload = dict(event)
        if "timestamp" not in payload:
            payload["timestamp"] = datetime.now(timezone.utc).isoformat()
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with path.open("a", encoding="utf-8") as f:
            f.write(line)

    def list_audit_events(self) -> list[dict]:
        """Read-only: return all audit events from audit_events.jsonl.
        Returns empty list if file doesn't exist. Does not modify data.
        Optional method; not part of the Storage protocol.
        """
        path = self._db_path.parent / "audit_events.jsonl"
        events = []
        if path.exists():
            with path.open(encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            events.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
        return events

    def was_notification_sent(self, dedupe_key: str) -> bool:
        """Check if notification was already sent (deduplication)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM notifications_sent WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
        return row is not None

    def notification_sent_at(self, dedupe_key: str) -> datetime | None:
        """Return when a notification was sent, or None if it was not sent."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT sent_at FROM notifications_sent WHERE dedupe_key = ?",
                (dedupe_key,),
            ).fetchone()
        return _parse_utc(row["sent_at"]) if row else None

    def claim_notification_sent(
        self,
        dedupe_key: str,
        event: Any,
        discord_user_id: str,
        channel_id: str | None,
        target_github_user: str | None = None,
    ) -> bool:
        """Atomically claim a dedupe key. Returns True only for the first claimant."""
        now = datetime.now(timezone.utc).isoformat()
        target = str(event.payload.get("issue_number") or event.payload.get("pr_number") or "")
        github_user = target_github_user or event.github_user
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO notifications_sent
                (dedupe_key, event_type, github_user, discord_user_id, repo, target, channel_id, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedupe_key,
                    event.event_type,
                    github_user,
                    discord_user_id,
                    event.repo,
                    target,
                    channel_id,
                    now,
                ),
            )
            return cur.rowcount == 1

    def release_notification_claim(self, dedupe_key: str) -> None:
        """Delete a claimed notification row so a later attempt can retry."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM notifications_sent WHERE dedupe_key = ?",
                (dedupe_key,),
            )

    def save_pr_channel_announcement(
        self,
        *,
        repo: str,
        pr_number: int,
        channel_id: str,
        message_id: str,
        pr_title: str | None = None,
        author_github: str | None = None,
        status: str = "open",
        created_at: datetime | str | None = None,
    ) -> None:
        """Track a newly posted PR-opened channel message (future lifecycle edits only).

        ``created_at`` should be the GitHub PR creation time so lifecycle embeds
        can show ``Created by … on YYYY-MM-DD``. Defaults to now when omitted.
        """
        now = datetime.now(timezone.utc).isoformat()
        created = _normalize_announcement_created_at(created_at) or now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pr_channel_announcements
                (repo, pr_number, channel_id, message_id, status, pr_title, author_github, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, pr_number) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    message_id = excluded.message_id,
                    status = excluded.status,
                    pr_title = COALESCE(excluded.pr_title, pr_channel_announcements.pr_title),
                    author_github = COALESCE(excluded.author_github, pr_channel_announcements.author_github),
                    updated_at = excluded.updated_at
                """,
                (
                    repo,
                    int(pr_number),
                    channel_id,
                    message_id,
                    status,
                    pr_title,
                    author_github,
                    created,
                    now,
                ),
            )

    @staticmethod
    def _find_pr_channel_announcement(
        conn: sqlite3.Connection, repo: str, pr_number: int
    ) -> sqlite3.Row | None:
        """Resolve an exact match first, or a unique case-insensitive alias."""
        select = "SELECT * FROM pr_channel_announcements"
        params = (repo, int(pr_number))
        row = conn.execute(select + " WHERE repo = ? AND pr_number = ?", params).fetchone()
        if row is not None:
            return row
        rows = conn.execute(
            select + " WHERE repo = ? COLLATE NOCASE AND pr_number = ? LIMIT 2",
            params,
        ).fetchall()
        if len(rows) > 1:
            # Existing case variants may refer to different Discord messages.
            logger.warning(
                "Ambiguous case-insensitive PR announcement for %s#%s", repo, pr_number
            )
            return None
        return rows[0] if rows else None

    def get_pr_channel_announcement(self, repo: str, pr_number: int) -> dict | None:
        """Return an exact or unique case-insensitive tracked PR announcement."""
        with self._connect() as conn:
            row = self._find_pr_channel_announcement(conn, repo, pr_number)
        if not row:
            return None
        return {
            "repo": row["repo"],
            "pr_number": row["pr_number"],
            "channel_id": row["channel_id"],
            "message_id": row["message_id"],
            "status": row["status"],
            "pr_title": row["pr_title"],
            "author_github": row["author_github"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def mark_pr_channel_announcement_status(
        self, repo: str, pr_number: int, status: str
    ) -> None:
        """Update lifecycle status for a tracked PR channel announcement."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pr_channel_announcements
                SET status = ?, updated_at = ?
                WHERE repo = ? AND pr_number = ?
                """,
                (status, now, repo, int(pr_number)),
            )

    def observe_pr_heads(
        self, heads: Iterable[tuple[str, int, str]], *, now: datetime | None = None
    ) -> list[tuple[str, int]]:
        """Record the current head SHA of open tracked PRs; return PRs whose head changed.

        The first observation of a PR only stores its head (no change reported). A new
        head is remembered with the previous check time as a lower bound on its push time
        and the PR is queued for a timeline refresh.
        """
        now_iso = _ensure_utc(now or datetime.now(timezone.utc)).isoformat()
        changed: list[tuple[str, int]] = []
        with self._connect() as conn:
            for repo, pr_number, head_sha in heads:
                if not head_sha:
                    continue
                row = self._find_pr_channel_announcement(conn, repo, pr_number)
                if row is None or row["status"] != "open":
                    continue
                repo = row["repo"]
                if row["last_head_sha"] and row["last_head_sha"] != head_sha:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO pr_head_observations
                            (repo, pr_number, head_sha, first_seen_after)
                        VALUES (?, ?, ?, ?)
                        """,
                        (repo, int(pr_number), head_sha, row["head_checked_at"] or now_iso),
                    )
                    conn.execute(
                        """
                        UPDATE pr_channel_announcements
                        SET last_head_sha = ?, head_checked_at = ?, needs_refresh = 1
                        WHERE repo = ? AND pr_number = ?
                        """,
                        (head_sha, now_iso, repo, int(pr_number)),
                    )
                    changed.append((repo, int(pr_number)))
                else:
                    conn.execute(
                        """
                        UPDATE pr_channel_announcements
                        SET last_head_sha = ?, head_checked_at = ?
                        WHERE repo = ? AND pr_number = ?
                        """,
                        (head_sha, now_iso, repo, int(pr_number)),
                    )
        return changed

    def get_pr_head_observations(self, repo: str, pr_number: int) -> dict[str, datetime]:
        """Head SHA → lower bound on when Gitcord first saw it pushed."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT head_sha, first_seen_after FROM pr_head_observations
                WHERE repo = ? AND pr_number = ?
                """,
                (repo, int(pr_number)),
            ).fetchall()
        return {row["head_sha"]: _parse_utc(row["first_seen_after"]) for row in rows}

    def mark_pr_announcements_for_refresh(self, keys: Iterable[tuple[str, int]]) -> None:
        with self._connect() as conn:
            for repo, pr_number in keys:
                row = self._find_pr_channel_announcement(conn, repo, pr_number)
                if row is None:
                    continue
                conn.execute(
                    """
                    UPDATE pr_channel_announcements SET needs_refresh = 1
                    WHERE repo = ? AND pr_number = ?
                    """,
                    (row["repo"], int(pr_number)),
                )

    def list_pr_announcements_needing_refresh(self, limit: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT repo, pr_number, channel_id, message_id, status, pr_title,
                       author_github, render_hash, refresh_failures
                FROM pr_channel_announcements
                WHERE needs_refresh = 1
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_pr_timeline_render(
        self,
        repo: str,
        pr_number: int,
        *,
        render_hash: str,
        status: str,
        pr_title: str | None,
    ) -> None:
        """Store what the post now shows and clear the refresh flag."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pr_channel_announcements
                SET render_hash = ?, status = ?, pr_title = COALESCE(?, pr_title),
                    needs_refresh = 0, refresh_failures = 0, updated_at = ?
                WHERE repo = ? AND pr_number = ?
                """,
                (render_hash, status, pr_title, now, repo, int(pr_number)),
            )

    def clear_pr_announcement_refresh(self, repo: str, pr_number: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pr_channel_announcements SET needs_refresh = 0, refresh_failures = 0
                WHERE repo = ? AND pr_number = ?
                """,
                (repo, int(pr_number)),
            )

    def record_pr_timeline_refresh_failure(
        self, repo: str, pr_number: int, *, give_up_after: int
    ) -> int:
        """Count a failed refresh; stop retrying after ``give_up_after`` failures in a row."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE pr_channel_announcements
                SET refresh_failures = refresh_failures + 1,
                    needs_refresh = CASE WHEN refresh_failures + 1 >= ? THEN 0 ELSE 1 END,
                    updated_at = ?
                WHERE repo = ? AND pr_number = ?
                """,
                (int(give_up_after), now, repo, int(pr_number)),
            )
            row = conn.execute(
                "SELECT refresh_failures FROM pr_channel_announcements WHERE repo = ? AND pr_number = ?",
                (repo, int(pr_number)),
            ).fetchone()
        return int(row["refresh_failures"]) if row else 0

    def count_pr_channel_announcements(self, status: str = "open") -> int:
        """Count tracked PR channel announcements with the given lifecycle status."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM pr_channel_announcements
                WHERE status = ?
                """,
                (status,),
            ).fetchone()
        return int(row["n"] if row else 0)

    def list_oldest_open_pr_announcements(self) -> list[dict]:
        """Open tracked PR announcements, oldest PR first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT repo, pr_number, pr_title, author_github, channel_id, message_id, created_at
                FROM pr_channel_announcements
                WHERE status = 'open'
                ORDER BY created_at ASC, repo ASC, pr_number ASC
                """
            ).fetchall()
        return [
            {
                "repo": row["repo"],
                "pr_number": int(row["pr_number"]),
                "pr_title": row["pr_title"],
                "author_github": row["author_github"],
                "channel_id": row["channel_id"],
                "message_id": row["message_id"],
                "created_at": _parse_utc(row["created_at"]),
            }
            for row in rows
        ]

    def save_issue_channel_announcement(
        self,
        *,
        repo: str,
        issue_number: int,
        channel_id: str,
        message_id: str,
        issue_title: str | None = None,
        author_github: str | None = None,
        assignee_github: str | None = None,
        status: str = "open",
        created_at: datetime | str | None = None,
    ) -> None:
        """Track a newly posted issue-opened channel message (future lifecycle edits).

        ``created_at`` should be the GitHub issue creation time so lifecycle embeds
        can show ``Created by … on YYYY-MM-DD``. Defaults to now when omitted.
        """
        now = datetime.now(timezone.utc).isoformat()
        created = _normalize_announcement_created_at(created_at) or now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO issue_channel_announcements
                (repo, issue_number, channel_id, message_id, status, issue_title,
                 author_github, assignee_github, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, issue_number) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    message_id = excluded.message_id,
                    status = excluded.status,
                    issue_title = COALESCE(excluded.issue_title, issue_channel_announcements.issue_title),
                    author_github = COALESCE(excluded.author_github, issue_channel_announcements.author_github),
                    assignee_github = COALESCE(
                        excluded.assignee_github, issue_channel_announcements.assignee_github
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    repo,
                    int(issue_number),
                    channel_id,
                    message_id,
                    status,
                    issue_title,
                    author_github,
                    assignee_github,
                    created,
                    now,
                ),
            )

    def get_issue_channel_announcement(self, repo: str, issue_number: int) -> dict | None:
        """Return tracked issue channel announcement or None."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT repo, issue_number, channel_id, message_id, status, issue_title,
                       author_github, assignee_github, created_at, updated_at
                FROM issue_channel_announcements
                WHERE repo = ? AND issue_number = ?
                """,
                (repo, int(issue_number)),
            ).fetchone()
        if not row:
            return None
        return {
            "repo": row[0],
            "issue_number": row[1],
            "channel_id": row[2],
            "message_id": row[3],
            "status": row[4],
            "issue_title": row[5],
            "author_github": row[6],
            "assignee_github": row[7],
            "created_at": row[8],
            "updated_at": row[9],
        }

    def get_issue_author(self, repo: str, issue_number: int) -> str | None:
        """Return cached GitHub author login for an issue from local storage, or None."""
        target = int(issue_number)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT author_github
                FROM issue_channel_announcements
                WHERE repo = ? AND issue_number = ?
                """,
                (repo, target),
            ).fetchone()
            if row and row[0]:
                return str(row[0]).strip() or None

            rows = conn.execute(
                """
                SELECT github_user, payload_json
                FROM contributions
                WHERE repo = ? AND event_type = 'issue_opened'
                ORDER BY id DESC
                """,
                (repo,),
            ).fetchall()
        for contrib_row in rows:
            try:
                payload = json.loads(contrib_row[1])
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            raw_num = payload.get("issue_number")
            try:
                if raw_num is not None and int(raw_num) == target:
                    author = str(contrib_row[0] or "").strip()
                    return author or None
            except (TypeError, ValueError):
                continue
        return None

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
        """Update tracked issue channel fields (status / assignee / title)."""
        now = datetime.now(timezone.utc).isoformat()
        sets: list[str] = ["updated_at = ?"]
        values: list[Any] = [now]
        if status is not None:
            sets.append("status = ?")
            values.append(status)
        if clear_assignee:
            sets.append("assignee_github = NULL")
        elif assignee_github is not None:
            sets.append("assignee_github = ?")
            values.append(assignee_github)
        if issue_title is not None:
            sets.append("issue_title = ?")
            values.append(issue_title)
        values.extend([repo, int(issue_number)])
        with self._connect() as conn:
            conn.execute(
                f"""
                UPDATE issue_channel_announcements
                SET {", ".join(sets)}
                WHERE repo = ? AND issue_number = ?
                """,
                tuple(values),
            )

    def set_repo_channel_route(
        self,
        repo: str,
        channel_id: str,
        *,
        set_by_discord_id: str | None = None,
    ) -> str | None:
        """Upsert a Discord-set repo → channel route. Returns the previous channel ID, if any."""
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT channel_id FROM repo_channel_routes WHERE repo = ?",
                (repo,),
            ).fetchone()
            previous = str(row["channel_id"]) if row else None
            conn.execute(
                """
                INSERT INTO repo_channel_routes (repo, channel_id, set_by_discord_id, set_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(repo) DO UPDATE SET
                    repo = excluded.repo,
                    channel_id = excluded.channel_id,
                    set_by_discord_id = excluded.set_by_discord_id,
                    set_at = excluded.set_at
                """,
                (repo, str(channel_id), set_by_discord_id, now),
            )
        self.append_audit_event({
            "actor_type": "discord_user",
            "actor_id": set_by_discord_id or "",
            "event_type": "repo_channel_route_set",
            "context": {
                "repo": repo,
                "old_channel_id": previous,
                "new_channel_id": str(channel_id),
            },
        })
        return previous

    def delete_repo_channel_route(
        self,
        repo: str,
        *,
        removed_by_discord_id: str | None = None,
    ) -> str | None:
        """Delete a Discord-set route. Returns the removed channel ID, or None if none existed."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT repo, channel_id FROM repo_channel_routes WHERE repo = ?",
                (repo,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("DELETE FROM repo_channel_routes WHERE repo = ?", (repo,))
        removed = str(row["channel_id"])
        self.append_audit_event({
            "actor_type": "discord_user",
            "actor_id": removed_by_discord_id or "",
            "event_type": "repo_channel_route_removed",
            "context": {
                "repo": str(row["repo"]),
                "old_channel_id": removed,
                "new_channel_id": None,
            },
        })
        return removed

    def list_repo_channel_routes(self) -> list[dict]:
        """Return all Discord-set routes ordered by repo name."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT repo, channel_id, set_by_discord_id, set_at
                FROM repo_channel_routes
                ORDER BY repo COLLATE NOCASE
                """
            ).fetchall()
        return [
            {
                "repo": str(r["repo"]),
                "channel_id": str(r["channel_id"]),
                "set_by_discord_id": r["set_by_discord_id"],
                "set_at": r["set_at"],
            }
            for r in rows
        ]

    def mark_notification_sent(
        self,
        dedupe_key: str,
        event: Any,
        discord_user_id: str,
        channel_id: str | None,
        target_github_user: str | None = None,
    ) -> None:
        """Mark notification as sent (deduplication tracking)."""
        now = datetime.now(timezone.utc).isoformat()
        target = str(event.payload.get("issue_number") or event.payload.get("pr_number") or "")
        # Use target_github_user if provided (for pr_reviewed), else event.github_user
        github_user = target_github_user or event.github_user
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO notifications_sent
                (dedupe_key, event_type, github_user, discord_user_id, repo, target, channel_id, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedupe_key,
                    event.event_type,
                    github_user,
                    discord_user_id,
                    event.repo,
                    target,
                    channel_id,
                    now,
                ),
            )

    # Social Profile Methods (Week 5 Day 5)
    
    def set_social_profile(
        self,
        discord_user_id: str,
        platform: str,
        profile_handle: str,
        display_value: str,
        *,
        verified: bool = False,
    ) -> dict:
        """Create or update a social profile for a Discord user.
        
        Args:
            discord_user_id: Discord user ID
            platform: Platform name (x, linkedin, bluesky, etc.)
            profile_handle: Normalized identifier (username or URL)
            display_value: User-friendly display value (URL or handle)
            verified: True when explicitly marking the profile verified
            
        Returns:
            dict with id, discord_user_id, platform, profile_handle, display_value, created_at, updated_at
        """
        self.init_schema()
        now = datetime.now(timezone.utc).isoformat()
        verified_int = 1 if verified else 0
        
        with self._connect() as conn:
            # SQLite LOWER() only folds ASCII; register Python .lower() so
            # legacy verified non-ASCII handles (e.g. "É" -> "é") stay verified.
            conn.create_function(
                "UNICODE_LOWER",
                1,
                lambda s: s.lower() if s is not None else None,
                deterministic=True,
            )
            # Preserve existing verified=1 only when the handle is unchanged
            # (case-insensitive) or caller explicitly sets verified=True.
            conn.execute(
                """
                INSERT INTO social_profiles
                (discord_user_id, platform, profile_handle, display_value, verified, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(discord_user_id, platform)
                DO UPDATE SET
                    profile_handle = excluded.profile_handle,
                    display_value = excluded.display_value,
                    verified = CASE
                        WHEN excluded.verified = 1 THEN 1
                        WHEN UNICODE_LOWER(social_profiles.profile_handle) = UNICODE_LOWER(excluded.profile_handle)
                            THEN social_profiles.verified
                        ELSE 0
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    discord_user_id,
                    platform.lower(),
                    profile_handle,
                    display_value,
                    verified_int,
                    now,
                    now,
                ),
            )
            
            # Get the inserted/updated row
            row = conn.execute(
                """
                SELECT id, discord_user_id, platform, profile_handle, display_value, verified, created_at, updated_at
                FROM social_profiles
                WHERE discord_user_id = ? AND platform = ?
                """,
                (discord_user_id, platform.lower()),
            ).fetchone()
        
        return dict(row) if row else {}

    def get_social_profile(self, discord_user_id: str, platform: str) -> dict | None:
        """Get a social profile for a Discord user.
        
        Args:
            discord_user_id: Discord user ID
            platform: Platform name
            
        Returns:
            dict with profile data or None if not found
        """
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, discord_user_id, platform, profile_handle, display_value, verified, created_at, updated_at
                FROM social_profiles
                WHERE discord_user_id = ? AND platform = ?
                """,
                (discord_user_id, platform.lower()),
            ).fetchone()
        
        return dict(row) if row else None
    
    def get_all_social_profiles(self, discord_user_id: str) -> list[dict]:
        """Get all social profiles for a Discord user.
        
        Args:
            discord_user_id: Discord user ID
            
        Returns:
            List of profile dicts
        """
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, discord_user_id, platform, profile_handle, display_value, verified, created_at, updated_at
                FROM social_profiles
                WHERE discord_user_id = ?
                ORDER BY platform ASC
                """,
                (discord_user_id,),
            ).fetchall()
        
        return [dict(row) for row in rows]
    
    def remove_social_profile(self, discord_user_id: str, platform: str) -> bool:
        """Remove a social profile.
        
        Args:
            discord_user_id: Discord user ID
            platform: Platform name
            
        Returns:
            True if profile was removed, False if not found
        """
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM social_profiles
                WHERE discord_user_id = ? AND platform = ?
                """,
                (discord_user_id, platform.lower()),
            )
            return cursor.rowcount > 0
    
    def update_social_profile_display(
        self,
        discord_user_id: str,
        platform: str,
        display_value: str,
    ) -> dict | None:
        """Update the display value of a social profile.
        
        Args:
            discord_user_id: Discord user ID
            platform: Platform name
            display_value: New display value
            
        Returns:
            Updated profile dict or None if not found
        """
        now = datetime.now(timezone.utc).isoformat()
        
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE social_profiles
                SET display_value = ?, updated_at = ?
                WHERE discord_user_id = ? AND platform = ?
                """,
                (display_value, now, discord_user_id, platform.lower()),
            )
            
            if cursor.rowcount == 0:
                return None
            
            row = conn.execute(
                """
                SELECT id, discord_user_id, platform, profile_handle, display_value, verified, created_at, updated_at
                FROM social_profiles
                WHERE discord_user_id = ? AND platform = ?
                """,
                (discord_user_id, platform.lower()),
            ).fetchone()
        
        return dict(row) if row else None

    def _select_canonical_inactivity_row(
        self,
        conn: sqlite3.Connection,
        repo: str,
        issue_number: int,
        clean_user: str,
    ) -> sqlite3.Row | None:
        """Select the canonical inactivity row across any legacy case-variant rows."""
        return conn.execute(
            """
            SELECT repo, issue_number, github_user, assigned_at, last_activity_at,
                   last_checked_at, reminder_sent_at, escalated_at, status
            FROM issue_inactivity_tracking
            WHERE repo = ? AND issue_number = ? AND LOWER(github_user) = ?
            ORDER BY assigned_at DESC,
                     last_activity_at DESC,
                     last_checked_at DESC,
                     CASE WHEN github_user = LOWER(github_user) THEN 0 ELSE 1 END ASC,
                     github_user ASC
            LIMIT 1
            """,
            (repo, issue_number, clean_user),
        ).fetchone()

    def track_issue_assignment(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        assigned_at: datetime,
        last_activity_at: datetime | None = None,
    ) -> None:
        """Upsert an issue assignment for inactivity tracking (case-insensitive on github_user)."""
        clean_user = (github_user or "").strip().lower()
        assigned_str = _ensure_utc(assigned_at).isoformat()
        act_str = _ensure_utc(last_activity_at or assigned_at).isoformat()
        now_str = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._select_canonical_inactivity_row(
                conn, repo, issue_number, clean_user
            )
            if existing is not None:
                stored_user = existing["github_user"]
                if existing["status"] in ("unassigned", "resolved"):
                    conn.execute(
                        """
                        UPDATE issue_inactivity_tracking
                        SET assigned_at = ?,
                            last_activity_at = ?,
                            last_checked_at = ?,
                            reminder_sent_at = NULL,
                            escalated_at = NULL,
                            status = 'assigned'
                        WHERE repo = ? AND issue_number = ? AND github_user = ?
                        """,
                        (assigned_str, act_str, now_str, repo, issue_number, stored_user),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE issue_inactivity_tracking
                        SET last_checked_at = ?
                        WHERE repo = ? AND issue_number = ? AND github_user = ?
                        """,
                        (now_str, repo, issue_number, stored_user),
                    )
                return

            conn.execute(
                """
                INSERT INTO issue_inactivity_tracking
                    (repo, issue_number, github_user, assigned_at, last_activity_at, last_checked_at, status)
                VALUES (?, ?, ?, ?, ?, ?, 'assigned')
                """,
                (repo, issue_number, clean_user, assigned_str, act_str, now_str),
            )

    def reset_issue_inactivity_tracking(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        assigned_at: datetime,
        last_activity_at: datetime | None = None,
    ) -> None:
        """Reset tracking for a re-assigned contributor (case-insensitive on github_user)."""
        clean_user = (github_user or "").strip().lower()
        assigned_str = _ensure_utc(assigned_at).isoformat()
        act_str = _ensure_utc(last_activity_at or assigned_at).isoformat()
        now_str = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._select_canonical_inactivity_row(
                conn, repo, issue_number, clean_user
            )
            if existing is not None:
                conn.execute(
                    """
                    UPDATE issue_inactivity_tracking
                    SET assigned_at = ?,
                        last_activity_at = ?,
                        last_checked_at = ?,
                        reminder_sent_at = NULL,
                        escalated_at = NULL,
                        status = 'assigned'
                    WHERE repo = ? AND issue_number = ? AND github_user = ?
                    """,
                    (assigned_str, act_str, now_str, repo, issue_number, existing["github_user"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO issue_inactivity_tracking
                        (repo, issue_number, github_user, assigned_at, last_activity_at, last_checked_at, reminder_sent_at, escalated_at, status)
                    VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 'assigned')
                    """,
                    (repo, issue_number, clean_user, assigned_str, act_str, now_str),
                )

    def update_issue_inactivity_activity(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        activity_at: datetime,
    ) -> None:
        """Update last_activity_at when contributor activity is detected, resetting status to 'assigned'."""
        clean_user = (github_user or "").strip().lower()
        act_str = _ensure_utc(activity_at).isoformat()
        now_str = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._select_canonical_inactivity_row(
                conn, repo, issue_number, clean_user
            )
            if existing is None:
                return
            conn.execute(
                """
                UPDATE issue_inactivity_tracking
                SET last_activity_at = ?,
                    last_checked_at = ?,
                    status = 'assigned',
                    reminder_sent_at = NULL
                WHERE repo = ? AND issue_number = ? AND github_user = ?
                """,
                (act_str, now_str, repo, issue_number, existing["github_user"]),
            )

    def record_issue_inactivity_reminder(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        reminder_sent_at: datetime,
    ) -> None:
        """Record that a reminder DM has been sent."""
        clean_user = (github_user or "").strip().lower()
        rem_str = _ensure_utc(reminder_sent_at).isoformat()
        now_str = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._select_canonical_inactivity_row(
                conn, repo, issue_number, clean_user
            )
            if existing is None:
                return
            conn.execute(
                """
                UPDATE issue_inactivity_tracking
                SET reminder_sent_at = ?,
                    last_checked_at = ?,
                    status = 'reminded'
                WHERE repo = ? AND issue_number = ? AND github_user = ?
                """,
                (rem_str, now_str, repo, issue_number, existing["github_user"]),
            )

    def record_issue_inactivity_escalation(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        escalated_at: datetime,
        status: str = "unassigned",
    ) -> None:
        """Record that an issue has been escalated / unassigned."""
        clean_user = (github_user or "").strip().lower()
        esc_str = _ensure_utc(escalated_at).isoformat()
        now_str = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._select_canonical_inactivity_row(
                conn, repo, issue_number, clean_user
            )
            if existing is None:
                return
            conn.execute(
                """
                UPDATE issue_inactivity_tracking
                SET escalated_at = ?,
                    last_checked_at = ?,
                    status = ?
                WHERE repo = ? AND issue_number = ? AND github_user = ?
                """,
                (esc_str, now_str, status, repo, issue_number, existing["github_user"]),
            )

    def get_issue_inactivity_record(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
    ) -> dict | None:
        """Get tracking record for a specific assignment (case-insensitive on github_user)."""
        clean_user = (github_user or "").strip().lower()
        with self._connect() as conn:
            row = self._select_canonical_inactivity_row(
                conn, repo, issue_number, clean_user
            )
            return dict(row) if row else None

    def list_active_issue_inactivity_trackers(
        self,
        repo: str | None = None,
    ) -> list[dict]:
        """List all active (not resolved or unassigned) tracking records."""
        with self._connect() as conn:
            if repo:
                rows = conn.execute(
                    """
                    SELECT repo, issue_number, github_user, assigned_at, last_activity_at,
                           last_checked_at, reminder_sent_at, escalated_at, status
                    FROM issue_inactivity_tracking
                    WHERE repo = ? AND status IN ('assigned', 'reminded')
                    ORDER BY assigned_at ASC
                    """,
                    (repo,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT repo, issue_number, github_user, assigned_at, last_activity_at,
                           last_checked_at, reminder_sent_at, escalated_at, status
                    FROM issue_inactivity_tracking
                    WHERE status IN ('assigned', 'reminded')
                    ORDER BY assigned_at ASC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def close_issue_inactivity_tracking(
        self,
        repo: str,
        issue_number: int,
        github_user: str | None = None,
        status: str = "resolved",
    ) -> None:
        """Mark issue tracking as resolved/closed (e.g. when issue is closed or unassigned)."""
        now_str = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            if github_user:
                clean_user = github_user.strip().lower()
                conn.execute(
                    """
                    UPDATE issue_inactivity_tracking
                    SET status = ?, last_checked_at = ?
                    WHERE repo = ? AND issue_number = ? AND LOWER(github_user) = ?
                    """,
                    (status, now_str, repo, issue_number, clean_user),
                )
            else:
                conn.execute(
                    """
                    UPDATE issue_inactivity_tracking
                    SET status = ?, last_checked_at = ?
                    WHERE repo = ? AND issue_number = ?
                    """,
                    (status, now_str, repo, issue_number),
                )

    def _ensure_db_path_if_present(self) -> bool:
        """Return True if the DB file exists; False if missing; raise OSError if non-file."""
        if not (self._db_path.exists() or self._db_path.is_symlink()):
            return False
        if not self._db_path.is_file():
            raise OSError(f"Database path exists and is not a regular file: {self._db_path}")
        return True

    def get_storage_diagnostics(self, *, now: datetime | None = None) -> dict:
        """Inspect SQLite health, journal mode, file size, and table row counts."""
        ref = _ensure_utc(now or datetime.now(timezone.utc)).isoformat()
        db_exists = self._ensure_db_path_if_present()
        if not db_exists:
            return {
                "db_path": str(self._db_path),
                "db_exists": False,
                "db_size_bytes": 0,
                "journal_mode": None,
                "integrity_ok": False,
                "table_counts": {},
                "expired_pending_claims": 0,
            }
        db_size = self._db_path.stat().st_size
        tables = (
            "contributions",
            "identity_links",
            "notifications_sent",
            "pr_channel_announcements",
            "issue_inactivity_tracking",
            "repo_channel_routes",
        )
        table_counts: dict[str, int] = {}
        with self._connect_inspect() as conn:
            journal_row = conn.execute("PRAGMA journal_mode").fetchone()
            journal_mode = str(journal_row[0]).lower() if journal_row else None
            integrity_row = conn.execute("PRAGMA integrity_check").fetchone()
            integrity_ok = bool(integrity_row and str(integrity_row[0]).lower() == "ok")
            existing_tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for tbl in tables:
                if tbl in existing_tables:
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                    table_counts[tbl] = int(cnt[0]) if cnt else 0
            expired_claims = 0
            if "identity_links" in existing_tables:
                exp_row = conn.execute(
                    "SELECT COUNT(*) FROM identity_links WHERE verified = 0 AND expires_at < ?",
                    (ref,),
                ).fetchone()
                expired_claims = int(exp_row[0]) if exp_row else 0

        return {
            "db_path": str(self._db_path),
            "db_exists": True,
            "db_size_bytes": db_size,
            "journal_mode": journal_mode,
            "integrity_ok": integrity_ok,
            "table_counts": table_counts,
            "expired_pending_claims": expired_claims,
        }

    def acquire_inflight_watermark(
        self,
        inflight_key: str,
        period_start: datetime,
        *,
        stale_before_epoch: int,
    ) -> tuple[datetime, dict[str, datetime]]:
        """Atomically reclaim stale in-flight watermarks, read cursors, and register ours."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("SELECT source, cursor FROM cursors").fetchall()
            global_cursor: datetime | None = None
            repo_retry_cursors: dict[str, datetime] = {}
            stale_inflight_sources: list[str] = []
            for row in rows:
                src = str(row["source"] or "")
                raw_val = row["cursor"]
                if src.startswith("github:inflight:"):
                    parts = src.split(":")
                    if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) < stale_before_epoch:
                        stale_inflight_sources.append(src)
                    continue
                if not isinstance(raw_val, str) or not raw_val.strip():
                    continue
                try:
                    parsed = _parse_utc(raw_val)
                except ValueError:
                    continue
                if src == "github":
                    global_cursor = parsed
                elif src.startswith("github:retry:"):
                    repo_name = src[len("github:retry:"):]
                    if repo_name:
                        repo_retry_cursors[repo_name] = max(parsed, period_start)
            for stale_src in stale_inflight_sources:
                conn.execute("DELETE FROM cursors WHERE source = ?", (stale_src,))
            prior_cursor = global_cursor or period_start
            watermark = min([prior_cursor, *repo_retry_cursors.values()])
            conn.execute(
                "INSERT OR REPLACE INTO cursors (source, cursor) VALUES (?, ?)",
                (inflight_key, watermark.isoformat()),
            )
            return prior_cursor, repo_retry_cursors

    def renew_inflight_watermark(
        self,
        inflight_key: str,
        new_inflight_key: str | None = None,
    ) -> bool:
        """Verify our in-flight watermark still exists and optionally renew its lease key."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT cursor FROM cursors WHERE source = ?",
                (inflight_key,),
            ).fetchone()
            if row is None:
                return False
            if new_inflight_key and new_inflight_key != inflight_key:
                conn.execute(
                    "UPDATE cursors SET source = ? WHERE source = ?",
                    (new_inflight_key, inflight_key),
                )
            return True

    def prune_stale_records(
        self,
        *,
        contribution_retention_days: int = 365,
        notification_retention_days: int = 180,
        expired_claim_grace_days: int = 7,
        activity_period_days: int = 30,
        prune_contributions: bool = False,
        dry_run: bool = False,
        batch_size: int = 1000,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Prune old notification dedupe keys, expired claims, and optional contributions.

        Notes:
        - ``prune_contributions`` defaults to ``False`` because ``/summary`` and role planning
          rely on historical ``pr_opened``, review, and issue events; ``pr_merged`` rows are
          always preserved.
        - Persisted sync cursors clamp ``notification_retention_days`` so an old cursor keeps
          dedupe keys for any still-replayable event.
        - Deletes run in batches (``batch_size``). SQLite requires ``VACUUM`` afterward if
          reclaimed pages must shrink the database file on disk.
        """
        for name, val in (
            ("contribution_retention_days", contribution_retention_days),
            ("notification_retention_days", notification_retention_days),
            ("expired_claim_grace_days", expired_claim_grace_days),
            ("activity_period_days", activity_period_days),
            ("batch_size", batch_size),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise ValueError(f"{name} must be a positive integer (>= 1).")

        if not self._ensure_db_path_if_present():
            return {
                "deleted_contributions": 0,
                "deleted_notifications": 0,
                "deleted_expired_claims": 0,
            }
        ref = _ensure_utc(now or datetime.now(timezone.utc))
        contrib_cutoff = (ref - timedelta(days=contribution_retention_days)).isoformat()
        claim_cutoff = (ref - timedelta(days=expired_claim_grace_days)).isoformat()

        def _batched_delete(
            conn: sqlite3.Connection,
            table: str,
            where_sql: str,
            params: tuple[Any, ...],
            existing_tables: set[str],
        ) -> int:
            if table not in existing_tables:
                return 0
            if dry_run:
                row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM {table} WHERE {where_sql}",
                    params,
                ).fetchone()
                return int(row["cnt"]) if row else 0
            deleted_total = 0
            last_rowid = 0
            while True:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    f"SELECT rowid FROM {table} WHERE rowid > ? AND ({where_sql}) "
                    "ORDER BY rowid ASC LIMIT ?",
                    (last_rowid, *params, batch_size),
                ).fetchall()
                if not rows:
                    break
                rowids = [(int(r[0]),) for r in rows]
                last_rowid = rowids[-1][0]
                for (rid,) in rowids:
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE rowid = ? AND ({where_sql})",
                        (rid, *params),
                    )
                    deleted_total += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                if len(rows) < batch_size:
                    break
            return deleted_total

        conn_ctx = self._connect_inspect() if dry_run else self._connect()
        with conn_ctx as conn:
            if not dry_run and not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            existing_tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            # Preserve notification dedupe keys for any event still replayable by a persisted sync cursor
            # (or within the 30-day activity-window fallback when no global 'github' cursor exists).
            cursor_rows = (
                conn.execute("SELECT source, cursor FROM cursors").fetchall()
                if existing_tables is None or "cursors" in existing_tables
                else []
            )
            activity_window_start = ref - timedelta(days=activity_period_days)
            oldest_cursor: datetime | None = None
            has_global_cursor = False
            stale_inflight_sources: list[str] = []
            inflight_expiry_epoch = int(ref.timestamp()) - (6 * 3600)
            for row in cursor_rows:
                source_name = str(row["source"] or "")
                if source_name == "github":
                    has_global_cursor = True
                if source_name.startswith("github:inflight:"):
                    parts = source_name.split(":")
                    if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) < inflight_expiry_epoch:
                        stale_inflight_sources.append(source_name)
                        continue
                raw_cursor = row["cursor"]
                if not isinstance(raw_cursor, str) or not raw_cursor.strip():
                    continue
                try:
                    parsed_cursor = _parse_utc(raw_cursor)
                except ValueError:
                    continue
                if source_name.startswith("github:retry:") and parsed_cursor < activity_window_start:
                    parsed_cursor = activity_window_start
                if oldest_cursor is None or parsed_cursor < oldest_cursor:
                    oldest_cursor = parsed_cursor
            if not dry_run and stale_inflight_sources:
                for stale_src in stale_inflight_sources:
                    conn.execute("DELETE FROM cursors WHERE source = ?", (stale_src,))
            effective_notif_cutoff = ref - timedelta(days=notification_retention_days)
            if oldest_cursor is not None and oldest_cursor < effective_notif_cutoff:
                effective_notif_cutoff = oldest_cursor
            notif_cutoff = effective_notif_cutoff.isoformat()
            weekly_digest_cutoff = min(
                effective_notif_cutoff,
                ref - timedelta(days=14),
            ).isoformat()

            # Preserve pr_merged events so persistent repo-contributor roles never lose merge evidence.
            deleted_contributions = (
                _batched_delete(
                    conn,
                    "contributions",
                    "created_at < ? AND event_type != 'pr_merged'",
                    (contrib_cutoff,),
                    existing_tables,
                )
                if prune_contributions
                else 0
            )
            # Only prune notifications_sent once a global 'github' cursor is established,
            # so widening first_sync_activity_window_hours on a cursorless volume cannot replay events.
            # Also preserve CodeRabbit reminder, pr_reviewed, and recent weekly_digest keys.
            deleted_notifications = (
                _batched_delete(
                    conn,
                    "notifications_sent",
                    "sent_at < ? AND event_type NOT IN ('coderabbit_reminder', 'pr_reviewed') "
                    "AND dedupe_key NOT LIKE 'coderabbit_reminder:%' "
                    "AND dedupe_key NOT LIKE 'pr_reviewed:%' "
                    "AND ((event_type != 'weekly_digest' AND dedupe_key NOT LIKE 'weekly_digest:%') "
                    "OR sent_at < ?)",
                    (notif_cutoff, weekly_digest_cutoff),
                    existing_tables,
                )
                if has_global_cursor
                else 0
            )
            deleted_expired_claims = _batched_delete(
                conn,
                "identity_links",
                "verified = 0 AND expires_at < ?",
                (claim_cutoff,),
                existing_tables,
            )

        return {
            "deleted_contributions": deleted_contributions,
            "deleted_notifications": deleted_notifications,
            "deleted_expired_claims": deleted_expired_claims,
        }

    @staticmethod
    def _close_inactivity_window(conn: sqlite3.Connection, user_id: str, now: str) -> None:
        """Save only elapsed leave relevant to a tracked assignment before replacing a window."""
        conn.execute(
            """
            INSERT OR IGNORE INTO inactivity_ooo_intervals
            SELECT discord_user_id, github_user, updated_at, MIN(unavailable_until, ?)
            FROM contributor_availability AS a
            WHERE discord_user_id = ? AND updated_at < MIN(unavailable_until, ?)
              AND EXISTS (
                  SELECT 1 FROM issue_inactivity_tracking AS t
                  WHERE t.github_user = a.github_user COLLATE NOCASE
                    AND t.status IN ('assigned', 'reminded')
                    AND COALESCE(t.reminder_sent_at, t.last_activity_at) < MIN(a.unavailable_until, ?)
              )
            """,
            (now, user_id, now, now),
        )

    def list_inactivity_ooo_windows(self) -> list[dict]:
        """Prune obsolete intervals and read both closed and latest windows in one snapshot."""
        with self._connect() as conn:
            conn.execute(
                """
                DELETE FROM inactivity_ooo_intervals
                WHERE NOT EXISTS (
                    SELECT 1 FROM issue_inactivity_tracking AS t
                    WHERE inactivity_ooo_intervals.github_user = t.github_user
                      AND t.status IN ('assigned', 'reminded')
                      AND COALESCE(t.reminder_sent_at, t.last_activity_at) < inactivity_ooo_intervals.ended_at
                )
                """
            )
            rows = conn.execute(
                """
                WITH windows AS (
                    SELECT discord_user_id, github_user, started_at, ended_at FROM inactivity_ooo_intervals
                    UNION ALL
                    SELECT discord_user_id, github_user, updated_at, unavailable_until FROM contributor_availability
                )
                SELECT w.github_user, w.started_at, w.ended_at FROM windows AS w
                JOIN identity_links AS i ON i.discord_user_id = w.discord_user_id
                    AND i.github_user = w.github_user COLLATE NOCASE AND i.verified = 1
                ORDER BY w.started_at
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def set_contributor_ooo(
        self,
        discord_user_id: str,
        github_user: str | None,
        unavailable_until: datetime,
        reason: str | None = None,
        *,
        preserve_inactivity: bool = False,
    ) -> dict:
        """Persist or update an out-of-office availability window for a contributor."""
        self.init_schema()
        until_str = _ensure_utc(unavailable_until).isoformat()
        now_str = datetime.now(timezone.utc).isoformat()
        clean_gh = github_user.strip() if isinstance(github_user, str) and github_user.strip() else None
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
        with self._connect() as conn:
            if preserve_inactivity:
                self._close_inactivity_window(conn, str(discord_user_id), now_str)
            conn.execute(
                """
                INSERT INTO contributor_availability
                    (discord_user_id, github_user, unavailable_until, reason, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(discord_user_id) DO UPDATE SET
                    github_user = excluded.github_user,
                    unavailable_until = excluded.unavailable_until,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (str(discord_user_id), clean_gh, until_str, clean_reason, now_str),
            )
        return {
            "discord_user_id": str(discord_user_id),
            "github_user": clean_gh,
            "unavailable_until": until_str,
            "reason": clean_reason,
            "updated_at": now_str,
        }

    def clear_contributor_ooo(self, discord_user_id: str, *, preserve_inactivity: bool = False) -> bool:
        """Remove a contributor's OOO record. Returns True if a row was deleted."""
        self.init_schema()
        with self._connect() as conn:
            if preserve_inactivity:
                self._close_inactivity_window(conn, str(discord_user_id), datetime.now(UTC).isoformat())
            cur = conn.execute(
                "DELETE FROM contributor_availability WHERE discord_user_id = ?",
                (str(discord_user_id),),
            )
            return cur.rowcount > 0

    def get_contributor_ooo(
        self, discord_user_id: str, *, now: datetime | None = None
    ) -> dict | None:
        """Return active OOO record for a Discord user, or None if available/expired."""
        self.init_schema()
        ref = _ensure_utc(now or datetime.now(timezone.utc)).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT discord_user_id, github_user, unavailable_until, reason, updated_at
                FROM contributor_availability
                WHERE discord_user_id = ? AND unavailable_until > ?
                """,
                (str(discord_user_id), ref),
            ).fetchone()
            return dict(row) if row else None

    def list_active_ooo_contributors(self, *, now: datetime | None = None) -> list[dict]:
        """List all contributors whose OOO window has not expired yet."""
        self.init_schema()
        ref = _ensure_utc(now or datetime.now(timezone.utc)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT discord_user_id, github_user, unavailable_until, reason, updated_at
                FROM contributor_availability
                WHERE unavailable_until > ?
                ORDER BY unavailable_until ASC, discord_user_id ASC
                """,
                (ref,),
            ).fetchall()
            return [dict(r) for r in rows]

def _contribution_event_already_stored(
    conn: sqlite3.Connection, event: ContributionEvent, created_at: str
) -> bool:
    """Whether this event repeats one already stored, ignoring mutable payload edits.

    - Single-occurrence item events (``pr_opened``, ``pr_merged``, ``issue_opened``)
      are keyed by ``(event_type, repo, item_number)``.
    - Repeatable lifecycle events whose payloads carry mutable fields (``title``,
      ``state``, ``labels``, ``assignees``) are keyed by
      ``(event_type, repo, github_user, created_at, item_number)`` so distinct
      re-closes, re-opens, or multi-assignee events are kept while re-reads after
      edits are skipped.
    - Reviews (``pr_reviewed``) are keyed by ``(event_type, repo, review_id, state)``.
    - All other event types fall through to the payload-based ``dedupe_key``.

    Tradeoff: this keeps the first stored payload for an event and drops later edits.
    """
    event_type = event.event_type
    if event_type in {"pr_opened", "pr_merged"}:
        pr_number = event.payload.get("pr_number")
        if pr_number is None:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM contributions
            WHERE event_type = ? AND repo = ?
              AND json_extract(payload_json, '$.pr_number') = ?
            LIMIT 1
            """,
            (event_type, event.repo, pr_number),
        ).fetchone()
        return row is not None

    if event_type == "issue_opened":
        issue_number = event.payload.get("issue_number")
        if issue_number is None:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM contributions
            WHERE event_type = ? AND repo = ?
              AND json_extract(payload_json, '$.issue_number') = ?
            LIMIT 1
            """,
            (event_type, event.repo, issue_number),
        ).fetchone()
        return row is not None

    if event_type in {"issue_closed", "issue_assigned", "issue_unassigned", "issue_reopened"}:
        issue_number = event.payload.get("issue_number")
        if issue_number is None:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM contributions
            WHERE event_type = ? AND repo = ? AND github_user = ? AND created_at = ?
              AND json_extract(payload_json, '$.issue_number') = ?
            LIMIT 1
            """,
            (event_type, event.repo, event.github_user, created_at, issue_number),
        ).fetchone()
        return row is not None

    if event_type in {"pr_closed", "pr_reopened"}:
        pr_number = event.payload.get("pr_number")
        if pr_number is None:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM contributions
            WHERE event_type = ? AND repo = ? AND github_user = ? AND created_at = ?
              AND json_extract(payload_json, '$.pr_number') = ?
            LIMIT 1
            """,
            (event_type, event.repo, event.github_user, created_at, pr_number),
        ).fetchone()
        return row is not None

    if event_type == "pr_reviewed":
        review_id = event.payload.get("review_id")
        if review_id is None:
            return False
        row = conn.execute(
            """
            SELECT 1 FROM contributions
            WHERE event_type = ? AND repo = ?
              AND json_extract(payload_json, '$.review_id') = ?
              AND json_extract(payload_json, '$.state') = ?
            LIMIT 1
            """,
            (event_type, event.repo, review_id, event.payload.get("state")),
        ).fetchone()
        return row is not None

    return False


def _dedupe_contributions(conn: sqlite3.Connection) -> None:
    """Key contributions by identity, drop repeated rows, and enforce uniqueness.

    Keeps the oldest row per identity. Rows written without a key (older code during a
    rollout) are keyed on the next ``init_schema``; NULL keys never violate the index.
    Runs inside ``init_schema``'s open write transaction, so bot and scheduler cannot
    migrate concurrently.
    """
    try:
        conn.execute("ALTER TABLE contributions ADD COLUMN dedupe_key TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise
    pending = conn.execute(
        """
        SELECT id, github_user, event_type, repo, created_at, payload_json
        FROM contributions
        WHERE dedupe_key IS NULL
        ORDER BY id
        """
    ).fetchall()
    if pending:
        seen = {
            row[0]
            for row in conn.execute(
                "SELECT dedupe_key FROM contributions WHERE dedupe_key IS NOT NULL"
            )
        }
        keyed: list[tuple[str, int]] = []
        repeated: list[tuple[int]] = []
        for row in pending:
            key = _contribution_dedupe_key(
                row["github_user"],
                row["event_type"],
                row["repo"],
                row["created_at"],
                row["payload_json"],
            )
            if key in seen:
                repeated.append((row["id"],))
            else:
                seen.add(key)
                keyed.append((key, row["id"]))
        conn.executemany("DELETE FROM contributions WHERE id = ?", repeated)
        conn.executemany("UPDATE contributions SET dedupe_key = ? WHERE id = ?", keyed)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_contributions_dedupe_key "
        "ON contributions (dedupe_key)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contributions_event_repo "
        "ON contributions (event_type, repo)"
    )


_PR_TIMELINE_COLUMNS = (
    "last_head_sha TEXT",
    "head_checked_at TEXT",
    "render_hash TEXT",
    "needs_refresh INTEGER NOT NULL DEFAULT 0",
    "refresh_failures INTEGER NOT NULL DEFAULT 0",
)


def _add_pr_timeline_columns(conn: sqlite3.Connection) -> None:
    for column in _PR_TIMELINE_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE pr_channel_announcements ADD COLUMN {column}")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pr_channel_announcements_refresh "
        "ON pr_channel_announcements (needs_refresh)"
    )


def _contribution_dedupe_key(
    github_user: str, event_type: str, repo: str, created_at: str, payload_json: str
) -> str:
    """Identity of a stored contribution: the same columns the DISTINCT reads compare."""
    raw = "\x1f".join((github_user, event_type, repo, created_at, payload_json))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ensure_utc(value: datetime) -> datetime:
    """Normalize timestamps to UTC with tzinfo for safe SQLite ordering."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _normalize_announcement_created_at(value: datetime | str | None) -> str | None:
    """Serialize a GitHub creation timestamp for channel-announcement rows."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value).isoformat()
    text = str(value).strip()
    if not text:
        return None
    try:
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        return _ensure_utc(datetime.fromisoformat(normalized)).isoformat()
    except ValueError:
        return text


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
