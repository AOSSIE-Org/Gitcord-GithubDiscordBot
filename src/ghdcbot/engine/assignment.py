from __future__ import annotations

from collections import deque
from typing import Iterable, Sequence

from ghdcbot.core.interfaces import AssignmentStrategy
from ghdcbot.core.models import AssignmentPlan, ReviewPlan, Score
from ghdcbot.engine.planning import (
    _available_issue_candidates,
    _deduplicate_issue_snapshot,
    _select_workload_issue_assignments,
    _select_workload_review_assignments,
)


class RoleBasedAssignmentStrategy(AssignmentStrategy):
    def __init__(
        self,
        role_to_github_users: dict[str, list[str]],
        issue_roles: Sequence[str],
        review_roles: Sequence[str],
        *,
        ooo_github_users: Iterable[str] | None = None,
        workload_aware: bool = False,
        respect_ooo_for_issues: bool = False,
        workload_aware_issue_assignment: bool = False,
        issue_listing_incomplete: bool = False,
    ) -> None:
        self._role_to_github = role_to_github_users
        self._issue_roles = issue_roles
        self._review_roles = review_roles
        self._workload_aware = workload_aware
        self._respect_ooo_for_issues = respect_ooo_for_issues
        self._workload_aware_issue_assignment = workload_aware_issue_assignment
        self._issue_listing_incomplete = issue_listing_incomplete
        self._ooo_lower = {
            u.strip().lower()
            for u in (ooo_github_users or ())
            if isinstance(u, str) and u.strip()
        }

    def _eligible_users(self, roles: Sequence[str]) -> list[str]:
        eligible: list[str] = []
        for role in roles:
            eligible.extend(self._role_to_github.get(role, []))
        # Ensure deterministic ordering
        return sorted(set(eligible))

    def plan_issue_assignments(
        self, issues: Iterable[dict], _scores: Sequence[Score]
    ) -> Sequence[AssignmentPlan]:
        eligible = self._eligible_users(self._issue_roles)
        if self._respect_ooo_for_issues:
            eligible = _available_issue_candidates(eligible, self._ooo_lower)
        if not eligible:
            return []
        if self._workload_aware_issue_assignment:
            issues = _deduplicate_issue_snapshot(issues)
        if self._workload_aware_issue_assignment and not self._issue_listing_incomplete:
            return [
                AssignmentPlan(
                    issue_number=issue["number"],
                    repo=issue["repo"],
                    assignee=assignee,
                    selection_strategy="workload_aware",
                    active_issue_load=prior_load,
                )
                for issue, assignee, prior_load in _select_workload_issue_assignments(
                    issues, eligible
                )
            ]
        queue = deque(eligible)
        plans: list[AssignmentPlan] = []
        for issue in sorted(issues, key=lambda i: (i.get("repo", ""), i.get("number", 0))):
            # Skip issues that already have assignees (don't overwrite existing assignments)
            assignees = issue.get("assignees", [])
            if assignees:
                continue
            assignee = queue[0]
            queue.rotate(-1)
            plans.append(
                AssignmentPlan(
                    issue_number=issue["number"],
                    repo=issue["repo"],
                    assignee=assignee,
                    fallback_reason=(
                        "issue_listing_incomplete"
                        if self._workload_aware_issue_assignment and self._issue_listing_incomplete
                        else None
                    ),
                )
            )
        return plans

    def plan_review_requests(
        self, pull_requests: Iterable[dict], _scores: Sequence[Score]
    ) -> Sequence[ReviewPlan]:
        eligible = self._eligible_users(self._review_roles)
        if not self._workload_aware:
            if not eligible:
                return []
            queue = deque(eligible)
            plans: list[ReviewPlan] = []
            for pr in sorted(pull_requests, key=lambda p: (p.get("repo", ""), p.get("number", 0))):
                reviewer = queue[0]
                queue.rotate(-1)
                plans.append(
                    ReviewPlan(
                        pr_number=pr["number"],
                        repo=pr["repo"],
                        reviewer=reviewer,
                        selection_strategy="round_robin",
                    )
                )
            return plans

        # Workload-aware path: exclude OOO contributors, skip drafts/already-requested PRs,
        # and balance by open-PR requested_reviewers count + assignments planned in this run.
        selections, excluded_ooo_count = _select_workload_review_assignments(
            pull_requests,
            eligible,
            ooo_github_users=self._ooo_lower,
        )
        return [
            ReviewPlan(
                pr_number=pr["number"],
                repo=pr["repo"],
                reviewer=reviewer,
                selection_strategy="workload_aware",
                active_review_load=pre_load,
                excluded_ooo_count=excluded_ooo_count,
            )
            for pr, reviewer, pre_load in selections
        ]
