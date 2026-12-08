from __future__ import annotations

from collections import deque
from typing import Iterable, Sequence

from ghdcbot.core.interfaces import AssignmentStrategy
from ghdcbot.core.models import AssignmentPlan, ReviewPlan, Score
from ghdcbot.engine.planning import (
    _extract_requested_reviewer_logins,
    _select_reviewer_by_load,
    _stable_pr_key,
)


class RoleBasedAssignmentStrategy(AssignmentStrategy):
    def __init__(
        self,
        role_to_github_users: dict[str, list[str]],
        issue_roles: Sequence[str],
        review_roles: Sequence[str],
        *,
        ooo_github_users: Iterable[str] | None = None,
    ) -> None:
        self._role_to_github = role_to_github_users
        self._issue_roles = issue_roles
        self._review_roles = review_roles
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
        if not eligible:
            return []
        queue = deque(eligible)
        plans: list[AssignmentPlan] = []
        for issue in issues:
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
                )
            )
        return plans

    def plan_review_requests(
        self, pull_requests: Iterable[dict], _scores: Sequence[Score]
    ) -> Sequence[ReviewPlan]:
        eligible = self._eligible_users(self._review_roles)
        available = [u for u in eligible if u.strip().lower() not in self._ooo_lower]
        if not available:
            return []
        excluded_ooo_count = len(eligible) - len(available)
        pr_list = list(pull_requests)
        loads: dict[str, int] = {}
        for pr in pr_list:
            for reviewer in _extract_requested_reviewer_logins(pr):
                key = reviewer.lower()
                loads[key] = loads.get(key, 0) + 1
        plans: list[ReviewPlan] = []
        for pr in sorted(pr_list, key=_stable_pr_key):
            if pr.get("draft") or _extract_requested_reviewer_logins(pr):
                continue
            reviewer = _select_reviewer_by_load(available, loads, pr.get("author"))
            if reviewer is None:
                continue
            rev_key = reviewer.strip().lower()
            pre_load = loads.get(rev_key, 0)
            loads[rev_key] = pre_load + 1
            plans.append(
                ReviewPlan(
                    pr_number=pr["number"],
                    repo=pr["repo"],
                    reviewer=reviewer,
                    selection_strategy="workload_aware",
                    active_review_load=pre_load,
                    excluded_ooo_count=excluded_ooo_count,
                )
            )
        return plans
