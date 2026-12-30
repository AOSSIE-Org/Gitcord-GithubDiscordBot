"""Tests for inactive issue check-in, reminder, and escalation lifecycle."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, create_autospec

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import IdentityMapping, NotificationConfig
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.engine.audit_export import filter_audit_events, format_audit_csv
from ghdcbot.engine.inactivity import (
    _audit_logged,
    _lifecycle_lock,
    build_checkin_message,
    build_unassign_comment,
    build_unassign_dm_message,
    has_contributor_activity,
    run_issue_inactivity_lifecycle,
)


class MockStorage:
    """Mock storage for inactivity tests."""

    def __init__(self) -> None:
        self.verified_mappings: list[IdentityMapping] = []
        self.notifications_sent: set[str] = set()
        self.audit_events: list[dict] = []
        self.tracking: dict[tuple[str, int, str], dict] = {}

    def list_verified_identity_mappings(self) -> list[IdentityMapping]:
        return self.verified_mappings

    def was_notification_sent(self, dedupe_key: str) -> bool:
        return dedupe_key in self.notifications_sent

    def mark_notification_sent(
        self,
        dedupe_key: str,
        event: object,
        discord_user_id: str,
        channel_id: str | None,
        github_user: str,
    ) -> None:
        self.notifications_sent.add(dedupe_key)

    def append_audit_event(self, event: dict) -> None:
        self.audit_events.append(event)

    def track_issue_assignment(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        assigned_at: datetime,
        last_activity_at: datetime | None = None,
        assignment_event_id: str | None = None,
    ) -> None:
        key = (repo, issue_number, github_user)
        existing = self.tracking.get(key)
        if existing and existing.get("status") in {"unassigned", "resolved"}:
            self.reset_issue_inactivity_tracking(
                repo=repo,
                issue_number=issue_number,
                github_user=github_user,
                assigned_at=assigned_at,
                last_activity_at=last_activity_at,
                assignment_event_id=assignment_event_id,
            )
            return

        if key not in self.tracking:
            self.tracking[key] = {
                "repo": repo,
                "issue_number": issue_number,
                "github_user": github_user,
                "assigned_at": assigned_at.isoformat(),
                "last_activity_at": (last_activity_at or assigned_at).isoformat(),
                "status": "assigned",
                "reminder_sent_at": None,
                "escalated_at": None,
                "assignment_event_id": assignment_event_id,
            }

    def reset_issue_inactivity_tracking(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        assigned_at: datetime,
        last_activity_at: datetime | None = None,
        assignment_event_id: str | None = None,
        expected_assigned_at: str | None = None,
    ) -> bool:
        key = (repo, issue_number, github_user)
        if expected_assigned_at is not None and (
            key not in self.tracking or self.tracking[key]["assigned_at"] != expected_assigned_at
        ):
            return False
        self.tracking[key] = {
            "repo": repo,
            "issue_number": issue_number,
            "github_user": github_user,
            "assigned_at": assigned_at.isoformat(),
            "last_activity_at": (last_activity_at or assigned_at).isoformat(),
            "status": "assigned",
            "reminder_sent_at": None,
            "escalated_at": None,
            "assignment_event_id": assignment_event_id,
        }
        return True

    def update_issue_inactivity_activity(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        activity_at: datetime,
    ) -> None:
        key = (repo, issue_number, github_user)
        if key in self.tracking:
            self.tracking[key]["last_activity_at"] = activity_at.isoformat()
            self.tracking[key]["status"] = "assigned"
            self.tracking[key]["reminder_sent_at"] = None

    def record_issue_inactivity_reminder(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        reminder_sent_at: datetime,
    ) -> None:
        key = (repo, issue_number, github_user)
        if key in self.tracking:
            self.tracking[key]["reminder_sent_at"] = reminder_sent_at.isoformat()
            self.tracking[key]["status"] = "reminded"

    def record_issue_inactivity_escalation(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
        escalated_at: datetime,
        status: str = "unassigned",
    ) -> None:
        key = (repo, issue_number, github_user)
        if key in self.tracking:
            self.tracking[key]["escalated_at"] = escalated_at.isoformat()
            self.tracking[key]["status"] = status

    def get_issue_inactivity_record(
        self,
        repo: str,
        issue_number: int,
        github_user: str,
    ) -> dict | None:
        return self.tracking.get((repo, issue_number, github_user))

    def list_active_issue_inactivity_trackers(
        self,
        repo: str | None = None,
    ) -> list[dict]:
        results = [
            rec for rec in self.tracking.values()
            if rec.get("status") in {"assigned", "reminded"}
        ]
        if repo:
            results = [rec for rec in results if rec.get("repo") == repo]
        return results

    def close_issue_inactivity_tracking(
        self,
        repo: str,
        issue_number: int,
        github_user: str | None = None,
        status: str = "resolved",
    ) -> None:
        for (r, num, user), rec in self.tracking.items():
            if r == repo and num == issue_number and (github_user is None or user == github_user):
                rec["status"] = status


class TestInactivityConfigValidation:
    """Test configuration validation for inactivity settings."""

    def test_default_config(self) -> None:
        cfg = NotificationConfig()
        assert cfg.issue_inactivity_reminders is False
        assert cfg.issue_inactivity_days == 7
        assert cfg.issue_inactivity_escalate_days == 7
        assert cfg.issue_inactivity_auto_unassign is False
        assert cfg.issue_inactivity_comment_on_unassign is False

    def test_custom_valid_config(self) -> None:
        cfg = NotificationConfig(
            issue_inactivity_reminders=True,
            issue_inactivity_days=5,
            issue_inactivity_escalate_days=10,
            issue_inactivity_auto_unassign=True,
        )
        assert cfg.issue_inactivity_reminders is True
        assert cfg.issue_inactivity_days == 5
        assert cfg.issue_inactivity_escalate_days == 10
        assert cfg.issue_inactivity_auto_unassign is True

    def test_invalid_days_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="inactivity"):
            NotificationConfig(issue_inactivity_days=0)

        with pytest.raises(ValueError, match="inactivity"):
            NotificationConfig(issue_inactivity_escalate_days=-1)


class TestMessageFormatting:
    """Test generation of user-facing messages and comments."""

    def test_build_checkin_message(self) -> None:
        msg = build_checkin_message(
            github_org="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            issue_title="Refactor REST adapter error handling",
            github_user="alex",
            discord_user_id="987654321",
            days=7,
        )
        assert "**Gitcord Check-in: Issue #42**" in msg
        assert "**Repository:** AOSSIE-Org/Gitcord" in msg
        assert "**Issue:** Refactor REST adapter error handling" in msg
        assert "> Hey <@987654321>, you were assigned to this issue 7 days ago" in msg
        assert "**What counts as activity:**" in msg
        assert "• Commenting on the issue with a progress update" in msg
        assert "• Opening or linking a pull request referencing this issue" in msg

    def test_build_unassign_comment(self) -> None:
        comment = build_unassign_comment("alex", 14)
        assert "@alex has been unassigned from this issue due to 14 days of inactivity" in comment
        assert "This issue is now open for other contributors to claim." in comment

    def test_build_unassign_dm_message(self) -> None:
        dm = build_unassign_dm_message(
            github_org="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            issue_title="Refactor REST adapter error handling",
            github_user="alex",
            discord_user_id="987654321",
            total_days=14,
        )
        assert "**Gitcord Update: Issue #42**" in dm
        assert "> Hey <@987654321>, you were unassigned from this issue due to 14 days of inactivity" in dm


class TestActivityDetection:
    """Test detection of contributor activity on GitHub."""

    @pytest.fixture
    def reader(self) -> MagicMock:
        r = MagicMock()
        r.get_issue_comments.return_value = []
        r.list_pull_requests_for_author.return_value = []
        r.get_author_prs_for_inactivity = r.list_pull_requests_for_author
        return r

    def test_no_activity_returns_false(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is False
        assert act_time is None

    def test_recent_comment_by_assignee_counts_as_activity(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)
        comment_time = now - timedelta(days=2)
        reader.get_issue_comments.return_value = [
            {
                "user": {"login": "alex"},
                "created_at": comment_time.isoformat(),
                "body": "Working on a fix for this!",
            }
        ]

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is True
        assert act_time == comment_time

    def test_other_user_comment_does_not_count(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)
        reader.get_issue_comments.return_value = [
            {
                "user": {"login": "mentor_bob"},
                "created_at": (now - timedelta(days=2)).isoformat(),
                "body": "Any updates?",
            }
        ]

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is False
        assert act_time is None

    def test_recent_pr_referencing_issue_counts_as_activity(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)
        pr_time = now - timedelta(days=1)
        reader.list_pull_requests_for_author.return_value = [
            {
                "number": 105,
                "title": "Fix bug (#42)",
                "body": "Closes #42",
                "created_at": pr_time.isoformat(),
                "updated_at": pr_time.isoformat(),
            }
        ]

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is True
        assert act_time == pr_time

    def test_recent_pr_updated_more_recently_uses_updated_at(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)
        created_time = now - timedelta(days=3)
        updated_time = now - timedelta(days=1)
        reader.list_pull_requests_for_author.return_value = [
            {
                "number": 105,
                "title": "Fix bug (#42)",
                "body": "Closes #42",
                "created_at": created_time.isoformat(),
                "updated_at": updated_time.isoformat(),
            }
        ]

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is True
        assert act_time == updated_time

    def test_pr_created_before_since_but_updated_after_counts_as_activity(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)
        created_time = now - timedelta(days=10)
        updated_time = now - timedelta(days=1)
        reader.list_pull_requests_for_author.return_value = [
            {
                "number": 105,
                "title": "Fix bug (#42)",
                "body": "Closes #42",
                "created_at": created_time.isoformat(),
                "updated_at": updated_time.isoformat(),
            }
        ]

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is True
        assert act_time == updated_time

    def test_recent_pr_not_mentioning_issue_does_not_count_as_activity(self, reader: MagicMock) -> None:
        now = datetime.now(UTC)
        since = now - timedelta(days=5)
        pr_time = now - timedelta(days=2)
        reader.list_pull_requests_for_author.return_value = [
            {
                "number": 106,
                "title": "Some unrelated work",
                "body": "WIP on different thing",
                "created_at": pr_time.isoformat(),
                "updated_at": pr_time.isoformat(),
            }
        ]

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is False
        assert act_time is None

    def test_comment_fetch_failure_returns_none(self, reader: MagicMock) -> None:
        reader.get_issue_comments.return_value = None
        now = datetime.now(UTC)
        since = now - timedelta(days=5)

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is None
        assert act_time is None

    def test_comment_exception_returns_none(self, reader: MagicMock) -> None:
        reader.get_issue_comments.side_effect = RuntimeError("rate limit exceeded")
        now = datetime.now(UTC)
        since = now - timedelta(days=5)

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is None
        assert act_time is None

    def test_pr_exception_returns_none(self, reader: MagicMock) -> None:
        reader.list_pull_requests_for_author.side_effect = RuntimeError("network error")
        now = datetime.now(UTC)
        since = now - timedelta(days=5)

        has_act, act_time = has_contributor_activity(
            github_reader=reader,
            owner="AOSSIE-Org",
            repo="Gitcord",
            issue_number=42,
            github_user="alex",
            since=since,
        )
        assert has_act is None
        assert act_time is None


class TestInactivityLifecycleExecution:
    """Test full 2-stage lifecycle execution."""

    @pytest.fixture
    def setup_env(self) -> tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]:
        github_reader = MagicMock()
        github_reader.get_issue_assignment_events.return_value = []
        github_reader.has_write_access.return_value = False
        github_reader.check_user_permission.return_value = "none"
        github_reader.get_author_prs_for_inactivity = github_reader.list_pull_requests_for_author
        github_writer = MagicMock()
        discord_writer = MagicMock()
        storage = MockStorage()
        storage.verified_mappings = [
            IdentityMapping(discord_user_id="11223344", github_user="alex"),
        ]
        policy = MutationPolicy(
            mode=RunMode.ACTIVE,
            github_write_allowed=True,
            discord_write_allowed=True,
        )
        config = NotificationConfig(
            issue_inactivity_reminders=True,
            issue_inactivity_days=7,
            issue_inactivity_escalate_days=7,
            issue_inactivity_auto_unassign=True,
        )
        return github_reader, github_writer, discord_writer, storage, policy, config

    def test_no_reminder_when_inactivity_under_7_days(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=3)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "assigned"
        assert rec["reminder_sent_at"] is None

    def test_stage_1_sends_checkin_dm_at_7_days(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=7, hours=1)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_called_once()
        args = discord_writer.send_dm.call_args[0]
        assert args[0] == "11223344"
        assert "Gitcord Check-in: Issue #42" in args[1]
        assert "What counts as activity:" in args[1]

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

    def test_activity_resets_reminder_and_delays_stage_1(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=10)
        recent_comment_time = now - timedelta(days=2)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = [
            {
                "user": {"login": "alex"},
                "created_at": recent_comment_time.isoformat(),
                "body": "I am working on this!",
            }
        ]
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["last_activity_at"] == recent_comment_time.isoformat()
        assert rec["status"] == "assigned"

    def test_stage_2_escalates_and_unassigns_after_14_days(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        config.issue_inactivity_comment_on_unassign = True
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=7, hours=2)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        github_writer.unassign_issue.return_value = True
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Unassigned on GitHub
        github_writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "alex")

        # Comment on issue
        github_writer.create_issue_comment.assert_called_once()
        comment_body = github_writer.create_issue_comment.call_args[0][3]
        assert "@alex has been unassigned from this issue due to 14 days of inactivity" in comment_body

        # DM to contributor
        discord_writer.send_dm.assert_called_once()
        dm_args = discord_writer.send_dm.call_args[0]
        assert dm_args[0] == "11223344"
        assert "Gitcord Update: Issue #42" in dm_args[1]

        # Storage updated
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "unassigned"
        assert rec["escalated_at"] is not None

    def test_unassign_audit_event_is_found_by_export_audit(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """The unassignment is recorded in the standard audit envelope that export-audit reads."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "unverified_bob", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "unverified_bob", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "unverified_bob"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        github_writer.unassign_issue.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        assert len(storage.audit_events) == 1
        event = storage.audit_events[0]
        assert event["event_type"] == "issue_inactivity_unassigned"
        assert event["actor_type"] == "system"
        assert event["context"]["repo"] == "Gitcord"
        assert event["context"]["issue_number"] == 42
        assert event["context"]["github_user"] == "unverified_bob"

        events = storage.audit_events
        assert filter_audit_events(events, event_type="issue_inactivity_unassigned") == [event]
        assert filter_audit_events(events, user="unverified_bob") == [event]
        row = format_audit_csv(events).splitlines()[1]
        assert ",issue_inactivity_unassigned,unverified_bob,,Gitcord," in row

    def test_stage_2_unassigns_without_comment_when_comment_on_unassign_disabled(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When issue_inactivity_comment_on_unassign is False (default), no GitHub comment is posted."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        assert config.issue_inactivity_comment_on_unassign is False
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=7, hours=2)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        github_writer.unassign_issue.return_value = True
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        github_writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "alex")
        github_writer.create_issue_comment.assert_not_called()
        discord_writer.send_dm.assert_called_once()

    def test_stage_2_does_nothing_when_auto_unassign_disabled(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When auto_unassign is False, no escalation message or unassignment is performed; just the 7d DM."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        config.issue_inactivity_auto_unassign = False
        config.channel_id = "channel-mentors"
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=7, hours=2)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Must NOT unassign on GitHub or comment on GitHub issue
        github_writer.unassign_issue.assert_not_called()
        github_writer.create_issue_comment.assert_not_called()

        # No escalation message to channel or DM
        discord_writer.send_message.assert_not_called()
        discord_writer.send_dm.assert_not_called()

        # Storage status remains reminded (no escalation record)
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["escalated_at"] is None

    def test_unverified_contributor_stage_1_posts_comment_and_records_reminder(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Unverified contributor receives a Stage 1 check-in warning comment on GitHub and records reminder."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "unverified_bob", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "unverified_bob"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        github_writer.create_issue_comment.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.create_issue_comment.assert_called_once()
        call_args = github_writer.create_issue_comment.call_args[0]
        assert call_args[0] == "AOSSIE-Org"
        assert call_args[1] == "Gitcord"
        assert call_args[2] == 42
        assert "@unverified_bob you were assigned to this issue 7 days ago" in call_args[3]

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "unverified_bob")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

    def test_verified_contributor_dm_failure_falls_back_to_github_comment(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When Discord DM delivery fails for a verified contributor, fall back to GitHub comment and record reminder."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "verified_alice", assigned_at)
        storage.verified_mappings.append(IdentityMapping(discord_user_id="discord_123", github_user="verified_alice"))

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Fix memory leak",
                "assignees": [{"login": "verified_alice"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = False
        github_writer.create_issue_comment.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_called_once()
        github_writer.create_issue_comment.assert_called_once()
        call_args = github_writer.create_issue_comment.call_args[0]
        assert call_args[0] == "AOSSIE-Org"
        assert call_args[1] == "Gitcord"
        assert call_args[2] == 42
        assert "@verified_alice you were assigned to this issue 7 days ago" in call_args[3]

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "verified_alice")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

        expected_dedupe_key = (
            f"issue_inactivity_checkin:Gitcord:42:verified_alice:{assigned_at.isoformat()}"
        )
        assert expected_dedupe_key in storage.notifications_sent

        # Verify deduplication key prevents re-attempting DM or comment on next cycle even if reminder_sent_at was cleared
        discord_writer.send_dm.reset_mock()
        github_writer.create_issue_comment.reset_mock()
        rec["reminder_sent_at"] = None
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )
        discord_writer.send_dm.assert_not_called()
        github_writer.create_issue_comment.assert_not_called()

    def test_verified_contributor_fallback_comment_connect_timeout_does_not_record_reminder(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When fallback comment fails (e.g. ConnectTimeout), no reminder or dedupe key is recorded."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "verified_alice", assigned_at)
        storage.verified_mappings.append(IdentityMapping(discord_user_id="discord_123", github_user="verified_alice"))

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Fix memory leak",
                "assignees": [{"login": "verified_alice"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = False
        github_writer.create_issue_comment.return_value = False

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_called_once()
        github_writer.create_issue_comment.assert_called_once()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "verified_alice")
        assert rec is None or rec.get("reminder_sent_at") is None
        expected_dedupe_key = (
            f"issue_inactivity_checkin:Gitcord:42:verified_alice:{assigned_at.isoformat()}"
        )
        assert expected_dedupe_key not in storage.notifications_sent

    def test_verified_contributor_dm_failure_escalates_to_unassign(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Verified contributor whose check-in fell back to comment is unassigned in Stage 2 after escalate_delta."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        base_time = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        assigned_at = base_time

        storage.track_issue_assignment("Gitcord", 42, "verified_alice", assigned_at)
        storage.verified_mappings.append(IdentityMapping(discord_user_id="discord_123", github_user="verified_alice"))

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Fix memory leak",
                "assignees": [{"login": "verified_alice"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = False
        github_writer.create_issue_comment.return_value = True
        github_writer.unassign_issue.return_value = True

        # 1. First run at Stage 1 check-in boundary (7 days after assignment): DM fails and comment fallback occurs
        t_stage1 = assigned_at + timedelta(days=7)
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=t_stage1,
        )

        discord_writer.send_dm.assert_called_once()
        github_writer.create_issue_comment.assert_called_once()
        github_writer.unassign_issue.assert_not_called()

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "verified_alice")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] == t_stage1.isoformat()

        # 2. Advance clock to just before escalation boundary (6 days 23 hours after reminder): not unassigned yet
        discord_writer.send_dm.reset_mock()
        github_writer.create_issue_comment.reset_mock()
        t_before_escalate = t_stage1 + timedelta(days=6, hours=23)
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=t_before_escalate,
        )
        github_writer.unassign_issue.assert_not_called()

        # 3. Advance clock to at escalation boundary (7 days after reminder): auto-unassigned
        t_escalate = t_stage1 + timedelta(days=7)
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=t_escalate,
        )
        github_writer.unassign_issue.assert_called_once()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "verified_alice")
        assert rec is not None
        assert rec["status"] == "unassigned"

    def test_verified_contributor_dm_failure_dry_run_github_mutations_disabled(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When DM fails and GitHub mutations are disabled, audit event is recorded for fallback comment."""
        github_reader, github_writer, discord_writer, storage, _, config = setup_env
        policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "verified_alice", assigned_at)
        storage.verified_mappings.append(IdentityMapping(discord_user_id="discord_123", github_user="verified_alice"))

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Fix memory leak",
                "assignees": [{"login": "verified_alice"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = False

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_called_once()
        github_writer.create_issue_comment.assert_not_called()
        assert len(storage.audit_events) == 1
        assert storage.audit_events[0]["event_type"] == "issue_inactivity_checkin_dry_run"
        assert storage.audit_events[0]["context"]["github_user"] == "verified_alice"
        assert storage.audit_events[0]["context"]["discord_user_id"] == "discord_123"

    def test_unverified_contributor_stage_1_dry_run_records_audit_event_without_comment(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """In dry-run mode, Stage 1 records check-in audit event for unverified contributor without posting comment."""
        github_reader, github_writer, discord_writer, storage, _, config = setup_env
        dry_run_policy = MutationPolicy(mode=RunMode.DRY_RUN, github_write_allowed=False, discord_write_allowed=False)
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "unverified_bob", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "unverified_bob"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=dry_run_policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        github_writer.create_issue_comment.assert_not_called()
        discord_writer.send_dm.assert_not_called()
        assert len(storage.audit_events) == 1
        assert storage.audit_events[0]["event_type"] == "issue_inactivity_checkin_dry_run"
        assert storage.audit_events[0]["context"]["github_user"] == "unverified_bob"
        assert storage.audit_events[0]["context"]["discord_user_id"] is None

    def test_unverified_contributor_stage_2_escalates_and_unassigns(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Unverified contributor with recorded reminder is unassigned after escalate_delta without DM."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "unverified_bob", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "unverified_bob", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "unverified_bob"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        github_writer.unassign_issue.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        github_writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "unverified_bob")
        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "unverified_bob")
        assert rec is not None
        assert rec["status"] == "unassigned"
        assert rec["escalated_at"] is not None

    def test_unverified_contributor_receives_stage_1_comment_even_if_first_seen_past_14_days(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Unverified contributor inactive for 14+ days receives Stage 1 warning comment before Stage 2 unassign."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)

        storage.track_issue_assignment("Gitcord", 42, "unverified_bob", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "unverified_bob"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        github_writer.create_issue_comment.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Must NOT unassign without prior warning comment
        github_writer.unassign_issue.assert_not_called()
        github_writer.create_issue_comment.assert_called_once()
        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "unverified_bob")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

    def test_activity_after_reminder_resets_clock_when_auto_unassign_disabled(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        config.issue_inactivity_auto_unassign = False
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=7, hours=2)
        reply_at = now - timedelta(days=6)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = [
            {"user": {"login": "alex"}, "created_at": reply_at.isoformat(), "body": "Still on it"}
        ]
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        github_writer.unassign_issue.assert_not_called()
        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "assigned"
        assert rec["reminder_sent_at"] is None
        assert rec["last_activity_at"] == reply_at.isoformat()

    def test_verified_contributor_receives_stage_1_dm_even_if_first_seen_past_14_days(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Verified contributor must always receive Stage 1 reminder DM before Stage 2 unassignment."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Must NOT unassign without prior reminder DM
        github_writer.unassign_issue.assert_not_called()
        discord_writer.send_dm.assert_called_once()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

    def test_no_activity_after_reminder_rechecked_once_per_window_when_auto_unassign_disabled(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        config.issue_inactivity_auto_unassign = False
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=7, hours=2)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        def run(at: datetime) -> None:
            run_issue_inactivity_lifecycle(
                github_reader=github_reader,
                github_writer=github_writer,
                discord_writer=discord_writer,
                storage=storage,
                policy=policy,
                config=config,
                github_org="AOSSIE-Org",
                now=at,
            )

        run(now)
        run(now + timedelta(hours=1))  # same window: no new GitHub fetch
        assert github_reader.get_issue_comments.call_count == 1

        run(now + timedelta(days=7))  # next window: checked again
        assert github_reader.get_issue_comments.call_count == 2

        github_writer.unassign_issue.assert_not_called()
        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] == reminded_at.isoformat()

    def test_dry_run_mode_does_not_mutate(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, _, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=15)
        reminded_at = now - timedelta(days=8)

        dry_run_policy = MutationPolicy(
            mode=RunMode.DRY_RUN,
            github_write_allowed=False,
            discord_write_allowed=False,
        )

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=dry_run_policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        github_writer.unassign_issue.assert_not_called()
        github_writer.create_issue_comment.assert_not_called()
        discord_writer.send_dm.assert_not_called()

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["escalated_at"] is None
        assert len(storage.audit_events) == 1
        assert storage.audit_events[0]["event_type"] == "issue_inactivity_escalated_dry_run"

        # Repeated execution must not append duplicate audit events
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=dry_run_policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )
        assert len(storage.audit_events) == 1

    def test_stage_1_dry_run_does_not_mark_sent_or_update_state(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, _, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        dry_run_policy = MutationPolicy(
            mode=RunMode.DRY_RUN,
            github_write_allowed=False,
            discord_write_allowed=False,
        )

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=dry_run_policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "assigned"
        assert rec["reminder_sent_at"] is None
        checkin_key = f"issue_inactivity_checkin:Gitcord:42:alex:{assigned_at.isoformat()}"
        assert not storage.was_notification_sent(checkin_key)
        assert len(storage.audit_events) == 1
        assert storage.audit_events[0]["event_type"] == "issue_inactivity_checkin_dry_run"
        assert storage.audit_events[0]["context"]["repo"] == "Gitcord"
        assert storage.audit_events[0]["context"]["issue_number"] == 42
        assert storage.audit_events[0]["context"]["github_user"] == "alex"
        assert storage.audit_events[0]["context"]["discord_user_id"] == "11223344"
        assert storage.audit_events[0]["context"]["days"] == 7

        # Repeated execution must not append duplicate audit events
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=dry_run_policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )
        assert len(storage.audit_events) == 1

    @pytest.mark.parametrize(
        ("assignee", "assigned_days_ago", "reminded", "event_type"),
        [
            ("alex", 15, True, "issue_inactivity_escalated_dry_run"),
            ("alex", 8, False, "issue_inactivity_checkin_dry_run"),
            ("unverified_bob", 8, False, "issue_inactivity_checkin_dry_run"),
        ],
        ids=["escalation", "verified-checkin", "unverified-checkin"],
    )
    def test_dry_run_dedupes_from_audit_events_without_notification_store(
        self,
        setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig],
        assignee: str,
        assigned_days_ago: int,
        reminded: bool,
        event_type: str,
    ) -> None:
        """A storage without was_notification_sent dedupes dry runs from its audit events."""
        github_reader, github_writer, discord_writer, storage, _, config = setup_env
        # Hide the notification store so the lifecycle falls back to the audit events.
        storage.was_notification_sent = None
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=assigned_days_ago)

        dry_run_policy = MutationPolicy(
            mode=RunMode.DRY_RUN,
            github_write_allowed=False,
            discord_write_allowed=False,
        )

        storage.track_issue_assignment("Gitcord", 42, assignee, assigned_at)
        if reminded:
            reminded_at = now - timedelta(days=8)
            storage.record_issue_inactivity_reminder("Gitcord", 42, assignee, reminded_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": assignee}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        for _ in range(2):
            run_issue_inactivity_lifecycle(
                github_reader=github_reader,
                github_writer=github_writer,
                discord_writer=discord_writer,
                storage=storage,
                policy=dry_run_policy,
                config=config,
                github_org="AOSSIE-Org",
                now=now,
            )

        assert [e["event_type"] for e in storage.audit_events] == [event_type]
        assert storage.audit_events[0]["context"]["github_user"] == assignee

    def test_newly_discovered_issue_starts_tracking_without_dm(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=10)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["status"] == "assigned"
        assert rec["assigned_at"] == now.isoformat()

    def test_lifecycle_skips_when_lock_already_held(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        assert not _lifecycle_lock.locked()

        acquired = _lifecycle_lock.acquire(blocking=False)
        assert acquired is True
        try:
            run_issue_inactivity_lifecycle(
                github_reader=github_reader,
                github_writer=github_writer,
                discord_writer=discord_writer,
                storage=storage,
                policy=policy,
                config=config,
                github_org="AOSSIE-Org",
            )
            github_reader.list_open_issues.assert_not_called()
        finally:
            _lifecycle_lock.release()

        assert not _lifecycle_lock.locked()

    def test_lifecycle_releases_lock_on_exception(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        github_reader.list_open_issues.side_effect = RuntimeError("network failure")

        assert not _lifecycle_lock.locked()
        with pytest.raises(RuntimeError, match="network failure"):
            run_issue_inactivity_lifecycle(
                github_reader=github_reader,
                github_writer=github_writer,
                discord_writer=discord_writer,
                storage=storage,
                policy=policy,
                config=config,
                github_org="AOSSIE-Org",
            )
        assert not _lifecycle_lock.locked()

    def test_close_tracker_when_contributor_is_unassigned(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When contributor is no longer assigned on GitHub, active tracker is closed with 'unassigned'."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)

        # Pre-seed active tracking for alex on issue 42
        storage.track_issue_assignment("Gitcord", 42, "alex", now - timedelta(days=3))
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "assigned"

        # GitHub returns issue 42, but assignee is now bob (alex was unassigned)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "bob"}],
                "created_at": (now - timedelta(days=3)).isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Alex's tracker should be closed
        alex_rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert alex_rec["status"] == "unassigned"

        # Bob's tracker should be initialized
        bob_rec = storage.get_issue_inactivity_record("Gitcord", 42, "bob")
        assert bob_rec is not None
        assert bob_rec["status"] == "assigned"

    def test_close_tracker_when_issue_closes(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When issue closes on GitHub, active tracker is closed with 'resolved'."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)

        # Pre-seed active tracking for alex on issue 42
        storage.track_issue_assignment("Gitcord", 42, "alex", now - timedelta(days=3))
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "assigned"

        # GitHub returns no open issues for Gitcord (issue 42 was closed)
        github_reader.list_open_issues.return_value = []
        github_reader.list_org_repo_names.return_value = ["Gitcord"]
        github_reader.get_successful_issue_listing_repos.return_value = {"Gitcord"}
        github_reader.get_failed_issue_listing_repos.return_value = set()

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Tracker should be marked resolved
        rec_after = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_after["status"] == "resolved"

    def test_repo_issue_listing_failure_does_not_close_tracker_as_resolved(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """If listing open issues for a repo fails, active trackers for that repo must NOT be closed as resolved."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)

        storage.track_issue_assignment("Gitcord", 42, "alex", now - timedelta(days=3))
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "assigned"

        # Repo issue listing failed (empty active_issues, Gitcord reported in failed_repos)
        github_reader.list_open_issues.return_value = []
        github_reader.list_org_repo_names.return_value = ["Gitcord"]
        github_reader.get_successful_issue_listing_repos.return_value = set()
        github_reader.get_failed_issue_listing_repos.return_value = {"Gitcord"}
        # get_issue indicates the issue is still open or fails
        github_reader.get_issue.return_value = {"number": 42, "state": "open"}

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Tracker must remain assigned because listing failed and issue is still open
        rec_after = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_after["status"] == "assigned"

    def test_repo_issue_listing_failure_reconciled_if_get_issue_confirms_closed(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """If repo issue listing fails, tracker CAN be closed as resolved if get_issue confirms it is closed."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)

        storage.track_issue_assignment("Gitcord", 42, "alex", now - timedelta(days=3))

        github_reader.list_open_issues.return_value = []
        github_reader.list_org_repo_names.return_value = ["Gitcord"]
        github_reader.get_successful_issue_listing_repos.return_value = set()
        github_reader.get_failed_issue_listing_repos.return_value = {"Gitcord"}
        # get_issue confirms the issue is actually closed
        github_reader.get_issue.return_value = {"number": 42, "state": "closed"}

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        rec_after = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_after["status"] == "resolved"

    def test_rest_adapter_pagination_failure_preserves_active_tracker(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When GitHubRestAdapter encounters pagination failure yielding partial/no items, tracker remains assigned."""
        from ghdcbot.adapters.github.rest import GitHubPaginationError, GitHubRestAdapter

        _, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)

        storage.track_issue_assignment("Gitcord", 42, "alex", now - timedelta(days=3))
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "assigned"

        repos = [{"name": "Gitcord", "owner": {"login": "AOSSIE-Org"}}]

        # Page 1 yields issue 10 (unrelated), but page 2 raises GitHubPaginationError
        def mock_paginate(path: str, params: dict, raise_on_error: bool = False):
            yield [
                {
                    "number": 10,
                    "title": "Unrelated issue",
                    "state": "open",
                    "assignees": [],
                }
            ]
            if raise_on_error:
                raise GitHubPaginationError(f"HTTP 500 error fetching {path}")

        with GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com") as adapter:
            adapter._list_repos = MagicMock(return_value=repos)
            adapter.list_org_repo_names = MagicMock(return_value=["Gitcord"])
            adapter._paginate = MagicMock(side_effect=mock_paginate)
            adapter.get_issue = MagicMock(return_value={"number": 42, "state": "open"})

            run_issue_inactivity_lifecycle(
                github_reader=adapter,
                github_writer=github_writer,
                discord_writer=discord_writer,
                storage=storage,
                policy=policy,
                config=config,
                github_org="AOSSIE-Org",
                now=now,
            )

        # Incomplete pagination must NOT cause tracker 42 to resolve
        rec_after = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_after["status"] == "assigned"

    def test_reassigned_contributor_resets_tracking_and_not_immediately_unassigned(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """A re-assigned contributor must have tracking reset fresh and not be immediately unassigned."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)

        # Simulate alex was previously unassigned with old timestamps
        old_assigned = now - timedelta(days=20)
        old_reminded = now - timedelta(days=10)
        old_escalated = now - timedelta(days=3)
        storage.track_issue_assignment("Gitcord", 42, "alex", old_assigned)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old_reminded)
        storage.record_issue_inactivity_escalation("Gitcord", 42, "alex", old_escalated, status="unassigned")

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "unassigned"
        assert rec["reminder_sent_at"] is not None

        # Maintainer re-assigns alex to issue 42 on GitHub
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": old_assigned.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []

        # Run sync on the day they are re-assigned
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Must NOT be unassigned immediately or receive check-in DM immediately!
        github_writer.unassign_issue.assert_not_called()
        discord_writer.send_dm.assert_not_called()

        # Tracking must be reset to 'assigned' with clock starting at now
        rec_reassigned = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_reassigned["status"] == "assigned"
        assert rec_reassigned["assigned_at"] == now.isoformat()
        assert rec_reassigned["last_activity_at"] == now.isoformat()
        assert rec_reassigned["reminder_sent_at"] is None
        assert rec_reassigned["escalated_at"] is None

        # 7 days later: Stage 1 reminder DM is sent
        day7 = now + timedelta(days=7, hours=1)
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=day7,
        )

        discord_writer.send_dm.assert_called_once()
        rec_day7 = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_day7["status"] == "reminded"
        assert rec_day7["reminder_sent_at"] is not None

        # 14 days later (7 days after DM): auto-unassign triggers
        day14 = day7 + timedelta(days=7, hours=1)
        github_writer.unassign_issue.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=day14,
        )

        github_writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "alex")
        rec_day14 = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_day14["status"] == "unassigned"

    def test_activity_fetches_skipped_when_clocks_below_thresholds(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When inactivity and escalation clocks are below thresholds, activity API calls are skipped."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=2)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Refactor error handling",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Clocks below threshold -> activity calls skipped completely
        github_reader.get_issue_comments.assert_not_called()
        github_reader.list_pull_requests_for_author.assert_not_called()

        # last_activity_at left unchanged
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["last_activity_at"] == assigned_at.isoformat()
        assert rec["reminder_sent_at"] is None

        # At day 8, threshold is reached -> activity calls must be executed with since=assigned_at
        day8 = assigned_at + timedelta(days=8)
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=day8,
        )

        github_reader.get_issue_comments.assert_called_once_with("AOSSIE-Org", "Gitcord", 42)
        github_reader.list_pull_requests_for_author.assert_called_once_with("alex", repo="Gitcord")

    def test_author_prs_cached_across_multiple_issues_in_same_repo(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Raw PR results are cached per author & repo, avoiding duplicate search calls while keeping issue filtering."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=8)

        storage.track_issue_assignment("Gitcord", 42, "alex", assigned_at)
        storage.track_issue_assignment("Gitcord", 43, "alex", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 42,
                "title": "Fix issue 42",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            },
            {
                "repo": "Gitcord",
                "number": 43,
                "title": "Fix issue 43",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            },
        ]

        # PR only references issue 42 (not 43) and predates since
        pr_old = assigned_at - timedelta(days=5)
        github_reader.list_pull_requests_for_author.return_value = [
            {
                "number": 101,
                "title": "Resolves #42",
                "body": "Fixes #42",
                "created_at": pr_old.isoformat(),
                "updated_at": (now - timedelta(days=1)).isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        discord_writer.send_dm.return_value = True

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # list_pull_requests_for_author called only ONCE for alex in Gitcord, not twice!
        github_reader.list_pull_requests_for_author.assert_called_once_with("alex", repo="Gitcord")
        # But get_issue_comments called separately for each issue
        assert github_reader.get_issue_comments.call_count == 2

        # Issue 42 had activity via PR #101 -> clock reset, no DM sent
        rec42 = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec42["status"] == "assigned"
        assert rec42["reminder_sent_at"] is None

        # Issue 43 had no activity -> reminder DM sent
        rec43 = storage.get_issue_inactivity_record("Gitcord", 43, "alex")
        assert rec43["status"] == "reminded"
        assert rec43["reminder_sent_at"] is not None

    def test_run_issue_inactivity_uses_passed_open_issues(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When open_issues is provided, list_open_issues is not called again."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=10)

        prefetched_issues = [
            {
                "repo": "Gitcord",
                "number": 99,
                "title": "Prefetched issue",
                "assignees": [{"login": "alex"}],
                "created_at": assigned_at.isoformat(),
            }
        ]
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = True
        storage.track_issue_assignment("Gitcord", 99, "alex", assigned_at)

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
            open_issues=prefetched_issues,
        )

        # list_open_issues must NOT be called because open_issues was passed
        github_reader.list_open_issues.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 99, "alex")
        assert rec is not None
        assert rec["status"] == "reminded"

    def test_maintainer_assignee_skipped_from_reminders_and_unassignment(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Assignees with write access / maintainers are skipped and never reminded or unassigned."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="maintainer_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)

        # Simulate maintainer has write access
        github_reader.has_write_access.return_value = True
        storage.track_issue_assignment("Gitcord", 50, "maintainer_dev", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 50,
                "title": "Maintainer task",
                "assignees": [{"login": "maintainer_dev"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Must NOT send reminder DM or unassign
        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 50, "maintainer_dev")
        assert rec is not None
        assert rec["reminder_sent_at"] is None
        assert rec["escalated_at"] is None
        github_reader.has_write_access.assert_called()

    def test_mentor_in_mentor_github_users_is_skipped(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Assignees in mentor_github_users set are skipped from reminders and unassignment."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)
        storage.track_issue_assignment("Gitcord", 51, "mentor_bob", assigned_at)

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 51,
                "title": "Lead task",
                "assignees": [{"login": "mentor_bob"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
            mentor_github_users={"mentor_bob"},
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 51, "mentor_bob")
        assert rec is not None
        assert rec["reminder_sent_at"] is None
        assert rec["escalated_at"] is None

    def test_maintainer_check_not_run_when_neither_reminder_nor_unassign_due(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When issue is recently assigned and no action is due, maintainer checks are not executed."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=2)  # Under 7 days: neither reminder nor escalation is due

        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 52,
                "title": "Recent task",
                "assignees": [{"login": "recent_user"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        # Maintainer APIs were NOT called because no reminder or unassign was due
        github_reader.has_write_access.assert_not_called()
        github_reader.check_user_permission.assert_not_called()

    def test_inconclusive_permission_has_write_access_none_check_perm_none_skips_actions(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When permission check is inconclusive (both return None), reminder and unassignment are skipped."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="uncertain_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)

        github_reader.has_write_access.return_value = None
        github_reader.check_user_permission.return_value = None
        storage.track_issue_assignment("Gitcord", 53, "uncertain_dev", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 53,
                "title": "Inconclusive task",
                "assignees": [{"login": "uncertain_dev"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 53, "uncertain_dev")
        assert rec is not None
        assert rec["reminder_sent_at"] is None
        assert rec["escalated_at"] is None

    def test_inconclusive_permission_has_write_access_none_check_perm_raises_skips_actions(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When has_write_access is None and check_user_permission raises, assignee is skipped."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="uncertain_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)

        github_reader.has_write_access.return_value = None
        github_reader.check_user_permission.side_effect = RuntimeError("Rate limit exceeded")
        storage.track_issue_assignment("Gitcord", 54, "uncertain_dev", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 54,
                "title": "Rate limited perm task",
                "assignees": [{"login": "uncertain_dev"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 54, "uncertain_dev")
        assert rec is not None
        assert rec["reminder_sent_at"] is None
        assert rec["escalated_at"] is None

    def test_inconclusive_permission_both_apis_raise_skips_actions(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When both has_write_access and check_user_permission raise exceptions, assignee is skipped."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="uncertain_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)

        github_reader.has_write_access.side_effect = ConnectionError("Network down")
        github_reader.check_user_permission.side_effect = ConnectionError("Network down")
        storage.track_issue_assignment("Gitcord", 55, "uncertain_dev", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 55,
                "title": "Network failure task",
                "assignees": [{"login": "uncertain_dev"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 55, "uncertain_dev")
        assert rec is not None
        assert rec["reminder_sent_at"] is None
        assert rec["escalated_at"] is None

    def test_inconclusive_permission_not_cached_as_confirmed_negative(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """Inconclusive permission check is not cached as negative, allowing subsequent runs to detect elevated role."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="transient_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)

        # Run 1: permission check fails / inconclusive
        github_reader.has_write_access.return_value = None
        github_reader.check_user_permission.return_value = None
        storage.track_issue_assignment("Gitcord", 56, "transient_dev", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 56,
                "title": "Transient perm task",
                "assignees": [{"login": "transient_dev"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()

        # Run 2: permission check recovers and confirms elevated access
        github_reader.has_write_access.return_value = True
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now + timedelta(hours=1),
        )

        # Must still not send reminder or unassign because user is confirmed elevated
        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()

    def test_fallback_permission_elevated_role_skips_actions(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When has_write_access is inconclusive but check_user_permission returns elevated role, user is skipped."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="fallback_admin"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)

        github_reader.has_write_access.return_value = None
        github_reader.check_user_permission.return_value = "maintain"
        storage.track_issue_assignment("Gitcord", 57, "fallback_admin", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 57,
                "title": "Fallback admin task",
                "assignees": [{"login": "fallback_admin"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()

    def test_fallback_permission_confirmed_non_elevated_proceeds(
        self, setup_env: tuple[MagicMock, MagicMock, MagicMock, MockStorage, MutationPolicy, NotificationConfig]
    ) -> None:
        """When has_write_access is None but check_user_permission confirms non-elevated (read), inactivity proceeds."""
        github_reader, github_writer, discord_writer, storage, policy, config = setup_env
        storage.verified_mappings.append(IdentityMapping(discord_user_id="99887766", github_user="fallback_contributor"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=10)

        github_reader.has_write_access.return_value = None
        github_reader.check_user_permission.return_value = "read"
        github_reader.get_issue_comments.return_value = []
        github_reader.list_pull_requests_for_author.return_value = []
        discord_writer.send_dm.return_value = True

        storage.track_issue_assignment("Gitcord", 58, "fallback_contributor", assigned_at)
        github_reader.list_open_issues.return_value = [
            {
                "repo": "Gitcord",
                "number": 58,
                "title": "Fallback contributor task",
                "assignees": [{"login": "fallback_contributor"}],
                "created_at": assigned_at.isoformat(),
            }
        ]

        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_called_once()
        rec = storage.get_issue_inactivity_record("Gitcord", 58, "fallback_contributor")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None



class TestSqliteStorageInactivityMethods:
    """Test SQLite storage methods for issue inactivity tracking."""

    @pytest.fixture
    def storage(self, tmp_path) -> SqliteStorage:
        st = SqliteStorage(str(tmp_path))
        st.init_schema()
        return st

    def test_track_and_get_record(self, storage: SqliteStorage) -> None:
        now = datetime.now(UTC)
        storage.track_issue_assignment("Gitcord", 42, "alex", now)
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec is not None
        assert rec["repo"] == "Gitcord"
        assert rec["issue_number"] == 42
        assert rec["github_user"] == "alex"
        assert rec["status"] == "assigned"

    def test_update_activity_resets_reminder(self, storage: SqliteStorage) -> None:
        now = datetime.now(UTC)
        storage.track_issue_assignment("Gitcord", 42, "alex", now - timedelta(days=10))
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", now - timedelta(days=2))

        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

        # Contributor makes progress
        storage.update_issue_inactivity_activity("Gitcord", 42, "alex", now - timedelta(hours=1))
        rec_updated = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_updated["status"] == "assigned"
        assert rec_updated["reminder_sent_at"] is None

    def test_list_active_trackers_and_close(self, storage: SqliteStorage) -> None:
        now = datetime.now(UTC)
        storage.track_issue_assignment("Gitcord", 42, "alex", now)
        storage.track_issue_assignment("Gitcord", 43, "bob", now)

        active = storage.list_active_issue_inactivity_trackers()
        assert len(active) == 2

        storage.close_issue_inactivity_tracking("Gitcord", 42, "alex")
        active_after = storage.list_active_issue_inactivity_trackers()
        assert len(active_after) == 1
        assert active_after[0]["github_user"] == "bob"

    def test_sqlite_reassignment_resets_unassigned_record(self, storage: SqliteStorage) -> None:
        """When an unassigned contributor is tracked again, SQLite resets status and clears reminder."""
        old_time = datetime.now(UTC) - timedelta(days=20)
        storage.track_issue_assignment("Gitcord", 42, "alex", old_time)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old_time + timedelta(days=7))
        storage.record_issue_inactivity_escalation("Gitcord", 42, "alex", old_time + timedelta(days=14), status="unassigned")

        rec_before = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_before["status"] == "unassigned"
        assert rec_before["reminder_sent_at"] is not None
        assert rec_before["escalated_at"] is not None

        # Re-assign: track_issue_assignment should reset terminal status
        new_time = datetime.now(UTC)
        storage.track_issue_assignment("Gitcord", 42, "alex", new_time)

        rec_after = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec_after["status"] == "assigned"
        assert rec_after["reminder_sent_at"] is None
        assert rec_after["escalated_at"] is None
        assert rec_after["assigned_at"] == new_time.isoformat()

    def test_reply_after_reminder_then_silence_sends_second_reminder(self, storage: SqliteStorage) -> None:
        """Default config (auto_unassign off): reminder -> reply -> silence -> new reminder."""
        storage.create_identity_claim("11223344", "alex", "A" * 10, datetime.now(UTC) + timedelta(minutes=10))
        storage.mark_identity_verified("11223344", "alex")
        github_reader = MagicMock()
        github_reader.get_issue_assignment_events.return_value = []
        github_reader.has_write_access.return_value = False
        github_reader.check_user_permission.return_value = "none"
        github_reader.get_author_prs_for_inactivity = github_reader.list_pull_requests_for_author
        github_reader.list_pull_requests_for_author.return_value = []
        comments: list[dict] = []
        github_reader.get_issue_comments.side_effect = lambda *args, **kwargs: list(comments)
        discord_writer = MagicMock()
        discord_writer.send_dm.return_value = True
        policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
        config = NotificationConfig(issue_inactivity_reminders=True, issue_inactivity_days=7)
        assert config.issue_inactivity_auto_unassign is False
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        issues = [
            {"repo": "Gitcord", "number": 42, "title": "T", "assignees": [{"login": "alex"}], "created_at": t0.isoformat()}
        ]

        def run(day: int) -> None:
            run_issue_inactivity_lifecycle(
                github_reader=github_reader,
                github_writer=MagicMock(),
                discord_writer=discord_writer,
                storage=storage,
                policy=policy,
                config=config,
                github_org="AOSSIE-Org",
                now=t0 + timedelta(days=day),
                open_issues=issues,
            )

        run(0)
        run(8)
        assert discord_writer.send_dm.call_count == 1

        comments.append({"user": {"login": "alex"}, "created_at": (t0 + timedelta(days=9)).isoformat()})
        run(16)
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert rec["status"] == "assigned"
        assert rec["last_activity_at"] == (t0 + timedelta(days=9)).isoformat()
        assert discord_writer.send_dm.call_count == 1

        run(30)
        assert discord_writer.send_dm.call_count == 2
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["status"] == "reminded"


class TestGitHubRestAdapterInactivityHelpers:
    """Test helper methods on GitHubRestAdapter for inactivity and permission checks."""

    def test_get_author_prs_for_inactivity_success(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter
        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "items": [
                {
                    "number": 101,
                    "title": "Fix #42",
                    "body": "Resolves issue #42",
                    "user": {"login": "alex"},
                    "created_at": "2026-07-10T10:00:00Z",
                    "updated_at": "2026-07-11T12:00:00Z",
                    "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/101",
                }
            ]
        }
        adapter._request = MagicMock(return_value=mock_resp)

        prs = adapter.get_author_prs_for_inactivity("alex", repo="Gitcord")
        assert prs is not None
        assert len(prs) == 1
        assert prs[0]["number"] == 101
        assert prs[0]["body"] == "Resolves issue #42"

    def test_get_author_prs_for_inactivity_failure_returns_none(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter
        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 502
        adapter._request = MagicMock(return_value=mock_resp)

        prs = adapter.get_author_prs_for_inactivity("alex", repo="Gitcord")
        assert prs is None

    def test_has_write_access_via_collaborator_permission(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"permission": "admin"}
        adapter._request = create_autospec(adapter._request, return_value=mock_resp)

        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "mentor_lead") is True
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/mentor_lead/permission",
            params=None,
            allow_404=True,
        )

    def test_has_write_access_via_org_membership(self) -> None:
        """Org member with no explicit repo collaborator permission must return False (Issue #190)."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 404
        adapter._request = create_autospec(adapter._request, return_value=mock_resp)

        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "org_member") is False
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/org_member/permission",
            params=None,
            allow_404=True,
        )

    def test_has_write_access_org_member_read_only_returns_false(self) -> None:
        """Org member with read-only repo access must return False (Issue #190)."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"permission": "read"}
        adapter._request = create_autospec(adapter._request, return_value=mock_resp)

        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "org_member_read") is False
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/org_member_read/permission",
            params=None,
            allow_404=True,
        )

    def test_has_write_access_org_member_write_admin_returns_true(self) -> None:
        """Org member with write/admin repo access must return True."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        adapter._request = create_autospec(adapter._request)

        for role in ("write", "maintain", "admin"):
            adapter._request.reset_mock()
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"permission": role}
            adapter._request.return_value = mock_resp
            assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "org_member_elevated") is True
            adapter._request.assert_called_once_with(
                "GET",
                "/repos/AOSSIE-Org/Gitcord/collaborators/org_member_elevated/permission",
                params=None,
                allow_404=True,
            )

    def test_has_write_access_outside_collaborator_with_write_access_returns_true(self) -> None:
        """Non-org-member outside collaborator with write access returns True."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"permission": "write", "role_name": "write"}
        adapter._request = create_autospec(adapter._request, return_value=mock_resp)

        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "outside_collab") is True
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/outside_collab/permission",
            params=None,
            allow_404=True,
        )

    def test_has_write_access_returns_false_when_not_collaborator_or_member(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 404
        adapter._request = create_autospec(adapter._request, return_value=mock_resp)
        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "external_contributor") is False
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/external_contributor/permission",
            params=None,
            allow_404=True,
        )

    def test_has_write_access_returns_none_on_api_error(self) -> None:
        """API error case returns None (inconclusive), keeping failed checks separate from confirmed non-write access."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")

        mock_resp = MagicMock()
        mock_resp.status_code = 502
        adapter._request = create_autospec(adapter._request, return_value=mock_resp)

        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "someone") is None
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/someone/permission",
            params=None,
            allow_404=True,
        )

    def test_has_write_access_returns_none_on_api_exception(self) -> None:
        """Exception during permission check returns None (inconclusive)."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        adapter.check_user_permission = MagicMock(side_effect=RuntimeError("GitHub API timeout"))
        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "someone") is None
        adapter.check_user_permission.assert_called_once_with("AOSSIE-Org", "Gitcord", "someone")

    def test_permission_checks_call_helper_with_correct_arguments(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        adapter._request = create_autospec(adapter._request)

        # 1. check_user_permission call
        mock_perm_resp = MagicMock()
        mock_perm_resp.status_code = 200
        mock_perm_resp.json.return_value = {"permission": "read"}
        adapter._request.return_value = mock_perm_resp

        perm = adapter.check_user_permission("AOSSIE-Org", "Gitcord", "alice")
        assert perm == "read"
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/alice/permission",
            params=None,
            allow_404=True,
        )

        # 2. has_write_access call only calls collaborator permission endpoint
        adapter._request.reset_mock()
        mock_404_resp = MagicMock()
        mock_404_resp.status_code = 404
        adapter._request.return_value = mock_404_resp

        has_write = adapter.has_write_access("AOSSIE-Org", "Gitcord", "bob")
        assert has_write is False
        adapter._request.assert_called_once_with(
            "GET",
            "/repos/AOSSIE-Org/Gitcord/collaborators/bob/permission",
            params=None,
            allow_404=True,
        )

    def test_check_user_permission_levels_and_status_codes_against_http_layer(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        mock_client = MagicMock()
        adapter._client = mock_client

        # Direct permission levels
        for level in ("admin", "maintain", "write", "triage", "read", "none"):
            resp = MagicMock(status_code=200, headers={})
            resp.json.return_value = {"permission": level}
            mock_client.request.return_value = resp
            assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "user1") == level

        # user.permissions dict mapping: push -> write, pull -> read
        perms_map = [
            ("admin", "admin"),
            ("maintain", "maintain"),
            ("push", "write"),
            ("triage", "triage"),
            ("pull", "read"),
        ]
        for key, expected in perms_map:
            resp = MagicMock(status_code=200, headers={})
            resp.json.return_value = {"user": {"permissions": {key: True}}}
            mock_client.request.return_value = resp
            assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "user2") == expected

        # 404 -> not a collaborator, returns 'none'
        resp_404 = MagicMock(status_code=404, headers={})
        mock_client.request.return_value = resp_404
        assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "external") == "none"

        # 401 and 403 -> token lacks access, returns None
        for code in (401, 403):
            resp_err = MagicMock(status_code=code, headers={}, text="denied")
            mock_client.request.return_value = resp_err
            assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "user3") is None

        # Empty inputs
        assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "") is None
        assert adapter.check_user_permission("AOSSIE-Org", "", "user") is None

    def test_has_write_access_levels_and_status_codes_against_http_layer(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        mock_client = MagicMock()
        adapter._client = mock_client

        # 1. Elevated collaborator permissions -> True
        for level in ("admin", "maintain", "write"):
            mock_client.reset_mock()
            resp = MagicMock(status_code=200, headers={})
            resp.json.return_value = {"permission": level}
            mock_client.request.return_value = resp
            assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "maintainer") is True
            assert mock_client.request.call_count == 1
            assert "collaborators" in mock_client.request.call_args[0][1]

        # 2. Non-elevated collaborator permissions ("read", "triage", "none") -> False
        for level in ("read", "triage", "none"):
            mock_client.reset_mock()
            resp = MagicMock(status_code=200, headers={})
            resp.json.return_value = {"permission": level}
            mock_client.request.return_value = resp
            assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "reader") is False
            assert mock_client.request.call_count == 1
            assert "collaborators" in mock_client.request.call_args[0][1]

        # 3. Not a collaborator (404) -> False
        mock_client.reset_mock()
        mock_client.request.side_effect = None
        mock_client.request.return_value = MagicMock(status_code=404, headers={})
        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "ext_contributor") is False
        assert mock_client.request.call_count == 1
        assert "collaborators" in mock_client.request.call_args[0][1]

        # 4. Error on collaborator check (401, 403, 500, 502) -> None (inconclusive)
        for code in (401, 403, 500, 502):
            mock_client.reset_mock()
            mock_client.request.side_effect = None
            mock_client.request.return_value = MagicMock(status_code=code, headers={}, text="Error")
            assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "unknown") is None
            assert all("collaborators" in call[0][1] for call in mock_client.request.call_args_list)

        # 5. Empty username, repo, or owner (when no default org configured) -> False
        assert adapter.has_write_access("AOSSIE-Org", "Gitcord", "") is False
        assert adapter.has_write_access("AOSSIE-Org", "", "user") is False
        adapter_no_org = GitHubRestAdapter("fake-token", "", "https://api.github.com")
        assert adapter_no_org.has_write_access("", "Gitcord", "user") is False

    def test_inactivity_lifecycle_processes_contributor_with_rest_adapter(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        mock_client = MagicMock()
        adapter._client = mock_client

        # External contributor: 404 for collaborator check
        def mock_http(method: str, path: str, **kwargs):
            if "collaborators" in path:
                return MagicMock(status_code=404, headers={})
            if "issues" in path:
                r = MagicMock(status_code=200, headers={})
                r.json.return_value = []
                return r
            return MagicMock(status_code=404, headers={})

        mock_client.request.side_effect = mock_http

        storage = MockStorage()
        storage.verified_mappings.append(IdentityMapping(discord_user_id="12345", github_user="active_contrib"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)
        storage.track_issue_assignment("Gitcord", 77, "active_contrib", assigned_at)

        adapter.list_open_issues = MagicMock(return_value=[{
            "repo": "Gitcord",
            "number": 77,
            "title": "Fix something",
            "assignees": [{"login": "active_contrib"}],
            "created_at": assigned_at.isoformat(),
        }])
        adapter.list_org_repo_names = MagicMock(return_value=["Gitcord"])
        adapter.list_pull_requests_for_author = MagicMock(return_value=[])
        adapter.get_author_prs_for_inactivity = MagicMock(return_value=[])
        adapter.get_issue_comments = MagicMock(return_value=[])

        discord_writer = MagicMock()
        discord_writer.send_dm.return_value = True
        github_writer = MagicMock()
        policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
        config = NotificationConfig(issue_inactivity_reminders=True, issue_inactivity_days=7)

        run_issue_inactivity_lifecycle(
            github_reader=adapter,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_called_once()
        rec = storage.get_issue_inactivity_record("Gitcord", 77, "active_contrib")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] is not None

    def test_inactivity_lifecycle_skips_write_access_user_with_rest_adapter(self) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        mock_client = MagicMock()
        adapter._client = mock_client

        # Maintainer: 200 admin for collaborator check
        resp = MagicMock(status_code=200, headers={})
        resp.json.return_value = {"permission": "admin"}
        mock_client.request.return_value = resp

        storage = MockStorage()
        storage.verified_mappings.append(IdentityMapping(discord_user_id="12345", github_user="admin_user"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)
        storage.track_issue_assignment("Gitcord", 88, "admin_user", assigned_at)

        adapter.list_open_issues = MagicMock(return_value=[{
            "repo": "Gitcord",
            "number": 88,
            "title": "Maintainer task",
            "assignees": [{"login": "admin_user"}],
            "created_at": assigned_at.isoformat(),
        }])
        adapter.list_org_repo_names = MagicMock(return_value=["Gitcord"])

        discord_writer = MagicMock()
        github_writer = MagicMock()
        policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
        config = NotificationConfig(issue_inactivity_reminders=True, issue_inactivity_days=7)

        run_issue_inactivity_lifecycle(
            github_reader=adapter,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()

    def test_inactivity_lifecycle_logs_warning_on_permission_exception(self, caplog) -> None:
        github_reader = MagicMock()
        github_reader.get_issue_assignment_events.return_value = []
        github_reader.has_write_access.side_effect = TypeError("missing params")
        github_reader.check_user_permission.side_effect = TypeError("missing params")

        storage = MockStorage()
        storage.verified_mappings.append(IdentityMapping(discord_user_id="12345", github_user="test_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)
        storage.track_issue_assignment("Gitcord", 99, "test_dev", assigned_at)

        github_reader.list_open_issues.return_value = [{
            "repo": "Gitcord",
            "number": 99,
            "title": "Exception task",
            "assignees": [{"login": "test_dev"}],
            "created_at": assigned_at.isoformat(),
        }]
        github_reader.list_org_repo_names.return_value = ["Gitcord"]

        discord_writer = MagicMock()
        github_writer = MagicMock()
        policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
        config = NotificationConfig(issue_inactivity_reminders=True, issue_inactivity_days=7)

        caplog.set_level("WARNING")
        run_issue_inactivity_lifecycle(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        discord_writer.send_dm.assert_not_called()
        # Verify that the exception was logged at WARNING level, not swallowed at DEBUG
        warning_messages = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert any("Failed to check write access for assignee in Gitcord: test_dev" in m for m in warning_messages)
        assert any("Failed to check user permission for assignee in Gitcord: test_dev" in m for m in warning_messages)
        assert any("Skipping inactivity check for assignee due to inconclusive permission check" in m for m in warning_messages)

    def test_inactivity_lifecycle_skips_assignee_when_rest_adapter_permission_fails(self) -> None:
        """When GitHubRestAdapter encounters API error on collaborator check, assignee is skipped."""
        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("fake-token", "AOSSIE-Org", "https://api.github.com")
        mock_client = MagicMock()
        adapter._client = mock_client

        # API error (502 Bad Gateway) for collaborator check
        mock_client.request.return_value = MagicMock(status_code=502, headers={}, reason_phrase="Bad Gateway")

        storage = MockStorage()
        storage.verified_mappings.append(IdentityMapping(discord_user_id="12345", github_user="uncertain_dev"))
        now = datetime.now(UTC)
        assigned_at = now - timedelta(days=20)
        storage.track_issue_assignment("Gitcord", 101, "uncertain_dev", assigned_at)

        adapter.list_open_issues = MagicMock(return_value=[{
            "repo": "Gitcord",
            "number": 101,
            "title": "Failed perm task",
            "assignees": [{"login": "uncertain_dev"}],
            "created_at": assigned_at.isoformat(),
        }])
        adapter.list_org_repo_names = MagicMock(return_value=["Gitcord"])

        discord_writer = MagicMock()
        github_writer = MagicMock()
        policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True)
        config = NotificationConfig(issue_inactivity_reminders=True, issue_inactivity_days=7)

        run_issue_inactivity_lifecycle(
            github_reader=adapter,
            github_writer=github_writer,
            discord_writer=discord_writer,
            storage=storage,
            policy=policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
        )

        # Must NOT send reminder or unassign when permission check fails
        discord_writer.send_dm.assert_not_called()
        github_writer.unassign_issue.assert_not_called()
        rec = storage.get_issue_inactivity_record("Gitcord", 101, "uncertain_dev")
        assert rec is not None
        assert rec["reminder_sent_at"] is None
        assert rec["escalated_at"] is None


_CHECKIN = "issue_inactivity_checkin_dry_run"
_LOGGED_CHECKIN = {
    "event_type": _CHECKIN,
    "context": {"repo": "Gitcord", "issue_number": 42, "github_user": "alex"},
}


class TestAuditLogged:
    """_audit_logged matches an event only for the same type, repo, issue and assignee."""

    def test_matches_the_same_event(self) -> None:
        assert _audit_logged([_LOGGED_CHECKIN], _CHECKIN, "Gitcord", 42, "alex")

    @pytest.mark.parametrize(
        ("event_type", "repo", "issue_number", "assignee"),
        [
            ("issue_inactivity_escalated_dry_run", "Gitcord", 42, "alex"),
            ("issue_inactivity_checkin_dry_run", "Other", 42, "alex"),
            ("issue_inactivity_checkin_dry_run", "Gitcord", 43, "alex"),
            ("issue_inactivity_checkin_dry_run", "Gitcord", 42, "bob"),
        ],
        ids=["event-type", "repo", "issue", "assignee"],
    )
    def test_a_different_event_is_not_a_match(
        self, event_type: str, repo: str, issue_number: int, assignee: str
    ) -> None:
        assert not _audit_logged([_LOGGED_CHECKIN], event_type, repo, issue_number, assignee)

    def test_ignores_non_dict_and_flat_entries(self) -> None:
        flat = {
            "action": _CHECKIN,
            "repo": "Gitcord",
            "issue_number": 42,
            "github_user": "alex",
        }
        assert not _audit_logged(["text", flat], _CHECKIN, "Gitcord", 42, "alex")


class TestSqliteInactivityCaseInsensitivity:
    """SqliteStorage issue inactivity methods match github_user case-insensitively."""

    def test_case_variant_operations_do_not_duplicate_or_miss_records(self, tmp_path) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        t1 = datetime(2026, 1, 2, tzinfo=UTC)
        t2 = datetime(2026, 1, 8, tzinfo=UTC)
        t3 = datetime(2026, 1, 15, tzinfo=UTC)

        # Insert with mixed-case login
        storage.track_issue_assignment("Gitcord", 42, "AliceDev", assigned_at=t0)
        # Lookup with different casing finds the same record
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alicedev")
        assert rec is not None
        assert rec["status"] == "assigned"

        # Re-tracking with uppercase does not create a duplicate row
        storage.track_issue_assignment("Gitcord", 42, "ALICEDEV", assigned_at=t1)
        assert len(storage.list_active_issue_inactivity_trackers("Gitcord")) == 1

        # Activity, reminder, escalation, close, and reset all match regardless of casing
        storage.update_issue_inactivity_activity("Gitcord", 42, "AliceDev", t1)
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "alicedev")
        assert rec is not None
        assert rec["last_activity_at"] == t1.isoformat()

        storage.record_issue_inactivity_reminder("Gitcord", 42, "ALICEDEV", t2)
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "AliceDev")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] == t2.isoformat()

        storage.record_issue_inactivity_escalation("Gitcord", 42, "alicedev", t3)
        rec = storage.get_issue_inactivity_record("Gitcord", 42, "AliceDev")
        assert rec is not None
        assert rec["status"] == "unassigned"

        # Reset after closed status matches existing row and does not duplicate
        storage.reset_issue_inactivity_tracking("Gitcord", 42, "AliceDev", assigned_at=t3)
        active = storage.list_active_issue_inactivity_trackers("Gitcord")
        assert len(active) == 1
        assert active[0]["status"] == "assigned"

        storage.close_issue_inactivity_tracking("Gitcord", 42, "ALICEDEV", status="resolved")
        assert storage.list_active_issue_inactivity_trackers("Gitcord") == []

    def test_preexisting_mixed_case_row_is_found_and_updated(self, tmp_path) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        t0 = datetime(2026, 1, 1, tzinfo=UTC)
        t1 = datetime(2026, 1, 5, tzinfo=UTC)

        # Simulate a legacy mixed-case row already present in DB
        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO issue_inactivity_tracking
                    (repo, issue_number, github_user, assigned_at, last_activity_at, last_checked_at, status)
                VALUES (?, ?, ?, ?, ?, ?, 'assigned')
                """,
                ("Gitcord", 99, "LegacyUser", t0.isoformat(), t0.isoformat(), t0.isoformat()),
            )

        storage.record_issue_inactivity_reminder("Gitcord", 99, "legacyuser", t1)
        rec = storage.get_issue_inactivity_record("Gitcord", 99, "LEGACYUSER")
        assert rec is not None
        assert rec["status"] == "reminded"
        assert rec["reminder_sent_at"] == t1.isoformat()

        # Re-tracking does not create a second row
        storage.track_issue_assignment("Gitcord", 99, "legacyuser", assigned_at=t1)
        assert len(storage.list_active_issue_inactivity_trackers("Gitcord")) == 1

    def test_legacy_duplicate_rows_select_canonical_lifecycle_consistently(self, tmp_path) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        jan1 = datetime(2026, 1, 1, tzinfo=UTC)
        jan10 = datetime(2026, 1, 10, tzinfo=UTC)
        jan15 = datetime(2026, 1, 15, tzinfo=UTC)
        jan20 = datetime(2026, 1, 20, tzinfo=UTC)

        # Case 1: older active AliceDev + newer terminal alicedev -> tracks/resets newer terminal row
        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO issue_inactivity_tracking
                    (repo, issue_number, github_user, assigned_at, last_activity_at, last_checked_at, status)
                VALUES (?, ?, ?, ?, ?, ?, 'assigned')
                """,
                ("Gitcord", 7, "AliceDev", jan1.isoformat(), jan1.isoformat(), jan1.isoformat()),
            )
            conn.execute(
                """
                INSERT INTO issue_inactivity_tracking
                    (repo, issue_number, github_user, assigned_at, last_activity_at, last_checked_at, status)
                VALUES (?, ?, ?, ?, ?, ?, 'resolved')
                """,
                ("Gitcord", 7, "alicedev", jan10.isoformat(), jan10.isoformat(), jan10.isoformat()),
            )

        storage.track_issue_assignment("Gitcord", 7, "alicedev", assigned_at=jan15)
        rec = storage.get_issue_inactivity_record("Gitcord", 7, "AliceDev")
        assert rec is not None
        assert rec["github_user"] == "alicedev"
        assert rec["status"] == "assigned"
        assert rec["assigned_at"] == jan15.isoformat()

        # Case 2: reminder update preserves canonical row's activity clock without switching to older row
        storage.update_issue_inactivity_activity("Gitcord", 7, "alicedev", jan15)
        storage.record_issue_inactivity_reminder("Gitcord", 7, "AliceDev", jan20)
        rec_after = storage.get_issue_inactivity_record("Gitcord", 7, "alicedev")
        assert rec_after is not None
        assert rec_after["github_user"] == "alicedev"
        assert rec_after["status"] == "reminded"
        assert rec_after["last_activity_at"] == jan15.isoformat()


class TestEventAwareInactivity:
    """Reconcile real stored trackers and assignment history before acting."""

    @pytest.fixture
    def lab(self, tmp_path):
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        reader = MagicMock()
        reader.has_write_access.return_value = False
        reader.get_issue_comments.return_value = []
        reader.get_author_prs_for_inactivity.return_value = []
        reader.get_issue_assignment_events.return_value = []
        writer = MagicMock()
        writer.unassign_issue.return_value = True
        discord = MagicMock()
        discord.send_dm.return_value = True
        storage.create_identity_claim(
            "11223344", "alex", "A" * 10, datetime.now(UTC) + timedelta(minutes=10)
        )
        storage.mark_identity_verified("11223344", "alex")
        config = NotificationConfig(
            issue_inactivity_reminders=True,
            issue_inactivity_auto_unassign=True,
        )
        policy = MutationPolicy(
            mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True
        )
        return storage, reader, writer, discord, config, policy

    @staticmethod
    def event(at, event_type="issue_assigned", user="alex", repo="Gitcord", number=42, event_id="2"):
        return ContributionEvent(
            user, event_type, repo, at,
            {"issue_number": number, "assignment_event_id": event_id},
        )

    @staticmethod
    def run(lab, now, events=(), users=("alex",), policy=None):
        storage, reader, writer, discord, config, default_policy = lab
        run_issue_inactivity_lifecycle(
            github_reader=reader,
            github_writer=writer,
            discord_writer=discord,
            storage=storage,
            policy=policy or default_policy,
            config=config,
            github_org="AOSSIE-Org",
            now=now,
            open_issues=[{"repo": "Gitcord", "number": 42, "assignees": list(users)}],
            assignment_events=events,
        )

    def test_reset_is_scoped_and_replays_preserve_normal_deadlines(self, lab):
        storage, reader, writer, discord, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        storage.track_issue_assignment("Gitcord", 42, "bob", now - timedelta(days=1))
        bob_before = storage.get_issue_inactivity_record("Gitcord", 42, "bob")
        event = self.event(now - timedelta(minutes=1), user="ALEx")
        # Other issue, repo and assignee events must not affect Alex or Bob.
        events = [event, self.event(now, number=43), self.event(now, repo="Other"),
                  self.event(now, user="charlie")]
        self.run(lab, now, events, users=("alex", "bob"))
        writer.unassign_issue.assert_not_called()
        discord.send_dm.assert_not_called()
        reader.get_issue_assignment_events.assert_not_called()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "bob") == bob_before
        record = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert record["assigned_at"] == now.isoformat()
        assert record["assignment_event_id"] == "2"

        self.run(lab, now + timedelta(days=6), [event])
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex") == record
        reader.get_issue_assignment_events.return_value = [event]
        self.run(lab, now + timedelta(days=7), [event])
        discord.send_dm.assert_called_once()
        writer.unassign_issue.assert_not_called()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["status"] == "reminded"

        self.run(lab, now + timedelta(days=14), [event])
        writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "alex")

    @pytest.mark.parametrize("failure", [None, RuntimeError("temporary failure")])
    def test_incomplete_history_defers_escalation_then_recovers(self, lab, failure):
        storage, reader, writer, _, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        tracker = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        if isinstance(failure, Exception):
            reader.get_issue_assignment_events.side_effect = failure
        else:
            reader.get_issue_assignment_events.return_value = failure
        self.run(lab, now)
        writer.unassign_issue.assert_not_called()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex") == tracker

        # The event was outside the persisted activity window, but the complete
        # timeline proves the contributor was recently reassigned.
        reader.get_issue_assignment_events.side_effect = None
        reader.get_issue_assignment_events.return_value = [
            self.event(now - timedelta(minutes=2), "issue_unassigned", event_id="1"),
            self.event(now - timedelta(minutes=1)),
        ]
        self.run(lab, now + timedelta(minutes=1))
        writer.unassign_issue.assert_not_called()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["status"] == "assigned"

    @pytest.mark.parametrize("marker", ["1", None])
    def test_identical_timestamps_use_event_identity(self, lab, marker):
        storage, reader, writer, _, _, _ = lab
        event_time = datetime(2026, 12, 1, 12, tzinfo=UTC)
        observed = event_time + timedelta(milliseconds=500)
        storage.track_issue_assignment("Gitcord", 42, "alex", observed, assignment_event_id=marker)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", observed + timedelta(days=7))
        reader.get_issue_assignment_events.return_value = [
            self.event(event_time, event_id="1"),
            self.event(event_time, "issue_unassigned", event_id="2"),
            self.event(event_time, event_id="3"),
        ]
        now = observed + timedelta(days=14)
        self.run(lab, now)
        writer.unassign_issue.assert_not_called()
        record = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert record["assignment_event_id"] == "3"
        assert record["assigned_at"] == now.isoformat()
        self.run(lab, now + timedelta(days=1))
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex") == record

    @pytest.mark.parametrize("legacy", [False, True])
    def test_stored_same_second_reassignment_does_not_reset_at_first_reminder(self, lab, legacy):
        storage, reader, writer, discord, _, _ = lab
        event_time = datetime(2026, 12, 1, 12, tzinfo=UTC)
        observed = event_time + timedelta(milliseconds=500)
        events = [
            self.event(event_time, event_id="1"),
            self.event(event_time, "issue_unassigned", event_id="2"),
            self.event(event_time, event_id="3"),
        ]
        if legacy:
            # The old reader stored the first assignment and unassignment without IDs.
            storage.record_contributions([
                self.event(event_time, event_id=None),
                self.event(event_time, "issue_unassigned", event_id=None),
            ])
        assert storage.record_contributions(events) == (1 if legacy else 3)
        persisted = storage.list_contributions(event_time)
        assert [event.payload["assignment_event_id"] for event in persisted] == ["1", "2", "3"]

        self.run(lab, observed, persisted)
        record = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert record["assignment_event_id"] == "3"
        assert record["assigned_at"] == observed.isoformat()
        assert storage.record_contributions(events) == 0

        reader.get_issue_assignment_events.return_value = events
        self.run(lab, observed + timedelta(days=7), persisted)
        discord.send_dm.assert_called_once()
        writer.unassign_issue.assert_not_called()
        reminded = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        assert reminded["status"] == "reminded"
        assert reminded["assigned_at"] == observed.isoformat()
        assert reminded["assignment_event_id"] == "3"

        self.run(lab, observed + timedelta(days=14), persisted)
        writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "alex")

    @pytest.mark.parametrize("reason", [
        "history_older_than_persisted",
        "latest_event_not_active_assignment",
        "event_id_missing",
        "known_event_missing",
    ])
    def test_inconsistent_assignment_history_deferral_logs_reason(self, lab, caplog, reason):
        storage, reader, writer, discord, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16) + timedelta(milliseconds=500)
        storage.track_issue_assignment("Gitcord", 42, "alex", old, assignment_event_id="1")
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        before = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        persisted = []
        if reason == "history_older_than_persisted":
            persisted = [self.event(old - timedelta(seconds=1), event_id="1")]
            fresh = [self.event(old - timedelta(seconds=2), event_id="1")]
        elif reason == "latest_event_not_active_assignment":
            fresh = [self.event(old - timedelta(seconds=1), "issue_unassigned", event_id="2")]
        elif reason == "event_id_missing":
            fresh = [self.event(old.replace(microsecond=0), event_id=None)]
        else:
            fresh = [self.event(old - timedelta(seconds=1), event_id="2")]

        reader.get_issue_assignment_events.return_value = fresh
        self.run(lab, now, persisted)

        writer.unassign_issue.assert_not_called()
        discord.send_dm.assert_not_called()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex") == before
        records = [record for record in caplog.records if getattr(record, "reason", None) == reason]
        assert len(records) == 1
        assert (records[0].repo, records[0].issue, records[0].assignee) == ("Gitcord", 42, "alex")

    def test_latest_event_unassigned_does_not_reopen_tracker(self, lab):
        storage, reader, writer, _, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        removed = self.event(now - timedelta(minutes=1), "issue_unassigned")
        reader.get_issue_assignment_events.return_value = [removed]
        self.run(lab, now, [removed])
        writer.unassign_issue.assert_not_called()

        self.run(lab, now + timedelta(minutes=1), [removed], users=())
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["status"] == "unassigned"

    def test_stale_conditional_reset_cannot_overwrite_new_tracker(self, lab):
        storage, *_ = lab
        old = datetime(2026, 12, 1, tzinfo=UTC)
        now = old + timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old)
        assert storage.reset_issue_inactivity_tracking(
            "Gitcord", 42, "alex", now, expected_assigned_at=old.isoformat(),
            assignment_event_id="2",
        )
        assert not storage.reset_issue_inactivity_tracking(
            "Gitcord", 42, "alex", now + timedelta(days=1), expected_assigned_at=old.isoformat(),
            assignment_event_id="2",
        )
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["assigned_at"] == now.isoformat()

    def test_read_only_policy_never_unassigns_and_reassignment_clears_old_reminder(self, lab):
        storage, reader, writer, discord, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        event = self.event(now - timedelta(minutes=1))
        policy = MutationPolicy(
            mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=False
        )
        self.run(lab, now, [event], policy=policy)
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["status"] == "assigned"
        writer.unassign_issue.assert_not_called()
        discord.send_dm.assert_not_called()
        reader.get_issue_assignment_events.assert_not_called()

    def test_schema_upgrade_preserves_existing_trackers(self, tmp_path):
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        old = datetime(2026, 12, 1, tzinfo=UTC)
        storage.track_issue_assignment("Gitcord", 42, "alex", old)
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=7))
        before = storage.get_issue_inactivity_record("Gitcord", 42, "alex")
        # Simulate the pre-fix schema, then reopen and initialize twice.
        with storage._connect() as conn:
            conn.execute("ALTER TABLE issue_inactivity_tracking DROP COLUMN assignment_event_id")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.init_schema()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex") == before

    def test_unrelated_or_historical_events_do_not_reset_continuous_assignment(self, lab):
        storage, reader, writer, _, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old, assignment_event_id="1")
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        original = self.event(old - timedelta(seconds=1), event_id="1")
        events = [
            original,
            self.event(now - timedelta(minutes=1), number=43),
            self.event(now - timedelta(minutes=1), repo="Other"),
            self.event(now - timedelta(minutes=1), user="bob"),
        ]
        reader.get_issue_assignment_events.return_value = [original]
        self.run(lab, now, events)
        writer.unassign_issue.assert_called_once_with("AOSSIE-Org", "Gitcord", 42, "alex")
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["assigned_at"] == old.isoformat()

    def test_assignment_timeline_cached_for_multiple_due_assignees(self, lab):
        storage, reader, writer, _, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        for user in ("alex", "bob"):
            storage.track_issue_assignment("Gitcord", 42, user, old)
            storage.record_issue_inactivity_reminder("Gitcord", 42, user, old + timedelta(days=8))
        reader.get_issue_assignment_events.return_value = [
            self.event(old - timedelta(seconds=1), user="alex"),
            self.event(old - timedelta(seconds=1), user="bob"),
        ]
        self.run(lab, now, users=("alex", "bob"))
        reader.get_issue_assignment_events.assert_called_once_with("AOSSIE-Org", "Gitcord", 42)
        assert writer.unassign_issue.call_count == 2

    def test_missing_known_event_defers_instead_of_escalating(self, lab):
        storage, reader, writer, _, _, _ = lab
        now = datetime(2026, 12, 29, 12, tzinfo=UTC)
        old = now - timedelta(days=16)
        storage.track_issue_assignment("Gitcord", 42, "alex", old, assignment_event_id="1")
        storage.record_issue_inactivity_reminder("Gitcord", 42, "alex", old + timedelta(days=8))
        reader.get_issue_assignment_events.return_value = []
        self.run(lab, now)
        writer.unassign_issue.assert_not_called()
        assert storage.get_issue_inactivity_record("Gitcord", 42, "alex")["status"] == "reminded"
