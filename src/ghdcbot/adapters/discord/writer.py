from __future__ import annotations

import logging
from typing import Iterable

import httpx

from ghdcbot.core.models import DiscordRolePlan
from ghdcbot.core.modes import MutationPolicy, mutation_skip_reason


class DiscordPlanWriter:
    """Thin executor for DiscordRolePlan objects.

    This adapter intentionally contains no business logic. It only executes
    precomputed plans when MutationPolicy allows it.
    """

    def __init__(self, token: str, guild_id: str) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._guild_id = guild_id
        self._client = httpx.Client(
            base_url="https://discord.com/api/v10",
            headers={"Authorization": f"Bot {token}"},
            timeout=30.0,
        )
        self._role_cache: dict[str, str] | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "DiscordPlanWriter":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def apply_plans(self, plans: Iterable[DiscordRolePlan], policy: MutationPolicy) -> None:
        seen: set[tuple[str, str, str]] = set()
        for plan in plans:
            skip_reason = mutation_skip_reason(policy, policy.allow_discord_mutations)
            if skip_reason:
                self._log_plan(plan, result=skip_reason)
                continue
            dedupe_key = (plan.discord_user_id, plan.role, plan.action)
            if dedupe_key in seen:
                self._log_plan(plan, result="skipped (duplicate)")
                continue
            seen.add(dedupe_key)
            self._apply_plan(plan)

    def _apply_plan(self, plan: DiscordRolePlan) -> None:
        role_id = self._resolve_role_id(plan.role)
        if role_id is None:
            self._log_plan(plan, result="failed (role not found)")
            return

        path = f"/guilds/{self._guild_id}/members/{plan.discord_user_id}/roles/{role_id}"
        if plan.action == "add":
            method = "PUT"
        elif plan.action == "remove":
            method = "DELETE"
        else:
            self._log_plan(plan, result="failed (unknown action)")
            return
        try:
            response = self._client.request(method, path)
        except httpx.HTTPError as exc:
            self._log_plan(plan, result="failed (network error)", error=str(exc))
            return

        if response.status_code in {401, 403, 404}:
            self._log_plan(plan, result="failed (permission denied)", status=response.status_code)
            return
        if response.status_code >= 300:
            self._log_plan(plan, result="failed (http error)", status=response.status_code)
            return

        self._log_plan(plan, result="applied")

    def _fetch_roles(self) -> dict[str, str] | None:
        """Fetch and cache role name -> ID mapping."""
        if self._role_cache is not None:
            return self._role_cache
        try:
            response = self._client.request("GET", f"/guilds/{self._guild_id}/roles")
        except httpx.HTTPError as exc:
            self._logger.warning(
                "Role lookup failed",
                extra={"guild_id": self._guild_id, "error": str(exc)},
            )
            return None
        if response.status_code != 200:
            self._logger.warning(
                "Role lookup failed",
                extra={"guild_id": self._guild_id, "status": response.status_code},
            )
            return None
        try:
            roles = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            self._logger.warning(
                "Role lookup returned invalid JSON",
                extra={"guild_id": self._guild_id, "error": str(exc)},
            )
            return None
        if not isinstance(roles, list):
            self._logger.warning(
                "Role lookup returned non-list payload",
                extra={"guild_id": self._guild_id, "payload_type": type(roles).__name__},
            )
            return None
        role_map: dict[str, str] = {}
        for role in roles:
            if not isinstance(role, dict):
                continue
            name = role.get("name")
            role_id = role.get("id")
            if isinstance(name, str) and name and isinstance(role_id, str) and role_id:
                role_map[name] = role_id
        self._role_cache = role_map
        return self._role_cache

    def _resolve_role_id(self, role_name: str) -> str | None:
        """Resolve a role name to a role ID (exact match first, then unique case-insensitive)."""
        target = (role_name or "").strip()
        if not target:
            return None
        roles = self._fetch_roles()
        if roles is None:
            return None
        exact_id = roles.get(role_name)
        if exact_id is not None:
            return exact_id
        target_lower = target.lower()
        trimmed_id: str | None = None
        case_matches: list[tuple[str, str]] = []
        for name, role_id in roles.items():
            stripped = name.strip()
            if stripped == target:
                if trimmed_id is None:
                    trimmed_id = role_id
            elif stripped.lower() == target_lower:
                case_matches.append((name, role_id))
        if trimmed_id is not None:
            return trimmed_id
        if len(case_matches) > 1:
            self._logger.warning(
                "Ambiguous case-insensitive role match",
                extra={
                    "guild_id": self._guild_id,
                    "role": role_name,
                    "matches": [name for name, _ in case_matches],
                },
            )
            return None
        if len(case_matches) == 1:
            return case_matches[0][1]
        return None

    def _log_plan(
        self,
        plan: DiscordRolePlan,
        result: str,
        status: int | None = None,
        error: str | None = None,
    ) -> None:
        self._logger.info(
            "Discord role plan execution",
            extra={
                "discord_user_id": plan.discord_user_id,
                "role": plan.role,
                "action": plan.action,
                "reason": plan.reason,
                "result": result,
                "status": status,
                "error": error,
            },
        )


