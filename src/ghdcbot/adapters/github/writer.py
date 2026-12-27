from __future__ import annotations

import logging
from collections.abc import Callable, Iterable

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client
from ghdcbot.core.models import GitHubAssignmentPlan
from ghdcbot.core.modes import MutationPolicy, mutation_skip_reason
from ghdcbot.core.validation import normalize_github_path_segment
from ghdcbot.engine.metrics import same_github_user


class GitHubPlanWriter:
    """Thin executor for GitHubAssignmentPlan objects.

    This adapter only executes precomputed plans when MutationPolicy allows it.
    """

    def __init__(self, token: str | Callable[[], str], org: str, api_base: str) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._token = token
        self._org = org
        self._client = build_github_httpx_client(token, api_base=api_base, timeout=30.0)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GitHubPlanWriter":
        return self

    def __exit__(self, exc_type: object, exc_val: object, tb: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def apply_plans(self, plans: Iterable[GitHubAssignmentPlan], policy: MutationPolicy) -> None:
        seen: set[tuple] = set()
        for plan in plans:
            skip_reason = mutation_skip_reason(policy, policy.allow_github_mutations)
            if skip_reason:
                self._log_plan(plan, result=skip_reason)
                continue
            # GitHub logins are case-insensitive.
            dedupe_key = (
                plan.repo,
                plan.target_type,
                plan.target_number,
                plan.action,
                plan.assignee.lower(),
            )
            if dedupe_key in seen:
                self._log_plan(plan, result="skipped (duplicate)")
                continue
            author = plan.source.get("author")
            if plan.action == "request_review" and same_github_user(plan.assignee, author):
                self._log_plan(plan, result="skipped (author)")
                continue
            seen.add(dedupe_key)
            self._apply_plan(plan)

    def _apply_plan(self, plan: GitHubAssignmentPlan) -> None:
        owner = normalize_github_path_segment(self._org)
        repo = normalize_github_path_segment(plan.repo)
        if owner is None or repo is None:
            self._log_plan(plan, result="failed (invalid repo)")
            return
        if plan.action == "assign":
            path = f"/repos/{owner}/{repo}/issues/{plan.target_number}/assignees"
            payload = {"assignees": [plan.assignee]}
            response_key = "assignees"
        elif plan.action == "request_review":
            path = f"/repos/{owner}/{repo}/pulls/{plan.target_number}/requested_reviewers"
            payload = {"reviewers": [plan.assignee]}
            response_key = "requested_reviewers"
        else:
            self._log_plan(plan, result="failed (unknown action)")
            return

        try:
            response = self._client.post(path, json=payload)
        except httpx.HTTPError as exc:
            self._log_plan(plan, result="failed (network error)", error=str(exc))
            return

        if response.status_code in {401, 403, 404}:
            self._log_plan(plan, result="failed (permission denied)", status=response.status_code)
            return
        if response.status_code >= 300:
            self._log_plan(plan, result="failed (http error)", status=response.status_code)
            return

        try:
            response_data = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            self._log_plan(
                plan,
                result="failed (unverified response)",
                status=response.status_code,
                error=str(exc),
            )
            return

        if not isinstance(response_data, dict) or response_key not in response_data:
            self._log_plan(
                plan,
                result="failed (unverified response)",
                status=response.status_code,
                error=f"missing '{response_key}' field",
            )
            return

        actual_entries = response_data[response_key]
        if not isinstance(actual_entries, list):
            self._log_plan(
                plan,
                result="failed (unverified response)",
                status=response.status_code,
                error=f"'{response_key}' field is not a list",
            )
            return

        returned_logins: list[str] = []
        for entry in actual_entries:
            login = entry.get("login") if isinstance(entry, dict) else None
            if not isinstance(login, str) or not login.strip():
                self._log_plan(
                    plan,
                    result="failed (unverified response)",
                    status=response.status_code,
                    error=f"invalid entry in '{response_key}'",
                )
                return
            returned_logins.append(login.lower())

        if plan.assignee.strip().lower() not in returned_logins:
            self._log_plan(
                plan,
                result="failed (ignored by github)",
                status=response.status_code,
            )
            return

        self._log_plan(plan, result="applied")

    def _log_plan(
        self,
        plan: GitHubAssignmentPlan,
        result: str,
        status: int | None = None,
        error: str | None = None,
    ) -> None:
        self._logger.info(
            "GitHub assignment plan execution",
            extra={
                "repo": plan.repo,
                "target_type": plan.target_type,
                "target_number": plan.target_number,
                "assignee": plan.assignee,
                "action": plan.action,
                "reason": plan.reason,
                "result": result,
                "status": status,
                "error": error,
            },
        )


