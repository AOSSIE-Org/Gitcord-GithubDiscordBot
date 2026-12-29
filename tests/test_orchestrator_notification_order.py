from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import RunMode
from ghdcbot.engine.orchestrator import Orchestrator


def test_notifications_dispatch_before_open_issue_and_pr_scans(tmp_path) -> None:
    call_order: list[str] = []
    now = datetime.now(UTC) - timedelta(minutes=1)

    class Reader:
        def list_contributions(self, since, repo_since=None):
            call_order.append("list_contributions")
            return [
                ContributionEvent(
                    github_user="alice",
                    event_type="pr_opened",
                    repo="repo-a",
                    created_at=now,
                    payload={"pr_number": 1, "title": "PR 1"},
                )
            ]

        def list_open_issues(self):
            call_order.append("list_open_issues")
            return []

        def list_open_pull_requests(self):
            call_order.append("list_open_pull_requests")
            return []

    class DiscordReader:
        def list_roles(self):
            return []

        def list_member_roles(self):
            call_order.append("list_member_roles")
            return {}

    class DiscordWriter:
        def add_role(self, guild_id: str, discord_user_id: str, role_id: str) -> bool:
            return True

        def remove_role(self, guild_id: str, discord_user_id: str, role_id: str) -> bool:
            return True

        def create_message(self, channel_id: str, content: str, *, embeds=None) -> str | None:
            call_order.append("create_message")
            return "msg-1"

        def edit_message(self, channel_id: str, message_id: str, content: str, *, embeds=None) -> bool:
            return True

        def send_dm(self, discord_user_id: str, content: str, *, embeds=None) -> bool:
            return True

    class GitHubWriter:
        def add_issue_assignees(self, owner, repo, issue_number, assignees):
            return []

        def request_pr_reviewers(self, owner, repo, pr_number, reviewers):
            return []

        def add_issue_comment(self, owner, repo, issue_number, body):
            return True

    storage = SqliteStorage(str(tmp_path / "db.sqlite3"))
    storage.init_schema()
    cfg = SimpleNamespace(
        runtime=SimpleNamespace(
            mode=RunMode.ACTIVE,
            data_dir=str(tmp_path),
            activity_period_days=7,
            first_sync_activity_window_hours=24,
            enable_discord_role_updates=False,
        ),
        github=SimpleNamespace(
            org="AOSSIE-Org",
            permissions=SimpleNamespace(read=True, write=False),
            repos=SimpleNamespace(mode="allow", names=["repo-a"]),
        ),
        discord=SimpleNamespace(
            guild_id="123456",
            permissions=SimpleNamespace(read=True, write=True),
            pr_open_channels={"repo-a": "ch-a"},
            invite_url=None,
            activity_channel_id=None,
            digest=None,
            notifications=SimpleNamespace(
                enabled=True,
                pr_opened=True,
                issue_opened=False,
                issue_assignment=False,
                pr_review_requested=False,
                pr_review_result=False,
                pr_review_comment=False,
                pr_merged=False,
                pr_closed=False,
                issue_reopened=False,
                pr_reopened=False,
                pr_opened_github_comment=False,
                issue_opened_github_comment=False,
                coderabbit_reminders=False,
                pr_channel_timeline=False,
                inactivity=None,
            ),
        ),
        assignments=SimpleNamespace(issue_assignees=[], review_roles=[]),
        roles=[],
        repo_contributor_roles={},
        identity_mappings=[],
    )

    Orchestrator(
        config=cfg,
        github_reader=Reader(),
        github_writer=GitHubWriter(),
        discord_reader=DiscordReader(),
        discord_writer=DiscordWriter(),
        storage=storage,
    ).run_once()

    assert call_order.index("create_message") < call_order.index("list_member_roles")
    assert call_order.index("create_message") < call_order.index("list_open_issues")
    assert call_order.index("create_message") < call_order.index("list_open_pull_requests")
