from __future__ import annotations

from collections import deque
from typing import Callable, Iterable, Sequence

from ghdcbot.core.interfaces import AssignmentStrategy
from ghdcbot.core.models import AssignmentPlan, ReviewPlan, Score
from ghdcbot.engine.metrics import same_github_user
from ghdcbot.engine.planning import (
    _select_workload_review_assignments,
)


def needs_reviewer(
    pr: dict,
    get_reviews: Callable[[str, str, int], list | None] | None,
    owner: str,
) -> bool:
    """Return True only if the PR is known to have no reviewer and no review.

    Fails closed: without a complete review history the PR is left alone.
    Pending reviews, bot reviews and the author's own reviews do not count.
    """
    requested = [
        login for login in pr.get("requested_reviewers") or [] if not login.endswith("[bot]")
    ]
    if requested or pr.get("requested_teams") or pr.get("has_requested_teams"):
        return False
    if get_reviews is None:
        return False
    reviews = get_reviews(owner, pr["repo"], pr["number"])
    if reviews is None or getattr(reviews, "incomplete", False):
        return False
    author = (pr.get("author") or "").lower()
    return not any(_is_review_by_other_person(review, author) for review in reviews)


def _is_review_by_other_person(review: dict, author_lower: str) -> bool:
    if (review.get("state") or "").upper() == "PENDING":
        return False
    user = review.get("user") or {}
    login = (user.get("login") or "").lower()
    is_bot = user.get("type") == "Bot" or login.endswith("[bot]")
    return bool(login) and login != author_lower and not is_bot


class RoleBasedAssignmentStrategy(AssignmentStrategy):
    def __init__(
        self,
        role_to_github_users: dict[str, list[str]],
        issue_roles: Sequence[str],
        review_roles: Sequence[str],
        *,
        ooo_github_users: Iterable[str] | None = None,
        workload_aware: bool = False,
    ) -> None:
        self._role_to_github = role_to_github_users
        self._issue_roles = issue_roles
        self._review_roles = review_roles
        self._workload_aware = workload_aware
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
                )
            )
        return plans

    def plan_review_requests(
        self,
        pull_requests: Iterable[dict],
        _scores: Sequence[Score],
        *,
        still_needed: Callable[[dict], bool] | None = None,
    ) -> Sequence[ReviewPlan]:
        eligible = self._eligible_users(self._review_roles)
        if not self._workload_aware:
            if not eligible:
                return []
            queue = deque(eligible)
            plans: list[ReviewPlan] = []
            for pr in sorted(pull_requests, key=lambda p: (p.get("repo", ""), p.get("number", 0))):
                author = pr.get("author")
                reviewer = next((u for u in queue if not same_github_user(u, author)), None)
                if reviewer is None or (still_needed is not None and not still_needed(pr)):
                    continue
                # Only the chosen reviewer moves to the back of the queue.
                queue.remove(reviewer)
                queue.append(reviewer)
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
            still_needed=still_needed,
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
