from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

_MAX_RATE_LIMIT_RETRIES = 3
_DEFAULT_RETRY_AFTER_SECONDS = 1.0
_MAX_RETRY_AFTER_SECONDS = 10.0
# 5xx responses carry no retry_after, so wait 1s, 2s, 4s (capped at the value
# above) before each retry, with the same retry limit as for 429.
_SERVER_ERROR_BACKOFF_SECONDS = 1.0


@dataclass(frozen=True)
class DiscordRateLimit:
    remaining: int | None
    reset_at: datetime | None


class DiscordApiAdapter:
    def __init__(self, token: str, guild_id: str) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._guild_id = guild_id
        self._client = httpx.Client(
            base_url="https://discord.com/api/v10",
            headers={"Authorization": f"Bot {token}"},
            timeout=30.0,
        )
        # Messages that failed for a reason that can pass: outage, rate limit or server error.
        self.temporary_send_failures = 0

    def _note_send_result(self, response: httpx.Response | None) -> None:
        """Count a failed send worth trying again; a closed DM or missing channel is not."""
        # _request() returns None for a connection error or a rate limit that did not clear.
        if response is None or response.status_code >= 500:
            self.temporary_send_failures += 1

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "DiscordApiAdapter":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def list_member_roles(self) -> dict[str, list[str]] | None:
        """Return mapping of Discord user ID to role names.

        Returns None when the Discord API is unavailable (rate limit, network
        error, or permission denied).  Callers must check for None before
        using the result for mutation decisions.
        """
        roles, roles_ok = self._list_roles()
        members, members_ok = self._list_members()
        self._log_capabilities(roles_ok=roles_ok, members_ok=members_ok)

        if not roles_ok:
            self._logger.warning(
                "Role listing unavailable; member roles data cannot be determined",
                extra={"guild_id": self._guild_id},
            )
            return None
        if not members_ok:
            self._logger.warning(
                "Member listing unavailable; member roles data cannot be determined",
                extra={"guild_id": self._guild_id},
            )
            return None

        role_lookup = {role["id"]: role["name"] for role in roles}
        member_roles: dict[str, list[str]] = {}
        missing_role_ids: set[str] = set()
        for member in members:
            role_names = [role_lookup.get(role_id, "") for role_id in member["roles"]]
            missing_role_ids.update(
                role_id for role_id in member["roles"] if role_id not in role_lookup
            )
            member_roles[member["user"]["id"]] = sorted(
                [name for name in role_names if name]
            )

        self._logger.info(
            "Loaded Discord member roles",
            extra={
                "guild_id": self._guild_id,
                "members": len(member_roles),
                "roles": len(roles),
            },
        )
        if missing_role_ids:
            self._logger.debug(
                "Member roles missing role definitions",
                extra={"missing_role_ids": sorted(missing_role_ids)},
            )
        return member_roles

    def list_roles_for_member(self, discord_user_id: str) -> list[str]:
        """Return role names for a single guild member.

        Fetches only the target member (one API call) instead of paginating the
        whole guild, so it is cheap enough to call from a slash command.
        Returns an empty list when roles or the member cannot be read.
        """
        roles, roles_ok = self._list_roles()
        if not roles_ok:
            return []
        role_lookup = {role["id"]: role["name"] for role in roles}
        response = self._request(
            "GET", f"/guilds/{self._guild_id}/members/{discord_user_id}"
        )
        if response is None or response.status_code != 200:
            self._logger.warning(
                "Unable to fetch guild member roles",
                extra={"guild_id": self._guild_id, "user_id": discord_user_id},
            )
            return []
        member = response.json()
        role_names = [role_lookup.get(role_id, "") for role_id in member.get("roles", [])]
        return sorted([name for name in role_names if name])

    def list_members(self) -> list[dict]:
        """Return member objects with user ID, username, and role IDs."""
        members, _ = self._list_members()
        return members

    def list_roles(self) -> list[dict]:
        """Return role objects with ID and name."""
        roles, _ = self._list_roles()
        return roles

    def add_role(self, discord_user_id: str, role_name: str) -> bool:
        """Assign a role to a guild member. Returns True on success, False on failure."""
        role_id = self._resolve_role_id(role_name)
        if role_id is None:
            roles, ok = self._list_roles()
            role_names = [r.get("name") for r in roles if r.get("name")] if ok else []
            self._logger.warning(
                "Discord role not found; cannot add (check name and hierarchy)",
                extra={
                    "user_id": discord_user_id,
                    "role_requested": role_name,
                    "guild_role_names": role_names[:30],
                },
            )
            return False
        path = f"/guilds/{self._guild_id}/members/{discord_user_id}/roles/{role_id}"
        response = self._request("PUT", path, return_permission_response=True)
        if response is None:
            return False
        if response.status_code in (200, 204):
            self._logger.info(
                "Discord role added",
                extra={"user_id": discord_user_id, "role": role_name},
            )
            return True
        try:
            body = response.text[:500] if response.text else ""
        except Exception:
            body = ""
        self._logger.warning(
            "Discord add role failed (check bot role is above target role and has Manage Roles)",
            extra={
                "user_id": discord_user_id,
                "role": role_name,
                "status_code": response.status_code,
                "response": body,
            },
        )
        return False

    def remove_role(self, discord_user_id: str, role_name: str) -> None:
        """Remove a role from a guild member. Calls Discord API unless request fails."""
        role_id = self._resolve_role_id(role_name)
        if role_id is None:
            self._logger.warning(
                "Discord role not found; cannot remove",
                extra={"user_id": discord_user_id, "role": role_name},
            )
            return
        path = f"/guilds/{self._guild_id}/members/{discord_user_id}/roles/{role_id}"
        response = self._request("DELETE", path, return_permission_response=True)
        if response is None:
            return
        if response.status_code in (200, 204):
            self._logger.info(
                "Discord role removed",
                extra={"user_id": discord_user_id, "role": role_name},
            )
        else:
            self._logger.warning(
                "Discord remove role failed",
                extra={
                    "user_id": discord_user_id,
                    "role": role_name,
                    "status_code": response.status_code,
                },
            )

    def send_message(self, channel_id: str, content: str) -> bool:
        """Post a read-only message to a channel. Content truncated to 2000 chars. Returns True on success."""
        return self.create_message(channel_id, content) is not None

    def create_message(
        self,
        channel_id: str,
        content: str,
        *,
        embeds: list[dict] | None = None,
    ) -> str | None:
        """Post a channel message and return its Discord message ID (or None on failure).

        Empty content with no embeds is a no-op success that returns an empty string
        sentinel so callers can distinguish \"nothing to send\" from a failed send (None).

        ``SUPPRESS_EMBEDS`` is only set for plain-text posts so GitHub link previews are
        hidden. It must not be set when custom embeds are included — Discord would hide
        those embeds too and leave an empty-looking message.
        """
        embed_list = list(embeds or [])
        if not content and not embed_list:
            return ""
        text = (content or "")[:2000]
        payload: dict = {}
        if text:
            payload["content"] = text
        if embed_list:
            payload["embeds"] = embed_list[:10]
        else:
            payload["flags"] = 4  # SUPPRESS_EMBEDS — link previews only
        payload["allowed_mentions"] = {"parse": ["users"]}
        response = self._request(
            "POST",
            f"/channels/{channel_id}/messages",
            json_body=payload,
            return_permission_response=True,
            retry_5xx=False,
        )
        self._note_send_result(response)
        if response is None:
            return None
        if response.status_code not in (200, 201):
            self._logger.warning(
                "Discord send_message failed",
                extra={"channel_id": channel_id, "status_code": response.status_code},
            )
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        message_id = data.get("id")
        if not message_id:
            return None
        return str(message_id)

    def edit_message(
        self,
        channel_id: str,
        message_id: str,
        content: str,
        *,
        embeds: list[dict] | None = None,
    ) -> bool:
        """Edit an existing channel message. Returns True on success.

        When ``embeds`` is provided (including an empty list), the message embeds are
        replaced. Pass ``embeds=[]`` to clear embeds after converting to plain text.

        Never pairs custom embeds with ``SUPPRESS_EMBEDS`` (that flag hides them).
        """
        if not channel_id or not message_id:
            return False
        text = (content or "")[:2000]
        payload: dict = {
            "content": text,
            "allowed_mentions": {"parse": ["users"]},
        }
        if embeds is not None:
            payload["embeds"] = list(embeds)[:10]
            # Explicitly clear suppress-embeds if a prior edit set it.
            payload["flags"] = 0
        else:
            payload["flags"] = 4
        response = self._request(
            "PATCH",
            f"/channels/{channel_id}/messages/{message_id}",
            json_body=payload,
            return_permission_response=True,
        )
        self._note_send_result(response)
        if response is None:
            return False
        if response.status_code not in (200, 201):
            self._logger.warning(
                "Discord edit_message failed",
                extra={
                    "channel_id": channel_id,
                    "message_id": message_id,
                    "status_code": response.status_code,
                },
            )
            return False
        return True

    def send_dm(self, discord_user_id: str, content: str) -> bool:
        """Send a direct message to a user. Returns True on success, False on failure.
        
        Creates a DM channel if needed. Handles privacy settings gracefully.
        """
        if not content:
            return True
        text = content[:2000]
        # Create or get DM channel
        response = self._request(
            "POST",
            "/users/@me/channels",
            json_body={"recipient_id": discord_user_id},
            return_permission_response=True,
        )
        self._note_send_result(response)
        if response is None:
            return False
        if response.status_code not in (200, 201):
            self._logger.warning(
                "Discord DM channel creation failed",
                extra={"user_id": discord_user_id, "status_code": response.status_code},
            )
            return False
        try:
            channel_data = response.json()
        except ValueError:
            self._logger.warning(
                "Discord DM channel creation returned invalid JSON",
                extra={"user_id": discord_user_id},
            )
            return False
        if not isinstance(channel_data, dict):
            self._logger.warning(
                "Discord DM channel creation returned unexpected payload",
                extra={"user_id": discord_user_id},
            )
            return False
        channel_id = channel_data.get("id")
        if not channel_id:
            self._logger.warning(
                "Discord DM channel creation returned no channel ID",
                extra={"user_id": discord_user_id},
            )
            return False

        # Send message to DM channel
        msg_response = self._request(
            "POST",
            f"/channels/{channel_id}/messages",
            json_body={
                "content": text,
                "flags": 4,  # 4 = SUPPRESS_EMBEDS (no link previews)
                "allowed_mentions": {"parse": ["users"]},
            },
            return_permission_response=True,
            retry_5xx=False,
        )
        self._note_send_result(msg_response)
        if msg_response is None:
            return False
        if msg_response.status_code not in (200, 201):
            self._logger.warning(
                "Discord DM send failed",
                extra={"user_id": discord_user_id, "status_code": msg_response.status_code},
            )
            return False
        return True

    def _resolve_role_id(self, role_name: str) -> str | None:
        """Resolve role name to Discord role ID (exact match first, then case-insensitive). Returns None if not found."""
        roles, ok = self._list_roles()
        if not ok:
            return None
        role_name_stripped = (role_name or "").strip()
        for role in roles:
            rname = (role.get("name") or "").strip()
            if rname == role_name_stripped:
                return role["id"]
        role_name_lower = role_name_stripped.lower()
        for role in roles:
            rname = role.get("name") or ""
            if rname.strip().lower() == role_name_lower:
                return role["id"]
        return None

    def _list_roles(self) -> tuple[list[dict], bool]:
        response = self._request("GET", f"/guilds/{self._guild_id}/roles")
        if response is None or response.status_code != 200:
            self._logger.warning(
                "Unable to list roles",
                extra={"guild_id": self._guild_id},
            )
            return [], False
        roles = response.json()
        roles_sorted = sorted(roles, key=lambda role: (role.get("position", 0), role["id"]))
        self._logger.info(
            "Loaded Discord roles",
            extra={"guild_id": self._guild_id, "count": len(roles_sorted)},
        )
        return roles_sorted, True

    def _list_members(self) -> tuple[list[dict], bool]:
        members: list[dict] = []
        after: str | None = None
        while True:
            response = self._request(
                "GET",
                f"/guilds/{self._guild_id}/members",
                params={"limit": 1000, "after": after} if after else {"limit": 1000},
            )
            if response is None or response.status_code != 200:
                self._logger.warning(
                    "Unable to list members",
                    extra={"guild_id": self._guild_id, "after": after},
                )
                return [], False
            page = response.json()
            if not page:
                break
            members.extend(page)
            after = page[-1]["user"]["id"]
        self._logger.info(
            "Loaded Discord members",
            extra={"guild_id": self._guild_id, "count": len(members)},
        )
        return members, True

    def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        *,
        json_body: dict | None = None,
        return_permission_response: bool = False,
        retry_5xx: bool = True,
    ) -> httpx.Response | None:
        retries = 0
        request_kwargs: dict = {"params": params}
        if json_body is not None:
            request_kwargs["json"] = json_body
        while True:
            try:
                response = self._client.request(method, path, **request_kwargs)
            except httpx.HTTPError as exc:
                self._logger.warning(
                    "Discord request failed", extra={"path": path, "error": str(exc)}
                )
                return None

            if retry_5xx and response.status_code >= 500:
                if retries >= _MAX_RATE_LIMIT_RETRIES:
                    break
                delay = min(_SERVER_ERROR_BACKOFF_SECONDS * 2**retries, _MAX_RETRY_AFTER_SECONDS)
                retries += 1
                self._logger.warning(
                    "Discord server error; retrying",
                    extra={
                        "path": path,
                        "status_code": response.status_code,
                        "retry_after": delay,
                        "attempt": retries,
                    },
                )
                time.sleep(delay)
                continue

            if response.status_code != 429:
                break

            try:
                body = response.json()
            except ValueError:
                body = {}
            retry_after = _retry_after_seconds(body, response.headers)
            if retries >= _MAX_RATE_LIMIT_RETRIES or retry_after > _MAX_RETRY_AFTER_SECONDS:
                self._logger.warning(
                    "Discord rate limit reached; stopping",
                    extra={"path": path, "retry_after": retry_after},
                )
                return None
            retries += 1
            self._logger.warning(
                "Discord rate limit reached; retrying",
                extra={"path": path, "retry_after": retry_after, "attempt": retries},
            )
            time.sleep(retry_after)

        if response.status_code in {401, 403}:
            self._logger.warning(
                "Discord permission issue",
                extra={"path": path, "status_code": response.status_code},
            )
            return response if return_permission_response else None

        rate_limit = _parse_rate_limit(response.headers)
        if rate_limit.remaining is not None and rate_limit.remaining <= 1:
            self._logger.warning(
                "Discord rate limit nearly exhausted",
                extra={
                    "path": path,
                    "remaining": rate_limit.remaining,
                    "reset_at": rate_limit.reset_at.isoformat()
                    if rate_limit.reset_at
                    else None,
                },
            )
        return response

    def _log_capabilities(self, roles_ok: bool, members_ok: bool) -> None:
        self._logger.info(
            "Discord permission capabilities",
            extra={
                "guild_id": self._guild_id,
                "read_roles": roles_ok,
                "read_members": members_ok,
            },
        )


def _retry_after_seconds(body: object, headers: object = None) -> float:
    """Return how long Discord asked us to wait after a 429.

    Discord sends the wait in the JSON body and in the ``Retry-After`` header. The body wins,
    then the header, then a one-second default. Values that are missing, non-numeric, NaN or
    negative are ignored. The result is not capped: a wait longer than
    ``_MAX_RETRY_AFTER_SECONDS`` is returned as it is, so the caller can stop instead of
    retrying earlier than Discord allows.
    """
    value = body.get("retry_after") if isinstance(body, dict) else None
    seconds = _coerce_retry_after(value)
    if seconds is None and headers is not None:
        seconds = _coerce_retry_after(headers.get("Retry-After"))
    if seconds is None:
        return _DEFAULT_RETRY_AFTER_SECONDS
    return seconds


def _coerce_retry_after(value: object) -> float | None:
    """Return a usable number of seconds, or None when the value cannot be used."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(seconds) or seconds < 0:
        return None
    return seconds


def _parse_rate_limit(headers: dict) -> DiscordRateLimit:
    remaining = headers.get("X-RateLimit-Remaining")
    reset = headers.get("X-RateLimit-Reset")

    remaining_val = int(remaining) if remaining and remaining.isdigit() else None

    reset_at = None
    if reset:
        try:
            reset_timestamp = float(reset)
            if math.isfinite(reset_timestamp):
                reset_at = datetime.fromtimestamp(
                    reset_timestamp,
                    tz=timezone.utc,
                )
        except (TypeError, ValueError, OverflowError, OSError):
            pass

    return DiscordRateLimit(
        remaining=remaining_val,
        reset_at=reset_at,
    )
