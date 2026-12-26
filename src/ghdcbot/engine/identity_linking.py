from __future__ import annotations

import logging
import re
import secrets
import string
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ghdcbot.adapters.github.identity import (
    ERROR_RATE_LIMITED,
    ERROR_UNAVAILABLE,
    ERROR_USER_NOT_FOUND,
    GitHubIdentityReader,
    VerificationMatch,
)
from ghdcbot.adapters.storage.sqlite import SqliteStorage

# Letters, digits and hyphens only. Hyphen placement is deliberately not checked:
# some older GitHub accounts have leading, trailing or doubled hyphens.
_GITHUB_LOGIN_RE = re.compile(r"[A-Za-z0-9-]{1,39}")


@dataclass(frozen=True)
class LinkClaim:
    discord_user_id: str
    github_user: str
    verification_code: str
    expires_at: datetime


class IdentityLinkService:
    """Phase-1 identity linking via verification code (no OAuth, no server)."""

    def __init__(
        self,
        storage: SqliteStorage,
        github_identity: GitHubIdentityReader,
        *,
        ttl_minutes: int = 10,
    ) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._storage = storage
        self._github = github_identity
        self._ttl = timedelta(minutes=ttl_minutes)

    def create_claim(self, discord_user_id: str, github_user: str, *, max_age_days: int | None = None) -> LinkClaim:
        github_user = normalize_github_login(github_user)
        code = _generate_verification_code()
        expires_at = datetime.now(timezone.utc) + self._ttl
        # Ensure schema exists for identity_links before writing.
        try:
            self._storage.init_schema()
        except Exception as e:  # noqa: BLE001
            # init_schema is idempotent; failures will surface on insert if schema is missing.
            self._logger.debug("init_schema call failed (will retry on insert)", extra={"error": str(e)})
        self._storage.create_identity_claim(
            discord_user_id=discord_user_id,
            github_user=github_user,
            verification_code=code,
            expires_at=expires_at,
            max_age_days=max_age_days,
        )
        append_audit = getattr(self._storage, "append_audit_event", None)
        if callable(append_audit):
            append_audit({
                "actor_type": "discord_user",
                "actor_id": discord_user_id,
                "event_type": "identity_claim_created",
                "context": {"github_user": github_user, "expires_at": expires_at.isoformat()},
            })
        self._logger.info(
            "Created identity claim",
            extra={
                "discord_user_id": discord_user_id,
                "github_user": github_user,
                "expires_at": expires_at.isoformat(),
            },
        )
        return LinkClaim(
            discord_user_id=discord_user_id,
            github_user=github_user,
            verification_code=code,
            expires_at=expires_at,
        )

    def verify_claim(self, discord_user_id: str, github_user: str) -> tuple[bool, str | None]:
        """Check a pending claim against GitHub.

        Returns ``(True, location)`` on success (``"already-verified"`` if nothing was left to do),
        ``(False, "expired")`` for an expired claim, ``(False, ERROR_*)`` when GitHub could not be
        checked, and ``(False, None)`` when the code is genuinely absent.
        Raises ValueError when there is no valid claim.
        """
        github_user = normalize_github_login(github_user)
        row = self._storage.get_identity_link(discord_user_id, github_user)
        if not row:
            raise ValueError("No identity claim found for this Discord user and GitHub user")
        if int(row.get("verified") or 0) == 1:
            return True, "already-verified"

        code = row.get("verification_code")
        expires_at_raw = row.get("expires_at")
        if not code or not expires_at_raw:
            raise ValueError("Identity claim is missing verification_code or expires_at")

        expires_at = datetime.fromisoformat(expires_at_raw)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        expires_at = expires_at.astimezone(timezone.utc)

        now = datetime.now(timezone.utc)
        if expires_at <= now:
            append_audit = getattr(self._storage, "append_audit_event", None)
            if callable(append_audit):
                append_audit({
                    "actor_type": "discord_user",
                    "actor_id": discord_user_id,
                    "event_type": "identity_verification_expired",
                    "context": {"github_user": github_user},
                })
            self._logger.info(
                "Identity claim expired",
                extra={"discord_user_id": discord_user_id, "github_user": github_user},
            )
            return False, "expired"

        match: VerificationMatch = self._github.search_verification_code(github_user, code)
        if not match.found and match.error:
            append_audit = getattr(self._storage, "append_audit_event", None)
            if callable(append_audit):
                append_audit({
                    "actor_type": "discord_user",
                    "actor_id": discord_user_id,
                    "event_type": "identity_verification_error",
                    "context": {"github_user": github_user, "reason": match.error},
                })
            self._logger.warning(
                "Identity verification could not be completed",
                extra={
                    "discord_user_id": discord_user_id,
                    "github_user": github_user,
                    "reason": match.error,
                },
            )
            return False, match.error
        if not match.found:
            append_audit = getattr(self._storage, "append_audit_event", None)
            if callable(append_audit):
                append_audit({
                    "actor_type": "discord_user",
                    "actor_id": discord_user_id,
                    "event_type": "identity_verification_not_found",
                    "context": {"github_user": github_user},
                })
            self._logger.info(
                "Identity verification not found yet",
                extra={"discord_user_id": discord_user_id, "github_user": github_user},
            )
            return False, None

        self._storage.mark_identity_verified(discord_user_id, github_user)
        append_audit = getattr(self._storage, "append_audit_event", None)
        if callable(append_audit):
            append_audit({
                "actor_type": "discord_user",
                "actor_id": discord_user_id,
                "event_type": "identity_verified",
                "context": {"github_user": github_user, "location": match.location},
            })
        self._logger.info(
            "Identity verified",
            extra={
                "discord_user_id": discord_user_id,
                "github_user": github_user,
                "location": match.location,
            },
        )
        return True, match.location

    def unlink(self, discord_user_id: str, cooldown_hours: int = 24) -> None:
        """Unlink the verified identity for this Discord user. Cooldown enforced.
        Raises ValueError if no verified link or inside cooldown. Emits identity_unlinked audit event.
        """
        unlinker = getattr(self._storage, "unlink_identity", None)
        if not callable(unlinker):
            raise ValueError("Storage does not support unlink")
        info = unlinker(discord_user_id, cooldown_hours)
        if info is None:
            raise ValueError("No verified identity link found for this Discord user.")
        append_audit = getattr(self._storage, "append_audit_event", None)
        if callable(append_audit):
            append_audit({
                "actor_type": "discord_user",
                "actor_id": discord_user_id,
                "event_type": "identity_unlinked",
                "context": {
                    "github_user": info["github_user"],
                    "verified_at": info["verified_at"],
                    "unlinked_at": info["unlinked_at"],
                },
            })
        self._logger.info(
            "Identity unlinked",
            extra={
                "discord_user_id": discord_user_id,
                "github_user": info["github_user"],
                "unlinked_at": info["unlinked_at"],
            },
        )


def verification_error_message(
    reason: str | None,
    github_user: str,
    *,
    link_cmd: str = "/link",
    verify_cmd: str = "/verify-link",
) -> str | None:
    """Return user-facing text for a ``(False, reason)`` result, or None for other reasons."""
    if reason == ERROR_USER_NOT_FOUND:
        return (
            f"GitHub user {github_user} was not found. Check the spelling, then run "
            f"{link_cmd} again with the correct username."
        )
    if reason == ERROR_RATE_LIMITED:
        return (
            "GitHub is rate-limiting verification checks right now. Wait a few minutes, "
            f"then run {verify_cmd} again."
        )
    if reason == ERROR_UNAVAILABLE:
        return (
            f"Could not reach GitHub to check your code. Try {verify_cmd} again in a few minutes."
        )
    return None


def normalize_github_login(github_user: str) -> str:
    """Return a GitHub login safe to use in API paths, or raise ValueError.

    Strips surrounding whitespace and one leading ``@``. Anything other than
    1-39 letters, digits and hyphens is rejected, so input such as
    ``victim/../attacker`` cannot redirect ``/users/{login}`` to another account.
    """
    login = (github_user or "").strip().removeprefix("@")
    if not _GITHUB_LOGIN_RE.fullmatch(login):
        raise ValueError(
            "Invalid GitHub username. Use 1-39 letters, numbers or hyphens (e.g. octocat)."
        )
    return login


def _generate_verification_code(length: int = 10) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))
