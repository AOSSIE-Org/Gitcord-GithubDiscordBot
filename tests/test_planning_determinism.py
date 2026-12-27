from ghdcbot.config.models import IdentityMapping, RoleMappingConfig
from ghdcbot.core.models import Score
from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy
from ghdcbot.engine.planning import plan_discord_roles, plan_github_assignments


def test_discord_role_plans_deterministic_ordering() -> None:
    member_roles = {"2": ["Contributor"], "1": []}
    identity_mappings = [
        IdentityMapping(github_user="bob", discord_user_id="2"),
        IdentityMapping(github_user="alice", discord_user_id="1"),
    ]
    scores = [
        Score(github_user="alice", period_start=_dt(0), period_end=_dt(1), points=15),
        Score(github_user="bob", period_start=_dt(0), period_end=_dt(1), points=5),
    ]
    role_mappings = [RoleMappingConfig(discord_role="Contributor", min_score=10)]

    first = plan_discord_roles(member_roles, scores, identity_mappings, role_mappings)
    second = plan_discord_roles(member_roles, scores, identity_mappings, role_mappings)

    assert first == second
    assert [plan.discord_user_id for plan in first] == ["1", "2"]


def test_github_assignment_plans_deterministic_ordering() -> None:
    issues = [{"repo": "b", "number": 2}, {"repo": "a", "number": 1}]
    prs = [
        {"repo": "b", "number": 5, "author": "alice"},
        {"repo": "a", "number": 3, "author": "bob"},
    ]
    role_to_github = {"Contributor": ["bob", "alice"]}

    first = plan_github_assignments(
        issues,
        prs,
        role_to_github_users=role_to_github,
        issue_roles=["Contributor"],
        review_roles=["Contributor"],
    )
    second = plan_github_assignments(
        issues,
        prs,
        role_to_github_users=role_to_github,
        issue_roles=["Contributor"],
        review_roles=["Contributor"],
    )

    assert first == second
    assert [plan.repo for plan in first[:2]] == ["a", "b"]


def test_role_based_strategy_issue_assignments_deterministic() -> None:
    strategy = RoleBasedAssignmentStrategy(
        role_to_github_users={"Contributor": ["bob", "alice"]},
        issue_roles=["Contributor"],
        review_roles=["Contributor"],
    )

    plan_a = strategy.plan_issue_assignments(
        [
            {"repo": "a", "number": 10, "assignees": []},
            {"repo": "a", "number": 9, "assignees": []},
            {"repo": "a", "number": 8, "assignees": []},
        ],
        [],
    )
    plan_b = strategy.plan_issue_assignments(
        [
            {"repo": "a", "number": 8, "assignees": []},
            {"repo": "a", "number": 10, "assignees": []},
            {"repo": "a", "number": 9, "assignees": []},
        ],
        [],
    )
    assert plan_a == plan_b
    assert [(p.repo, p.issue_number, p.assignee) for p in plan_a] == [
        ("a", 8, "alice"),
        ("a", 9, "bob"),
        ("a", 10, "alice"),
    ]

    # Adding a newer issue must not shift assignees for existing issues.
    plan_with_new = strategy.plan_issue_assignments(
        [
            {"repo": "a", "number": 11, "assignees": []},
            {"repo": "a", "number": 10, "assignees": []},
            {"repo": "a", "number": 9, "assignees": []},
            {"repo": "a", "number": 8, "assignees": []},
        ],
        [],
    )
    by_number_before = {p.issue_number: p.assignee for p in plan_a}
    by_number_after = {p.issue_number: p.assignee for p in plan_with_new}
    for number, assignee in by_number_before.items():
        assert by_number_after[number] == assignee
    assert by_number_after[11] == "bob"


def test_role_based_strategy_review_requests_deterministic() -> None:
    strategy = RoleBasedAssignmentStrategy(
        role_to_github_users={"Contributor": ["bob", "alice"]},
        issue_roles=["Contributor"],
        review_roles=["Contributor"],
    )

    plan_a = strategy.plan_review_requests(
        [
            {"repo": "b", "number": 5},
            {"repo": "a", "number": 10},
            {"repo": "a", "number": 8},
        ],
        [],
    )
    plan_b = strategy.plan_review_requests(
        [
            {"repo": "a", "number": 8},
            {"repo": "b", "number": 5},
            {"repo": "a", "number": 10},
        ],
        [],
    )
    assert plan_a == plan_b
    assert [(p.repo, p.pr_number, p.reviewer) for p in plan_a] == [
        ("a", 8, "alice"),
        ("a", 10, "bob"),
        ("b", 5, "alice"),
    ]

    # Global (repo, number) ordering stays stable within the same repo and is
    # independent of input order; adding a/11 before b/5 shifts b/5 under the
    # shared round-robin queue (matching engine.planning._stable_pr_key).
    plan_with_new = strategy.plan_review_requests(
        [
            {"repo": "a", "number": 11},
            {"repo": "b", "number": 5},
            {"repo": "a", "number": 10},
            {"repo": "a", "number": 8},
        ],
        [],
    )
    assert [(p.repo, p.pr_number, p.reviewer) for p in plan_with_new] == [
        ("a", 8, "alice"),
        ("a", 10, "bob"),
        ("a", 11, "alice"),
        ("b", 5, "bob"),
    ]


def test_role_based_strategy_skips_assigned_issues_after_sorting() -> None:
    strategy = RoleBasedAssignmentStrategy(
        role_to_github_users={"Contributor": ["bob", "alice"]},
        issue_roles=["Contributor"],
        review_roles=["Contributor"],
    )

    plans = strategy.plan_issue_assignments(
        [
            {"repo": "a", "number": 10, "assignees": []},
            {"repo": "a", "number": 9, "assignees": ["carol"]},
            {"repo": "a", "number": 8, "assignees": []},
        ],
        [],
    )
    assert [(p.repo, p.issue_number, p.assignee) for p in plans] == [
        ("a", 8, "alice"),
        ("a", 10, "bob"),
    ]


def _dt(days: int):
    from datetime import datetime, timedelta, timezone

    return datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=days)
