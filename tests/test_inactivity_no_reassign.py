"""An issue freed for inactivity stays unassigned on the next sync."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import (
    AssignmentConfig,
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    IdentityMapping,
    NotificationConfig,
    PermissionConfig,
    RuntimeConfig,
)
from ghdcbot.engine.orchestrator import Orchestrator


def _issue(number, assignees):
    return {"repo": "r", "number": number, "title": "t", "assignees": assignees}


def test_issue_unassigned_for_inactivity_is_not_auto_assigned(tmp_path, monkeypatch):
    # Bulk auto-assignment with GitHub write only runs with this override.
    monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    now = datetime.now(UTC)
    storage.track_issue_assignment("r", 5, "alex", now - timedelta(days=20))
    storage.record_issue_inactivity_reminder("r", 5, "alex", now - timedelta(days=8))

    reader = MagicMock()
    reader.list_contributions.return_value = []
    reader.list_open_pull_requests.return_value = []
    reader.has_write_access.return_value = False
    reader.get_issue_comments.return_value = []
    reader.list_pull_requests_for_author.return_value = []
    reader.peek_repos_for_sync.return_value = 1
    reader.sync_repos_processed = 1
    reader.sync_request_count = 0
    reader.sync_incomplete_repos = frozenset()
    writer = MagicMock()
    writer.unassign_issue.return_value = True
    config = BotConfig(
        runtime=RuntimeConfig(
            mode="active",
            data_dir=str(tmp_path),
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="org",
            token="t",
            api_base="https://api.github.com",
            permissions=PermissionConfig(read=True, write=True),
        ),
        discord=DiscordConfig(
            guild_id="1",
            token="t",
            notifications=NotificationConfig(
                issue_inactivity_reminders=True,
                issue_inactivity_auto_unassign=True,
            ),
        ),
        assignments=AssignmentConfig(issue_assignees=["Mentor"], review_roles=[]),
        identity_mappings=[IdentityMapping(github_user="mentor1", discord_user_id="1")],
    )
    orchestrator = Orchestrator(
        github_reader=reader,
        github_writer=writer,
        discord_reader=SimpleNamespace(list_member_roles=lambda: {"1": ["Mentor"]}),
        discord_writer=MagicMock(),
        storage=storage,
        config=config,
    )

    reader.list_open_issues.return_value = [_issue(5, [{"login": "alex"}])]
    orchestrator.run_once()
    writer.unassign_issue.assert_called_once()

    # Next sync: #5 is now free, and #6 is an ordinary new issue.
    reader.list_open_issues.return_value = [_issue(5, []), _issue(6, [])]
    orchestrator.run_once()

    assigned = [call.args[2] for call in writer.assign_issue.call_args_list]
    assert assigned == [6]

    # A new contributor takes #5, which lifts the exclusion.
    reader.list_open_issues.return_value = [_issue(5, [{"login": "bea"}])]
    orchestrator.run_once()
    assert ("r", 5) not in storage.list_issues_unassigned_for_inactivity()

    # They are later unassigned by hand, so #5 is planned like any other issue.
    writer.assign_issue.reset_mock()
    reader.list_open_issues.return_value = [_issue(5, [])]
    orchestrator.run_once()
    assert [call.args[2] for call in writer.assign_issue.call_args_list] == [5]


def test_manual_unassignment_is_not_excluded(tmp_path):
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.track_issue_assignment("r", 7, "alex", datetime.now(UTC))

    storage.close_issue_inactivity_tracking("r", 7, "alex", status="unassigned")

    assert ("r", 7) not in storage.list_issues_unassigned_for_inactivity()
