"""Exercise automatic issue routing with no live GitHub or Discord writes."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import AssignmentConfig, BotConfig
from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy
from ghdcbot.engine.orchestrator import Orchestrator
from ghdcbot.engine.planning import plan_github_assignments


@pytest.mark.parametrize(
    "enabled,away,expected",
    [
        (False, ["alice"], ["alice", "bob", "cara"]),
        (True, [" ALICE "], ["bob", "cara", "bob"]),
        (True, ["alice", "bob", "cara"], []),
    ],
)
def test_both_planners_filter_before_rotation(enabled, away, expected):
    issues = [{"number": n, "repo": "r"} for n in (3, 1, 2)]
    issues.append({"repo": "r", "number": 4, "assignees": ["alice"]})
    roles = {"mentor": ["cara", "alice", "bob"]}
    strategy = RoleBasedAssignmentStrategy(
        roles, ["mentor"], [], ooo_github_users=away, respect_ooo_for_issues=enabled
    )
    plans = strategy.plan_issue_assignments(issues, [])
    assert [p.assignee for p in plans] == expected
    combined = plan_github_assignments(
        issues,
        [],
        roles,
        ["mentor"],
        [],
        ooo_github_users=away,
        respect_ooo_for_issues=enabled,
    )
    assert [p.assignee for p in combined] == expected


def test_issue_and_review_filters_share_one_shot_input():
    plans = plan_github_assignments(
        [{"repo": "r", "number": 1}],
        [{"repo": "r", "number": 2, "author": "cara"}],
        {"mentor": ["alice", "bob"]},
        ["mentor"],
        ["mentor"],
        ooo_github_users=iter(["alice"]),
        respect_ooo_for_issues=True,
        workload_aware=True,
    )
    assert [p.assignee for p in plans] == ["bob", "bob"]


@pytest.mark.parametrize(
    "case,expected",
    [
        ("default", ["alice"]),
        ("active", ["bob"]),
        ("expired", ["alice"]),
        ("cleared", ["alice"]),
        ("everyone_away", []),
        ("ooo_lookup_failed", []),
        ("identity_lookup_failed", []),
        ("both_failed", []),
        ("pr_listing_incomplete", ["bob"]),
    ],
)
def test_dry_run_issue_assignment(tmp_path, monkeypatch, case, expected):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    now = datetime.now(UTC)
    until = now + timedelta(days=-1 if case == "expired" else 1)
    storage.set_contributor_ooo("1", "old-login", until, "private reason")
    if case == "cleared":
        storage.clear_contributor_ooo("1")
    if case == "everyone_away":
        storage.set_contributor_ooo("2", "bob", until, "private reason")
    if case in ("ooo_lookup_failed", "both_failed"):
        monkeypatch.setattr(storage, "list_active_ooo_contributors", MagicMock(side_effect=OSError))
    if case in ("identity_lookup_failed", "both_failed"):
        monkeypatch.setattr(
            storage, "list_verified_identity_mappings", MagicMock(side_effect=OSError)
        )

    assignments = AssignmentConfig(issue_assignees=["mentor"], review_roles=["mentor"])
    if case != "default":
        assignments.respect_ooo_for_issues = True
    assignments.workload_aware_review_routing = case in ("pr_listing_incomplete", "both_failed")
    config = BotConfig(
        runtime={
            "mode": "dry-run",
            "data_dir": str(tmp_path),
            "github_adapter": "gh",
            "discord_adapter": "dc",
            "storage_adapter": "db",
        },
        github={"org": "org"},
        discord={"guild_id": "1", "token": "fake"},
        assignments=assignments,
        identity_mappings=[
            {"discord_user_id": "1", "github_user": "alice"},
            {"discord_user_id": "2", "github_user": "bob"},
        ],
    )
    github = MagicMock(sync_incomplete_repos=(), sync_repo_listing_incomplete=False)
    github.list_contributions.return_value = []
    github.list_open_issues.return_value = [{"repo": "r", "number": 1}]
    github.list_open_pull_requests_with_status.return_value = (
        [{"repo": "r", "number": 2, "author": "cara"}],
        case == "pr_listing_incomplete",
    )
    discord = MagicMock()
    discord.list_member_roles.return_value = {"1": ["mentor"], "2": ["mentor"]}
    writer = MagicMock()
    Orchestrator(
        github_reader=github,
        discord_reader=discord,
        github_writer=writer,
        discord_writer=MagicMock(),
        storage=storage,
        config=config,
    ).run_once()
    writer.assign_issue.assert_not_called()
    report = (tmp_path / "reports" / "audit.json").read_text(encoding="utf-8")
    plans = json.loads(report)["github_assignment_plans"]
    assert [p["assignee"] for p in plans if p["target_type"] == "issue"] == expected
    reviews = [p["assignee"] for p in plans if p["target_type"] == "pull_request"]
    assert reviews == ([] if case in ("pr_listing_incomplete", "both_failed") else ["alice"])
    events = [
        e for e in storage.list_audit_events() if e["event_type"] == "issue_planning_suppressed"
    ]
    if case == "both_failed":
        assert events[0]["context"]["reasons"] == ["ooo_lookup_failed", "identity_lookup_failed"]
    elif case.endswith("lookup_failed"):
        assert events[0]["context"]["reasons"] == [case]
    else:
        assert not events
    assert "private reason" not in report + str(events)


def test_assigned_issue_does_not_consume_available_turn():
    issues = [{"repo": "r", "number": n} for n in (1, 2, 3)]
    issues[1]["assignees"] = ["alice"]
    plans = plan_github_assignments(
        issues,
        [],
        {"mentor": ["alice", "bob", "cara"]},
        ["mentor"],
        [],
        ooo_github_users=["alice"],
        respect_ooo_for_issues=True,
    )
    assert [(p.target_number, p.assignee) for p in plans] == [(1, "bob"), (3, "cara")]
