"""Workload assignment uses fetched issues only; all integration runs are dry-run."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import AssignmentConfig, BotConfig, NotificationConfig
from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy
from ghdcbot.engine.orchestrator import Orchestrator, _to_github_assignment_plans
from ghdcbot.engine.planning import plan_github_assignments


@pytest.fixture(params=["strategy", "helper"])
def plan(request):
    def run(issues, *, candidates=None, **options):
        roles = {"mentor": ["alice", "bob", "cara"] if candidates is None else candidates}
        if request.param == "strategy":
            strategy = RoleBasedAssignmentStrategy(roles, ["mentor"], [], **options)
            return _to_github_assignment_plans(strategy.plan_issue_assignments(issues, []), [])
        return plan_github_assignments(issues, [], roles, ["mentor"], [], **options)

    return run


def test_lowest_load_across_repos_and_incremental_plans(plan):
    issues = [
        {"repo": "a", "number": 1},
        {"repo": "a", "number": 2},
        {"repo": "a", "number": 3},
        {"repo": "z", "number": 1, "assignees": ["alice", "bob", "cara"]},
        {"repo": "z", "number": 2, "assignees": [{"login": "alice"}, {"login": "cara"}]},
        {"repo": "z", "number": 3, "assignees": ["alice"]},
    ]
    before = deepcopy(issues)
    plans = plan(iter(reversed(issues)), workload_aware_issue_assignment=True)
    assert [(p.repo, p.target_number, p.assignee) for p in plans] == [
        ("a", 1, "bob"),
        ("a", 2, "bob"),
        ("a", 3, "cara"),
    ]
    assert [p.source["active_issue_load"] for p in plans] == [1, 2, 2]
    assert all(p.source["selection_strategy"] == "workload_aware" for p in plans)
    assert issues == before


def test_multi_assignee_issue_counts_once_per_normalized_login(plan):
    plans = plan(
        [
            {
                "repo": "r",
                "number": 1,
                "assignees": [{"login": " ALICE "}, "alice", {"login": "BoB"}, "outsider"],
            },
            {"repo": "r", "number": 2},
            {"repo": "r", "number": 3},
        ],
        candidates=["Cara", "bob", "Alice", "alice"],
        workload_aware_issue_assignment=True,
    )
    assert [p.assignee.lower() for p in plans] == ["cara", "alice"]
    assert [p.source["active_issue_load"] for p in plans] == [0, 1]


def test_one_new_issue_per_sync_uses_observed_assignments(plan):
    snapshot = []
    selected = []
    for number in range(1, 7):
        snapshot.append({"repo": "r", "number": number})
        plans = plan(snapshot, workload_aware_issue_assignment=True)
        assert len(plans) == 1
        selected.append(plans[0].assignee)
        snapshot[-1]["assignees"] = [{"login": plans[0].assignee}]
    assert selected == ["alice", "bob", "cara", "alice", "bob", "cara"]


@pytest.mark.parametrize("respect_ooo,expected", [(False, "alice"), (True, "cara")])
def test_ooo_eligibility_is_separate_from_workload(plan, respect_ooo, expected):
    plans = plan(
        [
            {"repo": "r", "number": 1, "assignees": ["bob"]},
            {"repo": "r", "number": 2},
        ],
        ooo_github_users=iter([" ALICE "]),
        respect_ooo_for_issues=respect_ooo,
        workload_aware_issue_assignment=True,
    )
    assert [p.assignee for p in plans] == [expected]


@pytest.mark.parametrize("candidates", [[], ["alice"]])
def test_no_eligible_contributors_leaves_issues_unassigned(plan, candidates):
    assert (
        plan(
            [{"repo": "r", "number": 1}],
            candidates=candidates,
            respect_ooo_for_issues=True,
            ooo_github_users=["alice"],
            workload_aware_issue_assignment=True,
        )
        == []
    )


def test_incomplete_snapshot_falls_back_without_bypassing_ooo(plan):
    plans = plan(
        [
            {"repo": "r", "number": 1},
            {"repo": "r", "number": 2},
            {"repo": "r", "number": 3, "assignees": ["bob"]},
        ],
        ooo_github_users=["alice"],
        respect_ooo_for_issues=True,
        workload_aware_issue_assignment=True,
        issue_listing_incomplete=True,
    )
    assert [p.assignee for p in plans] == ["bob", "cara"]
    for p in plans:
        assert p.source["selection_strategy"] == "round_robin"
        assert p.source["fallback_reason"] == "issue_listing_incomplete"
        assert "active_issue_load" not in p.source


def test_disabled_option_preserves_existing_rotation(plan):
    issues = [
        {"repo": "r", "number": 1},
        {"repo": "r", "number": 2},
        {"repo": "r", "number": 3, "assignees": ["alice"]},
    ]
    assert AssignmentConfig().workload_aware_issue_assignment is False
    default = plan(issues)
    disabled = plan(issues, workload_aware_issue_assignment=False, issue_listing_incomplete=True)
    assert default == disabled
    assert [p.assignee for p in default] == ["alice", "bob"]


def test_issue_workload_does_not_change_review_routing():
    args = (
        [{"repo": "r", "number": 1, "assignees": ["bob"]}, {"repo": "r", "number": 2}],
        [{"repo": "r", "number": 3, "author": "outsider"}],
        {"mentor": ["alice", "bob", "cara"]},
        ["mentor"],
        ["mentor"],
    )
    options = {"respect_ooo_for_issues": True, "workload_aware": True}
    before = plan_github_assignments(*args, ooo_github_users=iter(["alice"]), **options)
    after = plan_github_assignments(
        *args, ooo_github_users=iter(["alice"]), workload_aware_issue_assignment=True, **options
    )
    assert before[-1] == after[-1]
    assert after[0].assignee == "cara"


@pytest.fixture
def sync(tmp_path):
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    now = datetime.now(UTC)
    for did, login in [("1", "alice"), ("2", "bob"), ("3", "cara")]:
        storage.create_identity_claim(did, login, "code", now + timedelta(hours=1))
        storage.mark_identity_verified(did, login)
    storage.set_contributor_ooo("1", "alice", now + timedelta(days=1), "private reason")
    config = BotConfig(
        runtime={
            "mode": "dry-run",
            "data_dir": str(tmp_path),
            "github_adapter": "gh",
            "discord_adapter": "dc",
            "storage_adapter": "db",
        },
        github={"org": "org", "repos": {"mode": "allow", "names": ["r", "other"]}},
        discord={"guild_id": "1", "token": "fake"},
        assignments={
            "issue_assignees": ["mentor"],
            "respect_ooo_for_issues": True,
            "workload_aware_issue_assignment": True,
        },
    )
    github = MagicMock(sync_incomplete_repos=(), sync_repo_listing_incomplete=False)
    github.list_contributions.return_value = []
    issues = [
        {"repo": "other", "number": 1, "assignees": ["bob"]},
        {"repo": "r", "number": 1},
    ]
    github.list_open_issues.return_value = issues
    github.list_open_issues_with_status.return_value = (issues, False, frozenset())
    github.list_open_pull_requests_with_status.return_value = ([], False)
    discord = MagicMock()
    discord.list_member_roles.return_value = {did: ["mentor"] for did in ("1", "2", "3")}
    writer = MagicMock()
    discord_writer = MagicMock()

    def run():
        Orchestrator(
            github_reader=github,
            discord_reader=discord,
            github_writer=writer,
            discord_writer=discord_writer,
            storage=storage,
            config=config,
        ).run_once()
        writer.assign_issue.assert_not_called()
        writer.request_review.assert_not_called()
        discord_writer.add_role.assert_not_called()
        report = (tmp_path / "reports" / "audit.json").read_text(encoding="utf-8")
        events = storage.list_audit_events()
        assert "private reason" not in report + str(events)
        return json.loads(report)["github_assignment_plans"], events

    return run, storage, github, config


def test_sync_reuses_single_snapshot_and_audits_selection(sync):
    run, _, github, _ = sync
    plans, events = run()
    assert [p["assignee"] for p in plans] == ["cara"]
    assert plans[0]["source"]["active_issue_load"] == 0
    github.list_open_issues_with_status.assert_called_once_with()
    github.list_open_issues.assert_not_called()
    event = next(e for e in events if e["event_type"] == "issue_assignment_planning")
    assert event["context"]["selection_strategy"] == "workload_aware"
    assert "fallback_reason" not in event["context"]


@pytest.mark.parametrize("failure", ["incomplete", "missing_method", "invalid_status"])
def test_sync_incomplete_or_unknown_status_falls_back(sync, failure):
    run, _, github, _ = sync
    if failure == "incomplete":
        github.list_open_issues_with_status.return_value = (
            github.list_open_issues.return_value,
            True,
            frozenset({"other"}),
        )
    elif failure == "missing_method":
        del github.list_open_issues_with_status
    else:
        github.list_open_issues_with_status.return_value = MagicMock()
    plans, events = run()
    assert [p["assignee"] for p in plans] == ["bob"]
    assert plans[0]["source"]["fallback_reason"] == "issue_listing_incomplete"
    assert "active_issue_load" not in plans[0]["source"]
    event = next(e for e in events if e["event_type"] == "issue_assignment_planning")
    assert event["context"]["selection_strategy"] == "round_robin"
    assert event["context"]["fallback_reason"] == "issue_listing_incomplete"


@pytest.mark.parametrize("status_incomplete", [False, True])
@pytest.mark.parametrize("failure", ["ooo", "identity"])
def test_availability_failures_suppress_even_the_fallback(
    sync, monkeypatch, failure, status_incomplete
):
    run, storage, github, _ = sync
    github.list_open_issues_with_status.return_value = (
        github.list_open_issues.return_value,
        status_incomplete,
    )
    method = (
        "list_active_ooo_contributors" if failure == "ooo" else "list_verified_identity_mappings"
    )
    monkeypatch.setattr(storage, method, MagicMock(side_effect=OSError("unavailable")))
    plans, events = run()
    assert plans == []
    suppressed = next(e for e in events if e["event_type"] == "issue_planning_suppressed")
    assert suppressed["context"]["reasons"] == [f"{failure}_lookup_failed"]
    assert not any(e["event_type"] == "issue_assignment_planning" for e in events)


@pytest.mark.parametrize("action", ["expire", "clear"])
def test_returning_contributor_is_eligible_with_current_load(sync, action):
    run, storage, _, _ = sync
    if action == "expire":
        storage.set_contributor_ooo("1", "alice", datetime.now(UTC) - timedelta(seconds=1))
    else:
        storage.clear_contributor_ooo("1")
    plans, _ = run()
    assert [p["assignee"] for p in plans] == ["alice"]


def test_sync_disabled_does_not_require_completeness_api(sync):
    run, _, github, config = sync
    config.assignments.workload_aware_issue_assignment = False
    plans, events = run()
    assert [p["assignee"] for p in plans] == ["bob"]
    github.list_open_issues_with_status.assert_not_called()
    github.list_open_issues.assert_called_once_with()
    assert not any(e["event_type"] == "issue_assignment_planning" for e in events)


def test_snapshot_exception_does_not_abort_sync(sync):
    run, _, github, _ = sync
    github.list_open_issues_with_status.side_effect = OSError("unavailable")
    plans, events = run()
    assert plans == []
    assert any(e["event_type"] == "issue_assignment_planning" for e in events)
    github.list_open_issues.assert_not_called()


def test_planning_audit_failure_does_not_abort_sync(sync, monkeypatch):
    run, storage, _, _ = sync
    append = storage.append_audit_event

    def fail_planning_only(event):
        if event["event_type"] == "issue_assignment_planning":
            raise OSError("unavailable")
        return append(event)

    monkeypatch.setattr(storage, "append_audit_event", fail_planning_only)
    plans, _ = run()
    assert [p["assignee"] for p in plans] == ["cara"]


@pytest.mark.parametrize("incomplete", [False, True])
def test_duplicate_issue_identity_and_assignees_are_merged_before_ooo_filter(plan, incomplete):
    issues = [
        {"repo": "r", "number": 7},
        {"repo": " R ", "number": 7, "assignees": [{"login": "ALICE"}]},
        {"repo": "r", "number": 8},
        {"repo": "R", "number": 8},
        {"repo": "other", "number": 7},
    ]
    original = deepcopy(issues)
    plans = plan(
        iter(issues),
        respect_ooo_for_issues=True,
        ooo_github_users=["alice"],
        workload_aware_issue_assignment=True,
        issue_listing_incomplete=incomplete,
    )
    assert [(p.repo.lower(), p.target_number, p.assignee) for p in plans] == [
        ("other", 7, "bob"),
        ("r", 8, "cara"),
    ]
    assert issues == original


def test_discovery_exception_keeps_open_issue_tracked(sync):
    run, storage, github, config = sync
    config.discord.notifications = NotificationConfig(issue_inactivity_reminders=True)
    storage.track_issue_assignment("r", 7, "bob", datetime.now(UTC))
    with GitHubRestAdapter(org="org", token="fake", api_base="https://api.github.com") as adapter:
        adapter._list_repos_with_status = MagicMock(
            return_value=([{"name": "r", "owner": {"login": "org"}}], False)
        )
        adapter._request = MagicMock(
            return_value=httpx.Response(200, json=[{"number": 7, "assignees": [{"login": "bob"}]}])
        )
        # Prime the same adapter with a successful scan, then fail discovery on the next sync.
        assert adapter.list_open_issues_with_status()[1] is False
        assert adapter.get_successful_issue_listing_repos() == {"r"}
        adapter._list_repos_with_status.side_effect = RuntimeError("offline")
        github.list_open_issues_with_status.side_effect = adapter.list_open_issues_with_status
        github.get_successful_issue_listing_repos.side_effect = (
            adapter.get_successful_issue_listing_repos
        )
        github.get_failed_issue_listing_repos.side_effect = adapter.get_failed_issue_listing_repos
        github.list_org_repo_names.return_value = ["r"]
        github.get_issue.return_value = {"number": 7, "state": "open"}
        run()
        assert storage.get_issue_inactivity_record("r", 7, "bob")["status"] == "assigned"
        github.get_issue.assert_called_once_with("org", "r", 7)
        assert adapter.get_successful_issue_listing_repos() == set()


@pytest.mark.parametrize("issue_state", ["open", "closed", None, "error"])
def test_failed_snapshot_cannot_use_stale_reader_success(sync, issue_state):
    run, storage, github, config = sync
    config.discord.notifications = NotificationConfig(issue_inactivity_reminders=True)
    storage.track_issue_assignment("r", 7, "bob", datetime.now(UTC))
    github.list_open_issues_with_status.side_effect = RuntimeError("offline")
    github.list_org_repo_names.return_value = ["r"]
    github.get_successful_issue_listing_repos.return_value = {"r"}
    github.get_failed_issue_listing_repos.return_value = set()
    if issue_state == "error":
        github.get_issue.side_effect = RuntimeError("offline")
    else:
        github.get_issue.return_value = {"state": issue_state} if issue_state else None
    run()
    expected = "resolved" if issue_state == "closed" else "assigned"
    assert storage.get_issue_inactivity_record("r", 7, "bob")["status"] == expected
    github.get_issue.assert_called_once_with("org", "r", 7)
