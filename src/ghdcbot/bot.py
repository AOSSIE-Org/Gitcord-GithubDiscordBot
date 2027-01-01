"""Discord bot for identity linking and informational slash commands."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import discord
from discord import app_commands

from ghdcbot.adapters.discord.social_commands import register_social_commands
from ghdcbot.adapters.github.app_auth import resolve_github_token
from ghdcbot.adapters.github.identity import GitHubIdentityReader
from ghdcbot.config.access import cfg_get
from ghdcbot.config.loader import load_config
from ghdcbot.core.errors import ConfigError
from ghdcbot.core.modes import MutationPolicy, RunMode, mutation_skip_reason
from ghdcbot.discord_command_permissions import (
    format_slash_command_permission_denied,
    permission_rule_name,
    slash_command_allowed,
)
from ghdcbot.engine.channel_routes import (
    PR_CHANNEL_COMMAND,
    PR_CHANNEL_FALLBACK_COMMAND,
    apply_stored_channel_routes,
    build_route_entries,
    channel_type_error,
    config_channel_for,
    format_remove_reply,
    format_route_list,
    format_set_reply,
    is_repo_deny_listed,
    is_thread_channel_type,
    load_channel_routes,
    missing_bot_permissions,
    resolve_org_repo_name,
    routing_base_for,
)
from ghdcbot.engine.identity_linking import IdentityLinkService, LinkClaim
from ghdcbot.engine.issue_assignment import (
    resolve_discord_to_github,
    resolve_github_to_discord,
)
from ghdcbot.engine.issue_list import (
    clamp_issue_limit,
    filter_open_issues,
    format_issue_list_messages,
    normalize_issue_labels,
    resolve_repo_for_issue,
)
from ghdcbot.engine.issue_recommendations import (
    CANDIDATE_LIMIT,
    ExperienceLevel,
    has_recent_work_claim,
    parse_skills,
    rank_issues,
)
from ghdcbot.engine.metrics import (
    build_contribution_summary_message,
    get_contribution_metrics,
    get_rank_for_user,
    rank_by_activity,
    same_github_user,
)
from ghdcbot.engine.open_prs import (
    format_open_prs_messages,
    format_open_prs_report,
    list_open_prs_for_author,
)
from ghdcbot.engine.pr_context import (
    MAX_PR_PREVIEW_URLS,
    PRPreviewRateLimiter,
    build_pr_embed,
    fetch_pr_context,
    parse_pr_urls,
)
from ghdcbot.engine.pr_list import (
    clamp_pr_list_args,
    filter_prs_by_repo,
    format_pr_list_messages,
    select_recent_prs,
)
from ghdcbot.engine.pr_status import (
    fetch_pr_health,
    filter_repo_suggestions,
    format_single_pr_status,
    get_configured_repo_names,
    get_repo_suggestions,
    is_repo_allowed,
    resolve_repo_for_pr,
    sanitize_discord_title,
)
from ghdcbot.engine.repo_health import (
    compute_repo_health,
    format_repo_health_embed,
)
from ghdcbot.engine.availability import (
    format_ooo_status_message,
    parse_ooo_duration,
    sanitize_ooo_reason,
)
from ghdcbot.engine.review_queue import build_review_queue_embed
from ghdcbot.engine.social_profiles import SocialProfileService
from ghdcbot.help_link import (
    HELP_LINK_COMMAND_NAME,
    HELP_LINK_EXPIRY_SECONDS,
    HELP_LINK_SESSION_TTL,
    WELCOME_INITIATOR_ID,
    HelpLinkSessionStore,
    HelpLinkStartView,
    deliver_help_link_prompt,
    deliver_welcome_link_dm,
    should_skip_welcome_for_identity,
)
from ghdcbot.logging.setup import configure_logging
from ghdcbot.plugins.registry import build_adapter
from ghdcbot.pr_status_dashboard import (
    PRStatusView,
    build_pr_status_initial_embed,
    send_single_pr_status,
)

SLASH_CMD_SYNC = "sync"
SLASH_CMD_PR_STATUS = "pr-status"
SLASH_CMD_CREATE_ISSUE = "create-issue"
SLASH_CMD_HELP_LINK = HELP_LINK_COMMAND_NAME
SLASH_CMD_REPO_HEALTH = "repo-health"
SLASH_CMD_OOO = "ooo"

logger = logging.getLogger("ghdcbot.bot")

VERIFICATION_CODE_REMOVAL_NOTE = (
    "You may now safely remove the verification code from your GitHub bio. "
    "It was only required to prove ownership during the verification process."
)


def _identity_status_lines(
    storage: Any,
    config: Any,
    discord_user_id: str,
    viewing_self: bool,
    *,
    stale_action: str = "Use `/verify-link` to refresh.",
) -> list[str]:
    """Format GitHub verification status lines for /profile (and stale warnings)."""
    get_status = getattr(storage, "get_identity_status", None)
    if not callable(get_status):
        return ["**GitHub:** (link status unavailable)."]

    max_age_days = None
    if getattr(config, "identity", None) is not None:
        max_age_days = getattr(config.identity, "verified_max_age_days", None)
    status = get_status(discord_user_id, max_age_days=max_age_days)
    github_user = status.get("github_user") or "—"
    st = status.get("status") or "not_linked"
    if st == "verified":
        status_label = "Verified ✅"
    elif st == "verified_stale":
        status_label = "Verified ⚠️ (Stale)"
    elif st == "pending":
        status_label = "Pending ⏳"
    else:
        status_label = "Not linked ❌"

    lines = [
        f"**GitHub:** {github_user}",
        f"**Verification:** {status_label}",
    ]
    verified_at = status.get("verified_at")
    if verified_at:
        verified_at_str = verified_at
        try:
            dt = datetime.fromisoformat(verified_at.replace("Z", "+00:00"))
            verified_at_str = dt.strftime("%Y-%m-%d %H:%M:%S UTC")
        except (ValueError, TypeError):
            pass
        lines.append(f"**Verified at:** {verified_at_str}")
    if status.get("is_stale"):
        if viewing_self:
            lines.append(f"⚠️ **Warning:** Identity verification is stale. {stale_action}")
        else:
            lines.append("⚠️ **Warning:** Their identity verification is stale.")
    return lines


async def _format_social_profiles_line(
    social_service: SocialProfileService,
    discord_user_id: str,
    viewing_self: bool,
) -> str:
    try:
        social_profiles = await social_service.get_profiles(discord_user_id)
        if social_profiles:
            profiles_text = []
            for platform, profile in social_profiles.items():
                suffix = " ✔️" if profile.verified else ""
                profiles_text.append(f"  • {platform.upper()}: {profile.display_value}{suffix}")
            return "**Social Profiles:**\n" + "\n".join(profiles_text)
        if viewing_self:
            return "**Social Profiles:** Not linked yet. Use `/connect-social`."
        return "**Social Profiles:** none linked."
    except Exception as e:
        logging.getLogger("ghdcbot.bot").debug(
            "Error fetching social profiles for /profile: %s", e
        )
        return "**Social Profiles:** (unavailable)"


async def _format_roles_line(discord_reader: Any, discord_user_id: str) -> str:
    try:
        fetch_one = getattr(discord_reader, "list_roles_for_member", None)
        if callable(fetch_one):
            target_roles = await asyncio.to_thread(fetch_one, discord_user_id)
        else:
            member_roles = await asyncio.to_thread(discord_reader.list_member_roles)
            target_roles = member_roles.get(discord_user_id, []) if member_roles else []
    except Exception as e:
        logging.getLogger("ghdcbot.bot").debug("Error fetching roles for /profile: %s", e)
        target_roles = []
    if target_roles:
        return f"**Roles:** {', '.join(target_roles)}."
    return "**Roles:** (none or unable to read)."


def github_profile_settings_url(api_base: str) -> str:
    """Derive the GitHub web profile settings URL from config.github.api_base."""
    base = api_base.rstrip("/")
    if base in ("https://api.github.com", "http://api.github.com"):
        return "https://github.com/settings/profile"
    if base.endswith("/api/v3"):
        return f"{base[: -len('/api/v3')]}/settings/profile"
    if base.endswith("/api"):
        return f"{base[: -len('/api')]}/settings/profile"
    return f"{base}/settings/profile"


def build_identity_verification_embed(claim: LinkClaim, *, profile_settings_url: str) -> discord.Embed:
    """Build the ephemeral /link verification instructions embed."""
    embed = discord.Embed(
        title="Verify GitHub Account",
        description=(
            "1. Copy the verification code below.\n"
            f"2. Open GitHub profile settings:\n   {profile_settings_url}\n"
            "3. Paste the code into your GitHub bio.\n"
            "4. Return here and click Verify."
        ),
        color=0x2563EB,
    )
    embed.add_field(name="GitHub Account", value=claim.github_user, inline=False)
    embed.add_field(name="Verification Code", value=f"`{claim.verification_code}`", inline=False)
    embed.add_field(name="Expires At (UTC)", value=claim.expires_at.isoformat(), inline=False)
    return embed


def _github_mutation_policy(config: Any) -> MutationPolicy:
    raw_mode = getattr(getattr(config, "runtime", None), "mode", RunMode.DRY_RUN)
    mode = raw_mode if isinstance(raw_mode, RunMode) else RunMode(str(raw_mode))
    return MutationPolicy(
        mode=mode,
        github_write_allowed=bool(getattr(getattr(config.github, "permissions", None), "write", False)),
        discord_write_allowed=bool(getattr(getattr(config.discord, "permissions", None), "write", False)),
    )


def _github_mode_blocked_message(policy: MutationPolicy) -> str | None:
    if mutation_skip_reason(policy, policy.allow_github_mutations) and policy.mode != RunMode.ACTIVE:
        return f"ℹ️ Bot is in {policy.mode.value} mode, no GitHub changes were made."
    return None


class IssueAssignmentView(discord.ui.View):
    """View to confirm or cancel issue assignment."""

    def __init__(
        self,
        *,
        github_adapter: Any,
        owner: str,
        repo: str,
        issue_number: int,
        storage: Any,
        discord_ids: list[str],
        initial_github_assignees: list[str],
        requester_id: int,
        policy: MutationPolicy | None = None,
        timeout: float = 300.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.github_adapter = github_adapter
        self.owner = owner
        self.repo = repo
        self.issue_number = issue_number
        self.storage = storage
        self.discord_ids = discord_ids
        self.initial_github_assignees = initial_github_assignees
        self.requester_id = requester_id
        self.policy = policy or MutationPolicy(
            mode=RunMode.DRY_RUN, github_write_allowed=False, discord_write_allowed=False
        )
        self._is_completed = False

        confirm_btn = discord.ui.Button(label="Confirm Assignment", style=discord.ButtonStyle.success)
        confirm_btn.callback = self.confirm
        self.add_item(confirm_btn)

        cancel_btn = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel_btn.callback = self.cancel
        self.add_item(cancel_btn)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "❌ Only the person who ran this command can confirm or cancel the assignment.",
                ephemeral=True,
            )
            return False
        return True

    def _disable(self) -> None:
        for item in self.children:
            item.disabled = True
        self._is_completed = True

    async def confirm(self, interaction: discord.Interaction) -> None:
        if self._is_completed:
            return
        self._is_completed = True
        await interaction.response.defer(ephemeral=True)
        self._disable()

        mode_msg = _github_mode_blocked_message(self.policy)
        if mode_msg:
            await interaction.edit_original_response(content=mode_msg, embed=None, view=self)
            return
        if mutation_skip_reason(self.policy, self.policy.allow_github_mutations):
            await interaction.edit_original_response(
                content="❌ GitHub write permissions are not enabled. Ask an admin to set `github.permissions.write: true` in config.",
                embed=None,
                view=self,
            )
            return
        
        # Refetch issue to prevent TOCTOU race conditions
        try:
            issue_data = await asyncio.to_thread(
                self.github_adapter.get_issue, self.owner, self.repo, self.issue_number
            )
        except Exception as e:
            logger.error("Failed to refetch issue: %s", e)
            await interaction.edit_original_response(content="❌ Error refetching issue status.", embed=None, view=self)
            return

        if not issue_data:
            await interaction.edit_original_response(content="❌ Issue not found.", embed=None, view=self)
            return
        if issue_data.get("state") == "closed":
            await interaction.edit_original_response(content="❌ Issue is already closed.", embed=None, view=self)
            return
        if "pull_request" in issue_data:
            await interaction.edit_original_response(content="❌ Cannot assign a pull request.", embed=None, view=self)
            return
        if issue_data.get("assignees"):
            await interaction.edit_original_response(content="❌ Issue is already assigned.", embed=None, view=self)
            return
        
        from ghdcbot.engine.issue_assignment import resolve_discord_to_github

        def _resolve_fresh_assignees() -> list[str] | None:
            resolved: list[str] = []
            for d_id, initial_gh in zip(self.discord_ids, self.initial_github_assignees):
                gh = resolve_discord_to_github(self.storage, d_id)
                if not gh or gh != initial_gh:
                    return None
                resolved.append(gh)
            return resolved

        fresh_github_assignees = await asyncio.to_thread(_resolve_fresh_assignees)
        if fresh_github_assignees is None:
            await interaction.edit_original_response(
                content=(
                    "❌ A selected user's GitHub mapping changed or was removed "
                    "before confirmation."
                ),
                embed=None,
                view=self,
            )
            return
        
        success_list = []
        success_discord_ids = []
        fail_list = []
        for d_id, assignee in zip(self.discord_ids, fresh_github_assignees):
            try:
                res = await asyncio.to_thread(
                    self.github_adapter.assign_issue, self.owner, self.repo, self.issue_number, assignee
                )
                if res:
                    success_list.append(assignee)
                    success_discord_ids.append(d_id)
                else:
                    fail_list.append(assignee)
            except Exception as e:
                logger.error("Failed to assign %s to %s/%s#%d: %s", assignee, self.owner, self.repo, self.issue_number, e)
                fail_list.append(assignee)
        
        msgs = []
        if success_list:
            msgs.append(f"✅ Assigned: {', '.join(success_list)}")
            append_audit = getattr(self.storage, "append_audit_event", None)
            if callable(append_audit):
                try:
                    append_audit({
                        "event_type": "issue_assigned",
                        "actor_type": "discord_user",
                        "actor_id": str(interaction.user.id),
                        "context": {
                            "owner": self.owner,
                            "repo": self.repo,
                            "issue_number": self.issue_number,
                            "assignees": success_list,
                            "discord_ids": success_discord_ids,
                        },
                    })
                except Exception as exc:
                    logger.error("Failed to append audit event for issue assignment", exc_info=exc)
        if fail_list:
            msgs.append(f"❌ Failed to assign: {', '.join(fail_list)}")
            
        await interaction.edit_original_response(content="\n".join(msgs), embed=None, view=self)

    async def cancel(self, interaction: discord.Interaction) -> None:
        if self._is_completed:
            return
        self._disable()
        await interaction.response.edit_message(content="❌ Issue assignment cancelled.", embed=None, view=self)

    async def on_timeout(self) -> None:
        self._is_completed = True
        for item in self.children:
            item.disabled = True



class IdentityVerificationView(discord.ui.View):
    """Ephemeral /link buttons that reuse IdentityLinkService.verify_claim()."""

    def __init__(
        self,
        *,
        service: IdentityLinkService,
        storage: Any,
        discord_user_id: str,
        github_user: str,
        profile_settings_url: str,
        timeout: float = 600.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.service = service
        self.storage = storage
        self.discord_user_id = discord_user_id
        self.github_user = github_user

        github_button = discord.ui.Button(
            label="Open GitHub Profile",
            style=discord.ButtonStyle.link,
            url=profile_settings_url,
        )
        self.add_item(github_button)

        verify_button = discord.ui.Button(label="Verify", style=discord.ButtonStyle.success)
        verify_button.callback = self.verify_identity
        self.add_item(verify_button)

        cancel_button = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel_button.callback = self.cancel_verification
        self.add_item(cancel_button)

    def _disable(self) -> None:
        for item in self.children:
            item.disabled = True

    def _pending_github_user(self, discord_user_id: str) -> str:
        get_link = getattr(self.storage, "get_identity_link", None)
        if not callable(get_link):
            raise ValueError("Identity link status is unavailable.")
        row = get_link(discord_user_id, self.github_user)
        if not row:
            raise ValueError("No identity claim found for this Discord user and GitHub user")
        return str(row.get("github_user") or self.github_user)

    async def _edit_response(self, interaction: discord.Interaction, content: str) -> None:
        self._disable()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=content, embed=None, view=self)
        else:
            await interaction.response.edit_message(content=content, embed=None, view=self)

    async def _lock_verification_ui(self, interaction: discord.Interaction) -> None:
        self._disable()
        await interaction.edit_original_response(view=self)

    async def _unlock_verification_ui(self, interaction: discord.Interaction) -> None:
        for item in self.children:
            item.disabled = False
        await interaction.edit_original_response(view=self)

    async def verify_identity(self, interaction: discord.Interaction) -> None:
        clicker_id = str(interaction.user.id)
        if clicker_id != self.discord_user_id:
            await interaction.response.send_message(
                "This verification button belongs to another Discord user.",
                ephemeral=True,
            )
            return

        # Acknowledge immediately; GitHub bio/gist checks can exceed Discord's 3s limit.
        await interaction.response.defer()
        await self._lock_verification_ui(interaction)

        try:
            github_user = await asyncio.to_thread(self._pending_github_user, clicker_id)
            ok, location = await asyncio.to_thread(
                self.service.verify_claim, clicker_id, github_user
            )
        except ValueError as e:
            await self._edit_response(interaction, f"Verification failed: {e}")
            return

        if ok:
            await self._edit_response(
                interaction,
                (
                    "✅ Successfully verified GitHub account\n\n"
                    f"GitHub: {github_user}\n\n"
                    f"Status: Verified\n\n"
                    f"{VERIFICATION_CODE_REMOVAL_NOTE}"
                ),
            )
            return

        if location == "expired":
            await self._edit_response(
                interaction,
                "❌ Verification expired.\n\nRun /link again to generate a new verification code.",
            )
            return

        await self._unlock_verification_ui(interaction)
        if location == "user-not-found":
            failure_msg = (
                f"❌ GitHub user **{github_user}** was not found.\n\n"
                "Please check the username and run `/link` again if needed."
            )
        elif location == "rate-limited":
            failure_msg = (
                "❌ GitHub is rate-limiting verification requests right now.\n\n"
                "Please wait a few minutes and try again."
            )
        elif location == "unavailable":
            failure_msg = (
                "❌ Could not reach GitHub to complete verification.\n\n"
                "Please try again shortly."
            )
        else:
            failure_msg = (
                "❌ Verification code not found.\n\n"
                "Please ensure the code is present in your GitHub bio or public gist and try again."
            )
        await interaction.followup.send(failure_msg, ephemeral=True)

    async def cancel_verification(self, interaction: discord.Interaction) -> None:
        if str(interaction.user.id) != self.discord_user_id:
            await interaction.response.send_message(
                "This verification button belongs to another Discord user.",
                ephemeral=True,
            )
            return
        await self._edit_response(interaction, "Verification cancelled.")


PR_STATUS_FETCH_COOLDOWN_SECONDS = 5.0
# Button and modal callbacks bypass the slash command cooldown, so GitHub fetches
# from /pr-status views are rate-limited per user here instead.
_pr_status_last_fetch: dict[Any, float] = {}
_pr_status_in_flight: set[Any] = set()


def _claim_pr_status_fetch(user_id: Any) -> str | None:
    """Reserve a /pr-status GitHub fetch for this user, or return why it was refused."""
    if user_id in _pr_status_in_flight:
        return "⏳ Your previous PR status request is still running. Please wait for it to finish."
    now = time.monotonic()
    for uid, started in list(_pr_status_last_fetch.items()):
        if now - started >= PR_STATUS_FETCH_COOLDOWN_SECONDS:
            del _pr_status_last_fetch[uid]
    started = _pr_status_last_fetch.get(user_id)
    if started is not None:
        retry_after = int(PR_STATUS_FETCH_COOLDOWN_SECONDS - (now - started)) + 1
        return f"⏳ This command is on cooldown. Try again in {retry_after}s."
    _pr_status_last_fetch[user_id] = now
    _pr_status_in_flight.add(user_id)
    return None


def _release_pr_status_fetch(user_id: Any) -> None:
    _pr_status_in_flight.discard(user_id)


class PRStatusModal(discord.ui.Modal, title="Check Specific PR"):
    pr_number = discord.ui.TextInput(
        label="Pull Request Number",
        placeholder="e.g. 123",
        required=True,
        min_length=1,
        max_length=10,
    )

    def __init__(self, repo: str | None, config: Any, github_adapter: Any) -> None:
        super().__init__()
        self.repo = repo
        self.config = config
        self.github_adapter = github_adapter

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            pr_num = int(self.pr_number.value.strip())
        except ValueError:
            await interaction.response.send_message("❌ PR number must be an integer.", ephemeral=True)
            return

        user_id = interaction.user.id
        refusal = _claim_pr_status_fetch(user_id)
        if refusal:
            await interaction.response.send_message(refusal, ephemeral=True)
            return
        try:
            await interaction.response.defer(ephemeral=True)
            await self._lookup(interaction, pr_num)
        finally:
            _release_pr_status_fetch(user_id)

    async def _lookup(
        self,
        interaction: discord.Interaction,
        pr_num: int,
        *,
        use_embed: bool = False,
    ) -> None:
        repo_name, err = await resolve_repo_for_pr(
            self.config, self.github_adapter, pr_num, repo=self.repo
        )
        if err:
            await interaction.followup.send(err, ephemeral=True)
            return

        assert repo_name is not None

        notification_config = getattr(self.config.discord, "notifications", None)
        coderabbit_logins = getattr(notification_config, "coderabbit_bot_logins", None) if notification_config else None

        try:
            health = await asyncio.to_thread(
                fetch_pr_health,
                self.github_adapter,
                self.config.github.org,
                repo_name,
                pr_num,
                coderabbit_logins,
            )
        except Exception:
            logging.getLogger("ghdcbot.bot").exception(
                "Failed to fetch PR health",
                extra={"repo": repo_name, "pr_number": pr_num},
            )
            await interaction.followup.send(
                "❌ Error fetching PR status. Please try again later.",
                ephemeral=True,
            )
            return

        if health is None:
            # Check if this number is an Issue rather than a PR to provide an informative response
            issue_info = None
            try:
                get_issue = getattr(self.github_adapter, "get_issue", None)
                if callable(get_issue):
                    issue_info = await asyncio.to_thread(
                        get_issue, self.config.github.org, repo_name, pr_num
                    )
            except Exception as exc:
                logging.getLogger("ghdcbot.bot").debug("Failed to fetch issue details for fallback check: %s", exc)

            if issue_info and "pull_request" not in issue_info:
                issue_title = sanitize_discord_title((issue_info.get("title") or "").strip())
                issue_state = issue_info.get("state") or "unknown"
                state_label = "Closed 🔴" if issue_state == "closed" else "Open 🟢"
                await interaction.followup.send(
                    f"ℹ️ **{repo_name}#{pr_num}** is a GitHub **Issue**, not a Pull Request.\n\n"
                    f"**Title:** {issue_title}\n"
                    f"**State:** {state_label}\n\n"
                    "💡 `/pr-status` is designed for Pull Requests. Use the modal for Pull Requests instead.",
                    ephemeral=True,
                )
                return

            await interaction.followup.send(
                f"❌ PR **{repo_name}#{pr_num}** not found or inaccessible.",
                ephemeral=True,
            )
            return

        if use_embed:
            await send_single_pr_status(interaction, health, self.config.github.org)
            return

        message = format_single_pr_status(health, self.config.github.org)
        await interaction.followup.send(message, ephemeral=True, suppress_embeds=True)


async def handle_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
    *,
    config: Any = None,
) -> None:
    """Handle app command errors, including check failures and deferred responses."""
    logger = logging.getLogger("ghdcbot.bot")
    if isinstance(error, app_commands.CommandOnCooldown):
        retry_after = int(error.retry_after) + 1
        message = f"⏳ This command is on cooldown. Try again in {retry_after}s."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            logger.exception("Failed to send cooldown message")
        return
    if isinstance(error, app_commands.CheckFailure):
        try:
            cmd_name = interaction.command.name if interaction.command else "unknown"
            error_message = (
                format_slash_command_permission_denied(config, cmd_name)
                if config is not None
                else "You do not have permission to use this command."
            )
            logger.info(
                "Check failure for user %s (%s) on command %s.",
                interaction.user.name,
                interaction.user.id,
                cmd_name,
            )

            # Check if response is already sent (or deferred)
            if interaction.response.is_done():
                await interaction.followup.send(error_message, ephemeral=True)
            else:
                await interaction.response.send_message(error_message, ephemeral=True)
        except Exception as e:
            logger.exception("Failed to send permission denied message", exc_info=e)
            # Try one more time with a simple message
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        "You do not have permission to use this command.",
                        ephemeral=True,
                    )
                else:
                    await interaction.response.send_message(
                        "You do not have permission to use this command.",
                        ephemeral=True,
                    )
            except Exception:  # noqa: BLE001
                logger.error("Could not send any error message to user")
    else:
        logger.exception("App command error", exc_info=error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "An unexpected error occurred. Please try again later.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "An unexpected error occurred. Please try again later.",
                    ephemeral=True,
                )
        except Exception:  # noqa: BLE001
            logger.error("Could not send error message to user")


def get_issue_repo_choices(
    config: Any, current: str
) -> list[app_commands.Choice[str]]:
    """Generate autocomplete choices for the /issue repo option from config."""
    repo_filter = None
    if config:
        github_cfg = cfg_get(config, "github")
        if github_cfg:
            repo_filter = cfg_get(github_cfg, "repos")

    configured_repos = [
        r for r in get_configured_repo_names(config) if is_repo_allowed(repo_filter, r)
    ]
    suggestions = filter_repo_suggestions(configured_repos, current)
    return [
        app_commands.Choice(name=r, value=r)
        for r in suggestions
        if is_repo_allowed(repo_filter, r)
    ]


def unassigned_open_issue_autocomplete_entries(
    issues: list[dict] | None,
) -> list[dict]:
    """Map open issues to assign-issue autocomplete entries (unassigned only)."""
    if not issues:
        return []
    entries: list[dict] = []
    for issue in issues:
        if issue.get("assignees"):
            continue
        entries.append(
            {
                "number": issue["number"],
                "title": issue.get("title", "Untitled"),
            }
        )
    return entries


async def _deliver_sync_status(
    interaction: discord.Interaction,
    status_msg: Any,
    text: str,
    *,
    log: logging.Logger,
) -> None:
    """Update the /sync progress message, handling expired (>15m) webhook tokens."""
    if status_msg is not None:
        try:
            await status_msg.edit(content=text)
            return
        except discord.HTTPException as edit_exc:
            log.debug(
                "Could not edit /sync status message; trying followup: %s",
                edit_exc,
            )
    try:
        await interaction.followup.send(text, ephemeral=True)
    except discord.HTTPException as followup_exc:
        log.warning(
            "Failed to deliver /sync status (interaction token may have expired): %s",
            followup_exc,
        )


def run_bot(config_path: str) -> None:
    """Run the Discord bot with /link, /verify-link, /help-link, /profile, and /summary."""
    config = load_config(config_path)
    configure_logging(config.runtime.log_level)
    logger = logging.getLogger("ghdcbot.bot")
    logger.info(
        "Using config: %s → data_dir: %s (identity links persist here)",
        config_path,
        config.runtime.data_dir,
    )
    help_link_sessions = HelpLinkSessionStore()
    repo_contributor_roles = getattr(config, "repo_contributor_roles", None) or {}
    if repo_contributor_roles:
        logger.info(
            "repo_contributor_roles enabled: %s (use this same config for /sync to assign these roles)",
            list(repo_contributor_roles.keys()),
        )

    storage = build_adapter(
        config.runtime.storage_adapter,
        data_dir=config.runtime.data_dir,
    )
    storage.init_schema()
    try:
        startup_routes = apply_stored_channel_routes(config, storage)
        if startup_routes:
            logger.info("Applied %d Discord repo channel route(s)", len(startup_routes))
    except Exception:
        logger.exception("Failed to apply Discord repo channel routes at startup")
    github_token = resolve_github_token(
        pat=config.github.token,
        api_base=str(config.github.api_base),
    )
    github_identity = GitHubIdentityReader(
        token=github_token,
        api_base=str(config.github.api_base),
    )
    service = IdentityLinkService(storage=storage, github_identity=github_identity)
    social_service = SocialProfileService(storage=storage)
    profile_settings_url = github_profile_settings_url(str(config.github.api_base))
    discord_reader = build_adapter(
        config.runtime.discord_adapter,
        token=config.discord.token,
        guild_id=config.discord.guild_id,
    )
    github_adapter = build_adapter(
        config.runtime.github_adapter,
        token=github_token,
        org=config.github.org,
        api_base=str(config.github.api_base),
    )

    intents = discord.Intents.default()
    # Enable message content intent if passive PR preview is enabled
    if getattr(config.discord, "pr_preview_channels", None):
        intents.message_content = True
    welcome_dm_on_join = bool(getattr(config.discord, "welcome_dm_on_join", False))
    if welcome_dm_on_join:
        # Privileged intent — must also be enabled in the Discord Developer Portal.
        intents.members = True
        logger.info(
            "welcome_dm_on_join enabled: Server Members Intent required "
            "(Discord Developer Portal → Bot → Privileged Gateway Intents)"
        )

    client = discord.Client(intents=intents)
    tree = app_commands.CommandTree(client)
    guild_id = int(config.discord.guild_id)
    sync_lock = asyncio.Lock()

    @tree.command(
        name="link",
        description="Link your Discord account to a GitHub account (you get a verification code)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(github_username="Your GitHub username")
    async def link_cmd(interaction: discord.Interaction, github_username: str) -> None:
        await interaction.response.defer(ephemeral=True)
        github_username = github_username.strip()
        discord_user_id = str(interaction.user.id)
        max_age_days = None
        if getattr(config, "identity", None) is not None:
            max_age_days = getattr(config.identity, "verified_max_age_days", None)
        try:
            claim = await asyncio.to_thread(
                service.create_claim,
                discord_user_id,
                github_username,
                max_age_days=max_age_days,
            )
        except ValueError as e:
            await interaction.followup.send(
                f"Cannot create link: {e}",
                ephemeral=True,
            )
            return
        embed = build_identity_verification_embed(claim, profile_settings_url=profile_settings_url)
        view = IdentityVerificationView(
            service=service,
            storage=storage,
            discord_user_id=discord_user_id,
            github_user=claim.github_user,
            profile_settings_url=profile_settings_url,
        )
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    @tree.command(
        name="verify-link",
        description="Verify your GitHub link after adding the code to your bio or a gist",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(github_username="Your GitHub username")
    async def verify_link_cmd(interaction: discord.Interaction, github_username: str) -> None:
        await interaction.response.defer(ephemeral=True)
        github_username = github_username.strip()
        discord_user_id = str(interaction.user.id)
        try:
            ok, location = await asyncio.to_thread(
                service.verify_claim, discord_user_id, github_username
            )
        except ValueError as e:
            await interaction.followup.send(
                f"Verification failed: {e}",
                ephemeral=True,
            )
            return
        if ok:
            if location == "already-verified":
                await interaction.followup.send(
                    f"Your account is already linked to **{github_username}**.",
                    ephemeral=True,
                )
            else:
                await interaction.followup.send(
                    (
                        f"Verified: **{github_username}** ↔ your Discord (found in {location}).\n\n"
                        f"{VERIFICATION_CODE_REMOVAL_NOTE}"
                    ),
                    ephemeral=True,
                )
        else:
            display_login = github_username.removeprefix("@")
            if location == "expired":
                msg = "Verification code expired. Run `/link` again to get a new code."
            elif location == "user-not-found":
                msg = (
                    f"GitHub user **{display_login}** was not found. "
                    "Check the username and run `/link` again if needed."
                )
            elif location == "rate-limited":
                msg = (
                    "GitHub is rate-limiting verification requests right now. "
                    "Please wait a few minutes and run `/verify-link` again."
                )
            elif location == "unavailable":
                msg = (
                    "Could not reach GitHub to complete verification right now. "
                    "Please try `/verify-link` again shortly."
                )
            else:
                msg = (
                    "Code not found yet. Add the code to your GitHub bio or a public gist, "
                    "then run `/verify-link` again."
                )
            await interaction.followup.send(msg, ephemeral=True)

    @tree.command(
        name="profile",
        description="Show contributor profile (GitHub, socials, roles; optional Discord member)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        contributor="Discord member to view (omit for yourself)",
    )
    async def profile_cmd(
        interaction: discord.Interaction,
        contributor: discord.Member | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        viewing_self = contributor is None or contributor.id == interaction.user.id
        target = interaction.user if viewing_self else contributor
        assert target is not None
        discord_user_id = str(target.id)

        # 1. Fetch identity status from storage
        get_status = getattr(storage, "get_identity_status", None)
        max_age_days = None
        if getattr(config, "identity", None) is not None:
            max_age_days = getattr(config.identity, "verified_max_age_days", None)
        status = (
            await asyncio.to_thread(get_status, discord_user_id, max_age_days=max_age_days)
            if callable(get_status)
            else {}
        )

        github_user = status.get("github_user")
        st = status.get("status") or "not_linked"

        # 2. Determine verification badge & color
        if st == "verified":
            status_label = "Verified ✅"
            color = discord.Color.green()
        elif st == "verified_stale":
            status_label = "Verified ⚠️ (Stale)"
            color = discord.Color.gold()
        elif st == "pending":
            status_label = "Pending ⏳"
            color = discord.Color.orange()
        else:
            status_label = "Not linked ❌"
            color = discord.Color.red()

        # 3. Create the Embed
        embed = discord.Embed(
            color=color,
            timestamp=datetime.now(UTC)
        )

        # Show github user link and avatar if linked, and set author details
        if github_user:
            github_profile_url = f"https://github.com/{github_user}"
            embed.set_thumbnail(url=f"https://github.com/{github_user}.png")
            embed.set_author(
                name=f"{target.display_name} (@{github_user})",
                icon_url=target.display_avatar.url if target.display_avatar else None,
                url=github_profile_url,
            )
            embed.add_field(
                name="GitHub Account",
                value=f"[{github_user}]({github_profile_url})",
                inline=True,
            )
        else:
            embed.set_author(
                name=f"{target.display_name}",
                icon_url=target.display_avatar.url if target.display_avatar else None,
            )
            embed.add_field(name="GitHub Account", value="Not Linked ❌", inline=True)

        embed.add_field(name="Verification Status", value=status_label, inline=True)

        # Add verification date if verified
        verified_at = status.get("verified_at")
        if verified_at:
            try:
                dt = datetime.fromisoformat(verified_at.replace("Z", "+00:00"))
                verified_at_str = dt.strftime("%Y-%m-%d %H:%M UTC")
            except (ValueError, TypeError):
                verified_at_str = verified_at
            embed.add_field(name="Verified At", value=verified_at_str, inline=True)
        elif github_user:
            embed.add_field(name="Verified At", value="—", inline=True)

        # Add warnings in the description if verification is stale
        if status.get("is_stale"):
            if viewing_self:
                embed.description = "⚠️ **Warning:** Your identity verification is stale. Use `/verify-link` to refresh it."
            else:
                embed.description = "⚠️ **Warning:** Their identity verification is stale."

        # 4. Fetch contribution metrics if GitHub user exists
        if github_user:
            metrics_available = True
            try:
                now_utc = datetime.now(UTC)
                start_30 = now_utc - timedelta(days=30)

                def _fetch_metrics():
                    metrics_list = get_contribution_metrics(storage, start_30, now_utc)
                    user_metrics = next((m for m in metrics_list if same_github_user(m.github_user, github_user)), None)
                    ranked_30 = rank_by_activity(metrics_list)
                    rank = get_rank_for_user(ranked_30, github_user)
                    return user_metrics, rank

                user_metrics, rank = await asyncio.to_thread(_fetch_metrics)
            except Exception as e:
                logging.getLogger("ghdcbot.bot").debug(
                    "Error fetching contribution metrics for /profile: %s", e
                )
                metrics_available = False
                user_metrics, rank = None, None

            if user_metrics:
                metrics_lines = [
                    f"📝 **PRs:** {user_metrics.prs_opened} Opened / {user_metrics.prs_merged} Merged",
                    f"👀 **Reviews:** {user_metrics.reviews_submitted} Submitted",
                    f"💬 **Issues & Comments:** {user_metrics.issues_opened} Issues / {user_metrics.comments} Comments",
                ]
                if rank is not None:
                    metrics_lines.append(f"🏆 **Rank:** #{rank} in server activity")

                embed.add_field(
                    name="📊 Contributions (Last 30 Days)",
                    value="\n".join(metrics_lines),
                    inline=False,
                )
            elif metrics_available:
                embed.add_field(
                    name="📊 Contributions (Last 30 Days)",
                    value="No activity recorded in the last 30 days.",
                    inline=False,
                )
            else:
                embed.add_field(
                    name="📊 Contributions (Last 30 Days)",
                    value="Contribution data is temporarily unavailable.",
                    inline=False,
                )
        def _truncate_embed_field_value(value: str, limit: int = 1024) -> str:
            if len(value) <= limit:
                return value
            return f"{value[:limit - 1]}…"
        # 5. Fetch and add Social Profiles
        socials_line = await _format_social_profiles_line(social_service, discord_user_id, viewing_self)
        if socials_line.startswith("**Social Profiles:**"):
            socials_value = socials_line.replace("**Social Profiles:**", "").strip()
        else:
            socials_value = socials_line.strip()
        embed.add_field(
            name="Connected Socials",
            value=_truncate_embed_field_value(socials_value),
            inline=False,
        )
        # 6. Fetch and add Discord Roles
        roles_line = await _format_roles_line(discord_reader, discord_user_id)
        if roles_line.startswith("**Roles:**"):
            roles_value = roles_line.replace("**Roles:**", "").strip()
        else:
            roles_value = roles_line.strip()
        
        embed.add_field(
            name="Server Roles",
            value=_truncate_embed_field_value(roles_value),
            inline=False,
        )

        embed.set_footer(text="Gitcord Automation Engine")

        await interaction.followup.send(embed=embed, ephemeral=True)

    @tree.command(
        name="summary",
        description="Show contribution metrics (last 7 and 30 days; optional Discord member)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        contributor="Discord member to summarize (omit for yourself; must be verified on Gitcord)",
    )
    async def summary_cmd(
        interaction: discord.Interaction,
        contributor: discord.Member | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        viewing_self = contributor is None or contributor.id == interaction.user.id
        stale_warning = ""
        header = ""

        if viewing_self:
            discord_user_id = str(interaction.user.id)
            get_links = getattr(storage, "get_identity_links_for_discord_user", None)
            if not callable(get_links):
                await interaction.followup.send(
                    "Link status unavailable. Use `/link` to link your GitHub account.",
                    ephemeral=True,
                )
                return

            def _load_self_summary_identity() -> tuple[str | None, str]:
                links = get_links(discord_user_id)
                verified_row = next((r for r in links if int(r.get("verified") or 0) == 1), None)
                if not verified_row:
                    return None, ""
                gh_user = verified_row.get("github_user", "")
                if not gh_user:
                    return "", ""
                warning = ""
                for line in _identity_status_lines(
                    storage,
                    config,
                    discord_user_id,
                    viewing_self=True,
                    stale_action="Use `/verify-link` to refresh it.",
                ):
                    if line.startswith("⚠️"):
                        warning = f"\n\n{line}"
                        break
                return gh_user, warning

            github_user, stale_warning = await asyncio.to_thread(_load_self_summary_identity)
            if github_user is None:
                await interaction.followup.send(
                    "Link your account with `/link` and `/verify-link` to see your summary.",
                    ephemeral=True,
                )
                return
            if not github_user:
                await interaction.followup.send("Linked user unknown.", ephemeral=True)
                return
            rank_subject = "you're"
        else:
            assert contributor is not None
            github_user = await asyncio.to_thread(
                resolve_discord_to_github, storage, str(contributor.id)
            )
            if not github_user:
                await interaction.followup.send(
                    (
                        f"❌ {contributor.mention} has not verified their GitHub identity. "
                        "They need `/link` and `/verify-link` first."
                    ),
                    ephemeral=True,
                )
                return
            header = f"Summary for {contributor.mention} (`{github_user}`)\n\n"
            rank_subject = "they're"

        body = await asyncio.to_thread(
            build_contribution_summary_message,
            storage,
            github_user,
            rank_subject=rank_subject,
        )
        await interaction.followup.send(header + body + stale_warning, ephemeral=True)

    @tree.command(
        name="unlink",
        description="Unlink your verified GitHub identity (cooldown applies after verification)",
        guild=discord.Object(id=guild_id),
    )
    async def unlink_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        discord_user_id = str(interaction.user.id)
        cooldown = 24
        if getattr(config, "identity", None) is not None:
            cooldown = getattr(config.identity, "unlink_cooldown_hours", 24)
        try:
            await asyncio.to_thread(service.unlink, discord_user_id, cooldown)
            await interaction.followup.send(
                "Identity unlinked. You can use `/link` again to relink.",
                ephemeral=True,
            )
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)

    @tree.command(
        name="open-prs",
        description="List a contributor's currently open PRs in configured repos (read-only)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(contributor="Discord member whose open PRs to list (omit for yourself)")
    @app_commands.checks.cooldown(1, 30.0)
    async def open_prs_cmd(
        interaction: discord.Interaction,
        contributor: discord.Member | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        target = interaction.user if contributor is None else contributor
        github_user = await asyncio.to_thread(resolve_discord_to_github, storage, str(target.id))
        if not github_user:
            await interaction.followup.send(
                (
                    f"❌ {target.mention} has not verified their GitHub identity. "
                    "Use `/link` and `/verify-link` first."
                ),
                ephemeral=True,
            )
            return

        try:
            # Prefer author-scoped Search API (one query) over scanning every configured repo.
            list_for_author = getattr(github_adapter, "list_open_pull_requests_for_author", None)
            if callable(list_for_author):
                open_prs = await asyncio.to_thread(list_for_author, github_user)
            else:
                open_prs = await asyncio.to_thread(
                    lambda: list(github_adapter.list_open_pull_requests())
                )
        except Exception:
            logger.exception(
                "Failed to list open pull requests",
                extra={"github_user": github_user, "discord_user_id": str(target.id)},
            )
            await interaction.followup.send(
                "❌ Error fetching open PRs. Please try again later.",
                ephemeral=True,
            )
            return

        prs = list_open_prs_for_author(open_prs, github_user)
        messages = format_open_prs_messages(
            contributor_mention=target.mention,
            github_user=github_user,
            prs=prs,
            org=config.github.org,
        )
        for message in messages:
            await interaction.followup.send(
                message,
                ephemeral=True,
                suppress_embeds=True,
            )

    @tree.command(
        name="pr",
        description="List a contributor's recent PRs grouped by closed / merged / open",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        contributor="Discord member whose PRs to list (omit for yourself)",
        repo="Repository name (optional; omit for all configured repos)",
        count="How many recent PRs to show (optional, default 10, max 100)",
        skip="How many recent PRs to skip first (M, optional)",
    )
    @app_commands.checks.cooldown(1, 30.0)
    async def pr_list_cmd(
        interaction: discord.Interaction,
        contributor: discord.Member | None = None,
        repo: str | None = None,
        count: app_commands.Range[int, 1, 100] | None = None,
        skip: app_commands.Range[int, 0, 500] = 0,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        target = interaction.user if contributor is None else contributor
        n, m = clamp_pr_list_args(count=count, skip=int(skip))
        repo_name = (repo or "").strip() or None
        logger.info(
            "/pr requested",
            extra={
                "requested_count": count,
                "effective_count": n,
                "skip": m,
                "repo": repo_name,
                "contributor_id": str(target.id),
            },
        )
        github_user = await asyncio.to_thread(resolve_discord_to_github, storage, str(target.id))
        if not github_user:
            await interaction.followup.send(
                (
                    f"❌ {target.mention} has not verified their GitHub identity. "
                    "Use `/link` and `/verify-link` first."
                ),
                ephemeral=True,
            )
            return

        if repo_name:
            invalid_msg = _invalid_repo_name_error(repo_name)
            if invalid_msg:
                await interaction.followup.send(invalid_msg, ephemeral=True)
                return
            repo_filter = getattr(getattr(config, "github", None), "repos", None)
            if not is_repo_allowed(repo_filter, repo_name):
                await interaction.followup.send(
                    f"❌ Repository **{repo_name}** is not allowed by Gitcord configuration.",
                    ephemeral=True,
                )
                return

        try:
            list_for_author = getattr(github_adapter, "list_pull_requests_for_author", None)
            if not callable(list_for_author):
                await interaction.followup.send(
                    "❌ This GitHub adapter cannot list author PRs.",
                    ephemeral=True,
                )
                return
            all_prs = await asyncio.to_thread(
                list_for_author, github_user, repo=repo_name
            )
        except TypeError:
            # Older adapters may not accept repo=; fall back and filter locally.
            try:
                all_prs = await asyncio.to_thread(list_for_author, github_user)
            except Exception:
                logger.exception(
                    "Failed to list pull requests for /pr",
                    extra={"github_user": github_user, "discord_user_id": str(target.id)},
                )
                await interaction.followup.send(
                    "❌ Error fetching PRs. Please try again later.",
                    ephemeral=True,
                )
                return
        except Exception:
            logger.exception(
                "Failed to list pull requests for /pr",
                extra={
                    "github_user": github_user,
                    "discord_user_id": str(target.id),
                    "repo": repo_name,
                },
            )
            await interaction.followup.send(
                "❌ Error fetching PRs. Please try again later.",
                ephemeral=True,
            )
            return

        scoped = filter_prs_by_repo(all_prs, repo_name)
        selected = select_recent_prs(scoped, count=n, skip=m)
        messages = format_pr_list_messages(
            contributor_mention=target.mention,
            github_user=github_user,
            prs=selected,
            org=config.github.org,
            count=n,
            skip=m,
            repo=repo_name,
        )
        for message in messages:
            await interaction.followup.send(
                message,
                ephemeral=True,
                suppress_embeds=True,
            )

    @pr_list_cmd.autocomplete("repo")
    async def pr_list_repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        configured_repos = get_configured_repo_names(config)
        suggestions = filter_repo_suggestions(configured_repos, current)
        logger.debug(
            "Autocomplete for /pr repo: current=%r, suggestions=%s",
            current,
            suggestions,
        )
        return [app_commands.Choice(name=r, value=r) for r in suggestions]

    @tree.command(
        name="reviews",
        description="View pull requests currently awaiting review (read-only)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        contributor="Discord member whose pending review queue to view (defaults to yourself)",
        repo="Repository name (optional; omit for all configured repos)",
        page="Page number to view (optional, default 1)",
    )
    @app_commands.checks.cooldown(1, 15.0)
    async def reviews_cmd(
        interaction: discord.Interaction,
        contributor: discord.Member | None = None,
        repo: str | None = None,
        page: app_commands.Range[int, 1, None] = 1,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if (
            contributor is not None
            and contributor.id != interaction.user.id
            and not slash_command_allowed(interaction, config, "reviews", allow_all_by_default=False)
        ):
            await interaction.followup.send(
                format_slash_command_permission_denied(config, "reviews"),
                ephemeral=True,
            )
            return

        target_member = contributor if contributor is not None else interaction.user
        github_user = await asyncio.to_thread(
            resolve_discord_to_github, storage, str(target_member.id)
        )
        if not github_user:
            if contributor is None:
                msg = "❌ You have not verified your GitHub identity. Use `/link` and `/verify-link` first."
            else:
                msg = f"❌ {contributor.mention} has not verified their GitHub identity. Use `/link` and `/verify-link` first."
            await interaction.followup.send(msg, ephemeral=True)
            return

        repo_name = (repo or "").strip() or None
        if repo_name:
            invalid_msg = _invalid_repo_name_error(repo_name)
            if invalid_msg:
                await interaction.followup.send(invalid_msg, ephemeral=True)
                return
            repo_filter = getattr(getattr(config, "github", None), "repos", None)
            if not is_repo_allowed(repo_filter, repo_name):
                await interaction.followup.send(
                    f"❌ Repository **{repo_name}** is not allowed by Gitcord configuration.",
                    ephemeral=True,
                )
                return
        page_num = int(page) if page is not None else 1
        logger.info(
            "/reviews requested",
            extra={
                "github_user": github_user,
                "discord_user_id": str(target_member.id),
                "repo": repo_name,
                "page": page_num,
            },
        )

        try:
            list_reviews = getattr(github_adapter, "list_review_requests_for_user", None)
            if not callable(list_reviews):
                await interaction.followup.send(
                    "❌ This GitHub adapter cannot list review requests.",
                    ephemeral=True,
                )
                return
            from contextlib import nullcontext

            deadline_fn = getattr(github_adapter, "request_deadline", None)

            def _call_with_deadline(fn, *args, **kwargs):
                ctx = deadline_fn(120.0) if callable(deadline_fn) else nullcontext()
                with ctx:
                    return fn(*args, **kwargs)

            try:
                review_prs = await asyncio.wait_for(
                    asyncio.to_thread(_call_with_deadline, list_reviews, github_user, repo=repo_name),
                    timeout=125.0,
                )
            except TypeError:
                from ghdcbot.adapters.github.rest import ReviewRequestList

                unscoped = await asyncio.wait_for(
                    asyncio.to_thread(_call_with_deadline, list_reviews, github_user),
                    timeout=125.0,
                )
                filtered = (
                    filter_prs_by_repo(unscoped, repo_name) if repo_name else list(unscoped)
                )
                review_prs = ReviewRequestList(
                    filtered,
                    incomplete=bool(getattr(unscoped, "incomplete", False)),
                )
        except Exception:
            logger.exception(
                "Failed to list review requests for /reviews",
                extra={
                    "github_user": github_user,
                    "discord_user_id": str(target_member.id),
                    "repo": repo_name,
                },
            )
            await interaction.followup.send(
                "❌ Error fetching review requests. Please try again later.",
                ephemeral=True,
            )
            return

        current_repo_filter = getattr(getattr(config, "github", None), "repos", None)
        if current_repo_filter is not None:
            filtered_rows = [
                row for row in review_prs if is_repo_allowed(current_repo_filter, str(row.get("repo") or ""))
            ]
        else:
            filtered_rows = list(review_prs)

        incomplete = getattr(review_prs, "incomplete", False)
        raw_api_base = getattr(getattr(config, "github", None), "api_base", None)
        embed_dict = build_review_queue_embed(
            reviews=filtered_rows,
            github_user=github_user,
            target_mention=target_member.mention,
            org=config.github.org,
            page=page_num,
            incomplete=incomplete,
            api_base=str(raw_api_base) if raw_api_base is not None else None,
        )
        embed = discord.Embed.from_dict(embed_dict)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @reviews_cmd.autocomplete("repo")
    async def reviews_repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        repo_filter = getattr(getattr(config, "github", None), "repos", None)
        configured_repos = [
            r for r in get_configured_repo_names(config) if is_repo_allowed(repo_filter, r)
        ]
        suggestions = filter_repo_suggestions(configured_repos, current)
        return [app_commands.Choice(name=r, value=r) for r in suggestions]

    @tree.command(
        name="issue",
        description="List recent open issues in the project channel or specified repository (excluding PRs)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        repo="Repository name (optional; auto-detected from channel or config if omitted)",
        limit="How many recent open issues to show (optional, default 10, max 50)",
        label="Only show issues with this label, e.g. good first issue (optional; comma-separate several)",
        unassigned="Only show issues that have no assignee (optional)",
    )
    @app_commands.checks.cooldown(1, 15.0)
    async def issue_cmd(
        interaction: discord.Interaction,
        repo: str | None = None,
        limit: app_commands.Range[int, 1, 50] = 10,
        label: str | None = None,
        unassigned: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        channel_id = interaction.channel_id
        channel_name = getattr(interaction.channel, "name", None)
        parent_channel_id = getattr(interaction.channel, "parent_id", None)
        parent_channel = getattr(interaction.channel, "parent", None)
        parent_channel_name = getattr(parent_channel, "name", None)
        resolved_repo, error_msg = resolve_repo_for_issue(
            config=config,
            channel_id=channel_id,
            channel_name=channel_name,
            repo=repo,
            parent_channel_id=parent_channel_id,
            parent_channel_name=parent_channel_name,
        )
        if error_msg or not resolved_repo:
            await interaction.followup.send(
                error_msg or "❌ Unable to determine repository.",
                ephemeral=True,
            )
            return

        effective_limit = clamp_issue_limit(limit)
        labels = normalize_issue_labels(label)
        filter_kwargs: dict[str, Any] = {}
        if labels:
            filter_kwargs["labels"] = labels
        if unassigned:
            filter_kwargs["unassigned"] = True
        logger.info(
            "/issue requested",
            extra={
                "repo": resolved_repo,
                "requested_limit": limit,
                "effective_limit": effective_limit,
                "labels": labels,
                "unassigned": unassigned,
                "user_id": str(interaction.user.id),
            },
        )

        try:
            list_issues = getattr(github_adapter, "list_repo_open_issues", None)
            if not callable(list_issues):
                await interaction.followup.send(
                    "❌ This GitHub adapter cannot list repository issues.",
                    ephemeral=True,
                )
                return
            raw_issues = await asyncio.to_thread(
                list_issues,
                config.github.org,
                resolved_repo,
                effective_limit,
                **filter_kwargs,
            )
        except Exception:
            logger.exception(
                "Failed to list issues for /issue",
                extra={"repo": resolved_repo, "user_id": str(interaction.user.id)},
            )
            await interaction.followup.send(
                "❌ Error fetching issues. Please try again later.",
                ephemeral=True,
            )
            return

        if raw_issues is None:
            await interaction.followup.send(
                "❌ Error fetching issues. Please try again later.",
                ephemeral=True,
            )
            return

        issues = filter_open_issues(raw_issues, limit=effective_limit)
        messages = await asyncio.to_thread(
            format_issue_list_messages,
            issues=issues,
            org=config.github.org,
            repo=resolved_repo,
            limit=effective_limit,
            storage=storage,
            label=labels,
            unassigned=unassigned,
        )
        for message in messages:
            await interaction.followup.send(
                message,
                ephemeral=True,
                suppress_embeds=True,
            )

    @issue_cmd.autocomplete("repo")
    async def issue_repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        choices = get_issue_repo_choices(config, current)
        logger.debug(
            "Autocomplete for issue repo: current=%r, count=%d",
            current,
            len(choices),
        )
        return choices

    @tree.command(
        name="recommend-issues",
        description="Find recent unassigned issues matching your skills in one repository",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        skills="Up to 5 comma-separated skills, e.g. Python, SQLite",
        level="Only include issues with a matching difficulty label",
        repo="Repository name (defaults to the current project)",
    )
    @app_commands.checks.cooldown(1, 15.0)
    async def recommend_issues_cmd(
        interaction: discord.Interaction,
        skills: app_commands.Range[str, 1, 100],
        repo: str | None = None,
        level: ExperienceLevel | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        async def reply(message: str) -> None:
            await interaction.followup.send(
                message,
                ephemeral=True,
                suppress_embeds=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

        terms = parse_skills(skills)
        if not 1 <= len(terms) <= 5:
            await reply("Enter 1 to 5 comma-separated skills, e.g. Python, SQLite.")
            return
        channel = interaction.channel
        project, error = resolve_repo_for_issue(
            config=config,
            channel_id=interaction.channel_id,
            channel_name=getattr(channel, "name", None),
            repo=repo,
            parent_channel_id=getattr(channel, "parent_id", None),
            parent_channel_name=getattr(getattr(channel, "parent", None), "name", None),
        )
        if error or not project:
            await reply(error or "Please specify a repository.")
            return
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", project) or project in {".", ".."}:
            await reply("Please use a repository name without the owner or URL.")
            return

        list_issues = getattr(github_adapter, "list_repo_open_issues", None)
        if not callable(list_issues):
            await reply("This GitHub adapter cannot list repository issues.")
            return
        org = config.github.org
        try:
            items = await asyncio.to_thread(
                list_issues, org, project, CANDIDATE_LIMIT, unassigned=True
            )
        except Exception:
            logger.exception("Could not fetch issues for /recommend-issues")
            items = None
        if items is None:
            await reply("Error fetching issues. Please try again later.")
            return

        results = await asyncio.to_thread(
            rank_issues, items, terms, level=level, limit=CANDIDATE_LIMIT
        )
        if not results:
            if level:
                await reply(
                    f"No recent unassigned issues in **{project}** matched your skills "
                    f"and the {level} filter. Try omitting `level` to include unlabeled issues."
                )
            else:
                await reply(f"No matching recent unassigned issues in **{project}**.")
            return
        scope = f"{project} ({level})" if level else project
        # Check all matches before taking five so linked issues do not displace other hits.
        candidates = {number for number, _, _ in results}
        node_ids = [
            item["node_id"]
            for item in items
            if item.get("number") in candidates and item.get("node_id")
        ]
        lookup = getattr(github_adapter, "linked_open_prs", None)
        linked = {}
        if node_ids and callable(lookup):
            try:
                response = await asyncio.to_thread(lookup, org, project, node_ids)
            except Exception:  # Optional adapter failures should not hide skill matches.
                logger.debug("Recommendation PR lookup unavailable", exc_info=True)
            else:
                if isinstance(response, dict):
                    linked = response
        results = [row for row in results if not linked.get(row[0])]
        if not results:
            await reply(f"All recent skill matches in **{scope}** have linked open PRs.")
            return

        lines = [f"**Skill matches in {scope}** · Check comments and linked PRs before starting."]
        if any(number not in linked for number, _, _ in results[:5]):
            lines.append("Some PR links could not be checked. Verify these issues on GitHub.")
        displayed = {number for number, _, _ in results[:5]}
        comment_ids = [
            item["node_id"]
            for item in items
            if item.get("number") in displayed and item.get("node_id") and item.get("comments")
        ]
        read_comments = getattr(github_adapter, "recent_issue_comments", None)
        claims = set()
        if comment_ids and callable(read_comments):
            try:
                recent = await asyncio.to_thread(read_comments, org, project, comment_ids)
            except Exception:  # Comments are advisory. Keep the ranked issues available.
                logger.debug("Recommendation comments unavailable", exc_info=True)
            else:
                if isinstance(recent, dict):
                    now = datetime.now(UTC)
                    claims = {
                        n for n, comments in recent.items()
                        if isinstance(comments, list) and has_recent_work_claim(comments, now)
                    }
        for number, title, matches in results[:5]:
            url = f"https://github.com/{org}/{project}/issues/{number}"
            safe_title = discord.utils.escape_markdown(title[:90], ignore_links=False)
            reason = discord.utils.escape_markdown(", ".join(matches), ignore_links=False)
            entry = f"[#{number}]({url}) {safe_title}\nMatched {reason}"
            if number in claims:
                entry += "\nPossible work in progress · Check recent comments."
            if len("\n\n".join([*lines, entry])) > 1900:
                break
            lines.append(entry)
        await reply("\n\n".join(lines))

    recommend_issues_cmd.autocomplete("repo")(issue_repo_autocomplete)

    @tree.command(
        name="who-is",
        description="Lookup a GitHub username to find their verified Discord account",
        guild=discord.Object(id=guild_id)
    )
    @app_commands.describe(github_username="GitHub username to look up, without @ (e.g. octocat)")
    async def who_is_cmd(interaction: discord.Interaction, github_username: str) -> None:
        await interaction.response.defer(ephemeral=True)
        github_username = github_username.strip().removeprefix("@").strip()
        max_age_days = None
        if getattr(config, "identity", None) is not None:
            max_age_days = getattr(config.identity, "verified_max_age_days", None)

        def _lookup_who_is() -> tuple[str | None, dict[str, Any]]:
            # Pass storage into the standalone resolve_github_to_discord helper function
            d_id = resolve_github_to_discord(storage, github_username)
            if not d_id:
                return None, {}
            get_status = getattr(storage, "get_identity_status", None)
            info: dict[str, Any] = {}
            if callable(get_status):
                try:
                    info = get_status(d_id, max_age_days=max_age_days) or {}
                except Exception:
                    info = {}
            return d_id, info

        discord_user_id, status_info = await asyncio.to_thread(_lookup_who_is)
        if discord_user_id:
            is_stale = status_info.get("is_stale", True) if status_info else True
            status_badge = "✅ Verified" if not is_stale else "⚠️ Verification may be outdated"
            await interaction.followup.send(
                f"GitHub user **{github_username}** is **{status_badge}** as Discord member <@{discord_user_id}>.",
                ephemeral=True
            )
        else:
            await interaction.followup.send(
                f"❌ GitHub user **{github_username}** is not linked or verified with any Discord account.",
                ephemeral=True
            )
        
    def command_permission_check(command_name: str, *, allow_all_by_default: bool = False):
        """Restrict slash commands via discord.command_permissions or legacy issue_assignees."""

        def check(interaction: discord.Interaction) -> bool:
            return slash_command_allowed(
                interaction, config, command_name, allow_all_by_default=allow_all_by_default
            )

        return check

    @tree.command(
        name=SLASH_CMD_HELP_LINK,
        description="Help a Discord member link GitHub (opens Start linking for them)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(contributor="Discord member who needs help linking GitHub")
    @app_commands.checks.cooldown(1, 15.0, key=lambda i: (i.guild_id, i.user.id))
    async def help_link_cmd(
        interaction: discord.Interaction, contributor: discord.Member
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        if contributor.bot:
            await interaction.followup.send(
                "❌ Cannot help link a bot account.",
                ephemeral=True,
            )
            return

        target_id = str(contributor.id)
        mentor_id = str(interaction.user.id)
        max_age_days = None
        if getattr(config, "identity", None) is not None:
            max_age_days = getattr(config.identity, "verified_max_age_days", None)

        session = help_link_sessions.create(
            mentor_discord_id=mentor_id,
            target_discord_id=target_id,
            ttl=HELP_LINK_SESSION_TTL,
        )
        view = HelpLinkStartView(
            service=service,
            storage=storage,
            target_discord_id=target_id,
            mentor_discord_id=mentor_id,
            session_id=session.session_id,
            profile_settings_url=profile_settings_url,
            verification_view_factory=IdentityVerificationView,
            build_verification_embed=build_identity_verification_embed,
            session_store=help_link_sessions,
            max_age_days=max_age_days,
            timeout=HELP_LINK_EXPIRY_SECONDS,
        )
        try:
            status = await deliver_help_link_prompt(
                interaction=interaction,
                contributor=contributor,
                mentor=interaction.user,
                view=view,
            )
        except Exception:
            help_link_sessions.clear_if_match(target_id, session.session_id)
            logger.exception("help-link delivery failed")
            await interaction.followup.send(
                "❌ Could not start linking help. Please try again.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(status, ephemeral=True)

    @client.event
    async def on_member_join(member: discord.Member) -> None:
        """Welcome DM with Start linking for new guild members (opt-in via config)."""
        if not welcome_dm_on_join:
            return
        if member.bot:
            return
        if member.guild is None or member.guild.id != guild_id:
            return

        max_age_days = None
        if getattr(config, "identity", None) is not None:
            max_age_days = getattr(config.identity, "verified_max_age_days", None)
        get_status = getattr(storage, "get_identity_status", None)
        if callable(get_status):
            try:
                status_info = await asyncio.to_thread(
                    get_status, str(member.id), max_age_days=max_age_days
                )
            except Exception:
                logger.exception(
                    "welcome-on-join: identity status lookup failed for %s", member.id
                )
                status_info = None
            skip = should_skip_welcome_for_identity(status_info)
            if skip:
                logger.info(
                    "welcome-on-join skipped for %s (%s)", member.id, skip
                )
                return

        org_label = getattr(config.discord, "welcome_org_label", None) or config.github.org
        session = help_link_sessions.create(
            mentor_discord_id=WELCOME_INITIATOR_ID,
            target_discord_id=str(member.id),
        )
        view = HelpLinkStartView(
            service=service,
            storage=storage,
            target_discord_id=str(member.id),
            mentor_discord_id=WELCOME_INITIATOR_ID,
            session_id=session.session_id,
            profile_settings_url=profile_settings_url,
            verification_view_factory=IdentityVerificationView,
            build_verification_embed=build_identity_verification_embed,
            session_store=help_link_sessions,
            max_age_days=max_age_days,
        )
        sent = await deliver_welcome_link_dm(
            member=member,
            view=view,
            org_label=str(org_label),
        )
        if not sent:
            help_link_sessions.clear_if_match(str(member.id), session.session_id)
            return
        logger.info(
            "welcome-on-join DM sent to %s (%s)",
            member.id,
            getattr(member, "name", "?"),
        )

    pr_preview_rate_limiter = PRPreviewRateLimiter()

    @client.event
    async def on_message(message: discord.Message) -> None:
        """Handle passive PR URL detection in configured channels."""
        # Ignore bot messages and DMs / other guilds
        if getattr(message.author, "bot", False):
            return
        msg_guild = getattr(message, "guild", None)
        if msg_guild is None or str(msg_guild.id) != str(guild_id):
            return

        # Check if passive detection is enabled
        pr_preview_channels = getattr(config.discord, "pr_preview_channels", None)
        if not pr_preview_channels:
            return

        # Check if message is in a configured channel
        channel_name = message.channel.name if hasattr(message.channel, "name") else None
        if channel_name not in pr_preview_channels:
            return

        # Extract capped, validated PR URLs scoped to configured org and repo filter
        content = message.content or ""
        configured_org = (getattr(config.github, "org", "") or "").strip().lower()
        repo_filter = getattr(config.github, "repos", None)
        candidates = [
            (owner, repo, pr_number)
            for owner, repo, pr_number in parse_pr_urls(content, limit=len(content))
            if configured_org
            and owner.lower() == configured_org
            and is_repo_allowed(repo_filter, repo)
        ][:MAX_PR_PREVIEW_URLS]
        if not candidates:
            return

        # Per-(channel, user) cooldown to prevent spam and API quota exhaustion
        channel_key = str(getattr(message.channel, "id", channel_name or ""))
        user_key = str(getattr(message.author, "id", ""))
        if not pr_preview_rate_limiter.allow(channel_key, user_key):
            return

        for owner, repo, pr_number in candidates:
            # Skip private repos before sending anything to Discord
            get_repo = getattr(github_adapter, "get_repository", None)
            if callable(get_repo):
                try:
                    repo_meta = await asyncio.to_thread(get_repo, owner, repo)
                    if isinstance(repo_meta, dict) and repo_meta.get("private") is True:
                        continue
                except Exception:
                    logger.debug(
                        "Skipping passive PR preview: repo visibility check failed",
                        extra={"owner": owner, "repo": repo},
                    )
                    continue

            # Fetch and send PR preview
            try:
                pr, reviews, ci_status, last_commit_time = await asyncio.to_thread(
                    fetch_pr_context, github_adapter, owner, repo, pr_number
                )
            except Exception:
                logger.exception(
                    "Failed to fetch PR context from message",
                    extra={"owner": owner, "repo": repo, "pr_number": pr_number},
                )
                continue

            if not pr:
                continue

            base_repo = (pr.get("base") or {}).get("repo") or {}
            if pr.get("private") is True or base_repo.get("private") is True:
                continue

            # Get Discord mention if author is linked (offload sync SQLite read)
            author_github = (pr.get("user") or {}).get("login", "")
            discord_mention = None
            if author_github:
                try:
                    discord_id = await asyncio.to_thread(
                        resolve_github_to_discord, storage, author_github
                    )
                    if discord_id:
                        discord_mention = f"<@{discord_id}>"
                except Exception:
                    logger.debug(
                        "Failed to resolve Discord mention for passive PR preview",
                        extra={"owner": owner, "repo": repo, "pr_number": pr_number},
                    )

            # Build and send embed with mentions disabled
            embed_dict = build_pr_embed(
                pr=pr,
                owner=owner,
                repo=repo,
                reviews=reviews,
                ci_status=ci_status,
                last_commit_time=last_commit_time,
                discord_mention=discord_mention,
            )

            embed = discord.Embed.from_dict(embed_dict)
            try:
                await message.channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception:
                logger.exception(
                    "Failed to send passive PR preview embed",
                    extra={"owner": owner, "repo": repo, "pr_number": pr_number},
                )
                continue

    @tree.command(
        name="pr-status",
        description="Show PR health: CI, CodeRabbit, conflicts, reviews for PRs or full repo dashboard",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        repo="Repository name (optional; auto-detected from config if omitted)",
        pr_number="Pull Request number (optional; checks specific PR if provided)",
    )
    @app_commands.checks.cooldown(1, 5.0)
    @app_commands.check(command_permission_check(SLASH_CMD_PR_STATUS, allow_all_by_default=True))
    async def pr_status_cmd(
        interaction: discord.Interaction,
        repo: str | None = None,
        pr_number: int | None = None,
    ) -> None:
        """Show health status of a pull request or all open PRs."""
        cleaned_repo = repo.strip() if repo and repo.strip() else None
        if cleaned_repo is not None:
            repo_filter = cfg_get(cfg_get(config, "github"), "repos")
            if not is_repo_allowed(repo_filter, cleaned_repo):
                await interaction.response.send_message(
                    f"❌ Repository **{cleaned_repo}** is not allowed by Gitcord configuration.",
                    ephemeral=True,
                )
                return

        if pr_number is not None:
            if pr_number <= 0:
                await interaction.response.send_message(
                    "❌ PR number must be a positive integer.", ephemeral=True
                )
                return
            user_id = interaction.user.id
            refusal = _claim_pr_status_fetch(user_id)
            if refusal:
                await interaction.response.send_message(refusal, ephemeral=True)
                return
            try:
                await interaction.response.defer(ephemeral=True)
                modal = PRStatusModal(cleaned_repo, config, github_adapter)
                await modal._lookup(interaction, pr_number, use_embed=True)
            finally:
                _release_pr_status_fetch(user_id)
            return

        repo_display = f"`{cleaned_repo}`" if cleaned_repo else "auto-detected repository"
        view = PRStatusView(cleaned_repo, config, github_adapter)
        initial_embed = build_pr_status_initial_embed(cleaned_repo, config.github.org)
        try:
            await interaction.response.send_message(
                embed=initial_embed,
                view=view,
                ephemeral=True,
            )
        except Exception:
            await interaction.response.send_message(
                f"Select an option for **{repo_display}** (or the org dashboard):",
                view=view,
                ephemeral=True,
            )
        try:
            view.message = await interaction.original_response()
        except Exception:
            logger.debug("Could not capture PRStatusView message for timeout edits", exc_info=True)

    @pr_status_cmd.autocomplete("repo")
    async def pr_status_repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        suggestions = await get_repo_suggestions(config, github_adapter, current)
        logger.debug(
            "Autocomplete for pr-status repo: current=%r, suggestions=%s",
            current,
            suggestions,
        )
        return [app_commands.Choice(name=r, value=r) for r in suggestions]

    @tree.command(
        name=SLASH_CMD_REPO_HEALTH,
        description="Show repository throughput, review/merge latency, and contributor retention",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        repo="Repository name (optional; shows org-wide metrics when omitted)",
        days="Lookback window in days (7-180, default 30)",
    )
    @app_commands.checks.cooldown(1, 10.0)
    @app_commands.check(command_permission_check(SLASH_CMD_REPO_HEALTH, allow_all_by_default=False))
    async def repo_health_cmd(
        interaction: discord.Interaction,
        repo: str | None = None,
        days: app_commands.Range[int, 7, 180] = 30,
    ) -> None:
        clean_repo = repo.strip() if isinstance(repo, str) and repo.strip() else None
        if clean_repo and not is_repo_allowed(getattr(config.github, "repos", None), clean_repo):
            await interaction.response.send_message(
                f"❌ Repository `{clean_repo}` is not allowed by Gitcord configuration.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        report = await asyncio.to_thread(
            compute_repo_health,
            storage,
            org=config.github.org,
            repo=clean_repo,
            days=days,
            repo_filter=getattr(config.github, "repos", None),
        )
        embed = discord.Embed.from_dict(format_repo_health_embed(report))
        await interaction.followup.send(embed=embed, ephemeral=True)

    @repo_health_cmd.autocomplete("repo")
    async def repo_health_repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        suggestions = await get_repo_suggestions(config, github_adapter, current)
        return [app_commands.Choice(name=r, value=r) for r in suggestions]

    @tree.command(
        name="sync",
        description="Sync GitHub events and send notifications (mentor-only)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.check(command_permission_check(SLASH_CMD_SYNC))
    async def sync_cmd(interaction: discord.Interaction) -> None:
        """Manually trigger run-once to sync GitHub events and send notifications."""
        await interaction.response.defer(ephemeral=True)
        if sync_lock.locked():
            await _deliver_sync_status(
                interaction,
                None,
                "⏳ A sync is already in progress. Please wait for it to finish.",
                log=logger,
            )
            return

        async with sync_lock:
            status_msg = None
            orchestrator = None
            try:
                # Build orchestrator and run once
                from ghdcbot.engine.orchestrator import Orchestrator

                github_adapter_for_sync = build_adapter(
                    config.runtime.github_adapter,
                    token=github_token,
                    org=config.github.org,
                    api_base=str(config.github.api_base),
                )
                discord_reader_for_sync = build_adapter(
                    config.runtime.discord_adapter,
                    token=config.discord.token,
                    guild_id=config.discord.guild_id,
                )
                github_writer_for_sync = build_adapter(
                    config.runtime.github_adapter,
                    token=github_token,
                    org=config.github.org,
                    api_base=str(config.github.api_base),
                )
                discord_writer_for_sync = build_adapter(
                    config.runtime.discord_adapter,
                    token=config.discord.token,
                    guild_id=config.discord.guild_id,
                )

                orchestrator = Orchestrator(
                    github_reader=github_adapter_for_sync,
                    github_writer=github_writer_for_sync,
                    discord_reader=discord_reader_for_sync,
                    discord_writer=discord_writer_for_sync,
                    storage=storage,
                    config=config,
                )

                status_msg = await interaction.followup.send(
                    "🔄 Syncing GitHub events and sending notifications...",
                    ephemeral=True,
                    wait=True,
                )

                # run_once() is synchronous and can take many minutes for large orgs; running it on
                # the event loop blocks Discord heartbeats and delays other slash commands (they
                # then hit "application did not respond"). Run it in a worker thread instead.
                active_orchestrator = orchestrator
                orchestrator = None

                def _run_sync_and_close() -> None:
                    try:
                        active_orchestrator.run_once()
                    finally:
                        active_orchestrator.close()

                await asyncio.to_thread(_run_sync_and_close)

                await _deliver_sync_status(
                    interaction,
                    status_msg,
                    "✅ Sync complete! Notifications sent for new GitHub events.",
                    log=logger,
                )
            except Exception as exc:
                logger.exception("Sync failed")
                if orchestrator is not None:
                    try:
                        await asyncio.to_thread(orchestrator.close)
                    except Exception:
                        logger.debug(
                            "Failed to close orchestrator after sync setup error",
                            exc_info=True,
                        )
                await _deliver_sync_status(
                    interaction,
                    status_msg,
                    f"❌ Sync failed: {exc}",
                    log=logger,
                )
            except asyncio.CancelledError:
                if orchestrator is not None:
                    orchestrator.close()
                raise

    pr_channel_group = app_commands.Group(
        name=PR_CHANNEL_COMMAND,
        description="Connect GitHub repos to Discord channels for PR and issue posts (mentor-only)",
    )
    all_org_repos_cache: list[str] = []
    all_org_repos_fetched_at: datetime | None = None

    def pr_channel_rule() -> str:
        return permission_rule_name(config, PR_CHANNEL_COMMAND, PR_CHANNEL_FALLBACK_COMMAND)

    async def deny_pr_channel(interaction: discord.Interaction) -> bool:
        """Send the permission-denied reply and return True when the member may not run it."""
        rule = pr_channel_rule()
        if slash_command_allowed(interaction, config, rule):
            return False
        await interaction.response.send_message(
            format_slash_command_permission_denied(config, PR_CHANNEL_COMMAND, rule_name=rule),
            ephemeral=True,
        )
        return True

    async def all_org_repo_names(*, force: bool = False) -> list[str]:
        """Every org repo (not just the allowlist), cached for an hour."""
        nonlocal all_org_repos_cache, all_org_repos_fetched_at
        now = datetime.now(UTC)
        fresh = (
            all_org_repos_fetched_at is not None
            and (now - all_org_repos_fetched_at).total_seconds() < 3600
        )
        if all_org_repos_cache and fresh and not force:
            return all_org_repos_cache
        list_repos = getattr(github_adapter, "list_all_org_repo_names", None)
        if not callable(list_repos):
            return all_org_repos_cache
        fetched = await asyncio.to_thread(list_repos)
        all_org_repos_cache = [r for r in fetched if isinstance(r, str)]
        all_org_repos_fetched_at = now
        return all_org_repos_cache

    async def pr_channel_repo_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not slash_command_allowed(interaction, config, pr_channel_rule()):
            return []
        try:
            names = await all_org_repo_names()
        except Exception as e:
            logger.error("Failed to fetch org repos for /pr-channel autocomplete: %s", e)
            return []
        base = routing_base_for(config)
        needle = current.strip().lower()
        return [
            app_commands.Choice(name=r, value=r)
            for r in names
            if needle in r.lower() and not is_repo_deny_listed(base, r)
        ][:25]

    async def pr_channel_routed_repo_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not slash_command_allowed(interaction, config, pr_channel_rule()):
            return []
        needle = current.strip().lower()
        try:
            routes = await asyncio.to_thread(load_channel_routes, storage)
        except Exception as e:
            logger.error("Failed to load channel routes for /pr-channel autocomplete: %s", e)
            return []
        return [
            app_commands.Choice(name=r, value=r)
            for r in routes
            if needle in r.lower()
        ][:25]

    async def resolve_route_target(
        interaction: discord.Interaction,
        channel: app_commands.AppCommandChannel | app_commands.AppCommandThread | None,
    ) -> tuple[Any | None, str | None]:
        """Resolve the target channel/thread and check the bot can post there."""
        guild = interaction.guild
        if guild is None or guild.id != guild_id:
            return None, "❌ Run this command inside the server."
        target_id = channel.id if channel is not None else interaction.channel_id
        if target_id is None:
            return None, "❌ Could not tell which channel to use. Pass the `channel` option."
        target = guild.get_channel_or_thread(int(target_id))
        if target is None:
            try:
                target = await guild.fetch_channel(int(target_id))
            except discord.NotFound:
                return None, "❌ That channel is not in this server."
            except discord.Forbidden:
                return None, "❌ I can't see that channel. Give me **View Channel** there and try again."
            except discord.HTTPException as exc:
                return None, f"❌ Could not load that channel: {exc}"
        if getattr(getattr(target, "guild", None), "id", None) != guild.id:
            return None, "❌ Pick a channel in this server."
        type_error = channel_type_error(getattr(target, "type", None))
        if type_error:
            return None, type_error
        if getattr(target, "locked", False):
            return None, f"❌ <#{target.id}> is locked, so I can't post there."
        try:
            perms = target.permissions_for(guild.me)
        except Exception:
            logger.warning("Could not compute bot permissions for channel %s", target.id, exc_info=True)
            return None, f"❌ Could not check my permissions in <#{target.id}>."
        missing = missing_bot_permissions(perms, is_thread=is_thread_channel_type(target.type))
        if missing:
            return None, (
                f"❌ I can't post in <#{target.id}>. Missing permission(s): **{', '.join(missing)}**."
            )
        return target, None

    @pr_channel_group.command(
        name="set",
        description="Post a repo's new PRs and issues to a channel or thread",
    )
    @app_commands.describe(
        repo="GitHub repository in the org",
        channel="Channel or thread to post in (default: this one)",
    )
    @app_commands.autocomplete(repo=pr_channel_repo_autocomplete)
    async def pr_channel_set_cmd(
        interaction: discord.Interaction,
        repo: str,
        channel: app_commands.AppCommandChannel | app_commands.AppCommandThread | None = None,
    ) -> None:
        if await deny_pr_channel(interaction):
            return
        await interaction.response.defer(ephemeral=True)

        target, error = await resolve_route_target(interaction, channel)
        if error:
            await interaction.followup.send(error, ephemeral=True)
            return

        try:
            canonical = resolve_org_repo_name(repo, await all_org_repo_names())
            if canonical is None:
                canonical = resolve_org_repo_name(repo, await all_org_repo_names(force=True))
        except Exception:
            logger.warning("Failed to list org repos for /pr-channel set", exc_info=True)
            await interaction.followup.send(
                "❌ Couldn't check the repo on GitHub right now. Try again in a minute.",
                ephemeral=True,
            )
            return
        if canonical is None:
            await interaction.followup.send(
                f"❌ **{repo.strip()}** is not an active repository in **{config.github.org}**.",
                ephemeral=True,
            )
            return

        base = routing_base_for(config)
        if is_repo_deny_listed(base, canonical):
            await interaction.followup.send(
                f"❌ **{canonical}** is on the `repos` deny list in `gitcord.yaml`, so Gitcord never "
                "scans it. Remove it from the deny list first.",
                ephemeral=True,
            )
            return

        channel_id = str(target.id)
        previous = await asyncio.to_thread(
            storage.set_repo_channel_route,
            canonical,
            channel_id,
            set_by_discord_id=str(interaction.user.id),
        )
        await asyncio.to_thread(apply_stored_channel_routes, config, storage)
        logger.info(
            "PR channel route set",
            extra={
                "repo": canonical,
                "channel_id": channel_id,
                "previous_channel_id": previous,
                "discord_user_id": str(interaction.user.id),
            },
        )
        await interaction.followup.send(
            format_set_reply(
                canonical,
                channel_id,
                previous_channel_id=previous,
                config_channel_id=config_channel_for(base, canonical),
            ),
            ephemeral=True,
        )

    @pr_channel_group.command(
        name="remove",
        description="Remove a repo's channel route set from Discord",
    )
    @app_commands.describe(repo="Repository whose Discord-set route to remove")
    @app_commands.autocomplete(repo=pr_channel_routed_repo_autocomplete)
    async def pr_channel_remove_cmd(interaction: discord.Interaction, repo: str) -> None:
        if await deny_pr_channel(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        requested = repo.strip()
        routes = await asyncio.to_thread(load_channel_routes, storage)
        routed = next(
            (r for r in routes if r.lower() == requested.lower()),
            requested,
        )
        removed = await asyncio.to_thread(
            storage.delete_repo_channel_route,
            routed,
            removed_by_discord_id=str(interaction.user.id),
        )
        await asyncio.to_thread(apply_stored_channel_routes, config, storage)
        if removed is not None:
            logger.info(
                "PR channel route removed",
                extra={
                    "repo": routed,
                    "channel_id": removed,
                    "discord_user_id": str(interaction.user.id),
                },
            )
        await interaction.followup.send(
            format_remove_reply(
                routed,
                removed_channel_id=removed,
                config_channel_id=config_channel_for(routing_base_for(config), routed),
            ),
            ephemeral=True,
        )

    @pr_channel_group.command(
        name="list",
        description="Show which repos post to this channel (or every route)",
    )
    @app_commands.describe(all_routes="Show every route grouped by channel")
    @app_commands.rename(all_routes="all")
    async def pr_channel_list_cmd(interaction: discord.Interaction, all_routes: bool = False) -> None:
        if await deny_pr_channel(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        routes = await asyncio.to_thread(apply_stored_channel_routes, config, storage)
        entries = build_route_entries(routing_base_for(config), routes)
        description = format_route_list(
            entries,
            channel_id=None if all_routes else str(interaction.channel_id),
        )
        embed = discord.Embed(
            title="PR channel routes",
            description=description,
            color=0x2F81F7,
        )
        embed.set_footer(text="config = gitcord.yaml · discord = set with /pr-channel")
        await interaction.followup.send(embed=embed, ephemeral=True)

    tree.add_command(pr_channel_group, guild=discord.Object(id=guild_id))

    ooo_group = app_commands.Group(
        name=SLASH_CMD_OOO,
        description="Manage your out-of-office availability for review routing",
    )

    @ooo_group.command(name="set", description="Mark yourself out of office for review assignments")
    @app_commands.describe(
        days="Number of days to stay out of office (1-90)",
        until="End date or UTC timestamp (YYYY-MM-DD or ISO-8601)",
        reason="Optional short note (max 120 chars)",
    )
    async def ooo_set_cmd(
        interaction: discord.Interaction,
        days: app_commands.Range[int, 1, 90] | None = None,
        until: str | None = None,
        reason: str | None = None,
    ) -> None:
        if not slash_command_allowed(
            interaction, config, SLASH_CMD_OOO, allow_all_by_default=True
        ):
            await interaction.response.send_message(
                "You do not have permission to use `/ooo`.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            unavailable_until = parse_ooo_duration(days=days, until=until)
            clean_reason = sanitize_ooo_reason(reason)
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        discord_id = str(interaction.user.id)
        github_user = await asyncio.to_thread(resolve_discord_to_github, storage, discord_id)
        if not github_user:
            await interaction.followup.send(
                "❌ Link and verify your GitHub account with `/link` and `/verify-link` before setting out-of-office status.",
                ephemeral=True,
            )
            return
        record = await asyncio.to_thread(
            storage.set_contributor_ooo,
            discord_id,
            github_user,
            unavailable_until,
            clean_reason,
        )
        audit_warning = ""
        append_audit = getattr(storage, "append_audit_event", None)
        if callable(append_audit):
            try:
                await asyncio.to_thread(
                    append_audit,
                    {
                        "actor_type": "discord_user",
                        "actor_id": discord_id,
                        "event_type": "contributor_ooo_set",
                        "context": {
                            "github_user": github_user,
                            "unavailable_until": record["unavailable_until"],
                            "reason": clean_reason,
                        },
                    },
                )
            except Exception:
                logger.warning(
                    "Failed to append audit event for /ooo set",
                    extra={"discord_user_id": discord_id},
                    exc_info=True,
                )
                audit_warning = "\n⚠️ Note: audit log write failed."
        routing_enabled = bool(
            getattr(getattr(config, "assignments", None), "workload_aware_review_routing", False)
        )
        routing_note = (
            ""
            if routing_enabled
            else "\nℹ️ Note: your OOO window is saved, but automatic OOO exclusion during review routing is disabled (`assignments.workload_aware_review_routing` is `false`)."
        )
        await interaction.followup.send(
            f"✅ {format_ooo_status_message(record)}{routing_note}{audit_warning}", ephemeral=True
        )

    @ooo_group.command(name="clear", description="Clear out-of-office status (maintainers can pass a user)")
    @app_commands.describe(user="Optional contributor whose OOO window to clear (maintainers/admins only)")
    async def ooo_clear_cmd(
        interaction: discord.Interaction, user: discord.Member | None = None
    ) -> None:
        if not slash_command_allowed(
            interaction, config, SLASH_CMD_OOO, allow_all_by_default=True
        ):
            await interaction.response.send_message(
                "You do not have permission to use `/ooo`.", ephemeral=True
            )
            return
        actor_id = str(interaction.user.id)
        target_id = str(user.id) if user is not None else actor_id
        if target_id != actor_id:
            perms = getattr(interaction.user, "guild_permissions", None)
            if not (perms and (perms.administrator or perms.manage_guild)):
                await interaction.response.send_message(
                    "❌ Only maintainers/admins can clear another contributor's out-of-office status.",
                    ephemeral=True,
                )
                return
        await interaction.response.defer(ephemeral=True)
        cleared = await asyncio.to_thread(storage.clear_contributor_ooo, target_id)
        if cleared:
            audit_warning = ""
            append_audit = getattr(storage, "append_audit_event", None)
            if callable(append_audit):
                try:
                    await asyncio.to_thread(
                        append_audit,
                        {
                            "actor_type": "discord_user",
                            "actor_id": actor_id,
                            "event_type": "contributor_ooo_cleared",
                            "context": {"target_discord_user_id": target_id},
                        },
                    )
                except Exception:
                    logger.warning(
                        "Failed to append audit event for /ooo clear",
                        extra={"discord_user_id": target_id},
                        exc_info=True,
                    )
                    audit_warning = "\n⚠️ Note: audit log write failed."
            target_label = f"<@{target_id}>'s" if target_id != actor_id else "your"
            await interaction.followup.send(
                f"✅ Cleared {target_label} out-of-office status.{audit_warning}",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                "No active out-of-office window found.", ephemeral=True
            )

    @ooo_group.command(name="status", description="Check your current out-of-office status")
    async def ooo_status_cmd(interaction: discord.Interaction) -> None:
        if not slash_command_allowed(
            interaction, config, SLASH_CMD_OOO, allow_all_by_default=True
        ):
            await interaction.response.send_message(
                "You do not have permission to use `/ooo`.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        record = await asyncio.to_thread(storage.get_contributor_ooo, str(interaction.user.id))
        routing_enabled = bool(
            getattr(getattr(config, "assignments", None), "workload_aware_review_routing", False)
        )
        routing_note = (
            ""
            if (record is None or routing_enabled)
            else "\nℹ️ Note: your OOO window is saved, but automatic OOO exclusion during review routing is disabled (`assignments.workload_aware_review_routing` is `false`)."
        )
        await interaction.followup.send(
            f"{format_ooo_status_message(record)}{routing_note}", ephemeral=True
        )

    tree.add_command(ooo_group, guild=discord.Object(id=guild_id))

    dynamic_repos_cache: list[str] = []
    dynamic_repos_last_fetched: datetime | None = None
    dynamic_issues_cache: dict[str, list[dict]] = {}
    dynamic_issues_last_fetched: dict[str, datetime] = {}
    _MAX_DYNAMIC_ISSUES_CACHE = 64

    def _evict_dynamic_issues_cache(limit: int = _MAX_DYNAMIC_ISSUES_CACHE) -> None:
        """Drop oldest issue-autocomplete cache entries when the map grows too large."""
        while len(dynamic_issues_cache) > limit:
            if not dynamic_issues_last_fetched:
                orphan = next(iter(dynamic_issues_cache), None)
                if orphan is None:
                    return
                dynamic_issues_cache.pop(orphan, None)
                continue
            oldest_repo = min(dynamic_issues_last_fetched, key=dynamic_issues_last_fetched.__getitem__)
            dynamic_issues_cache.pop(oldest_repo, None)
            dynamic_issues_last_fetched.pop(oldest_repo, None)

    async def assign_issue_repo_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if not slash_command_allowed(interaction, config, "assign-issue"):
            return []

        # Prefer configured allow-list / channel / role repos (already filtered).
        # In deny mode, repos.names are blocked repos — never suggest them directly.
        choices = get_issue_repo_choices(config, current)
        if choices:
            return choices

        nonlocal dynamic_repos_cache, dynamic_repos_last_fetched
        repos_config = getattr(config.github, "repos", None)
        now = datetime.now(UTC)
        if (
            not dynamic_repos_cache
            or not dynamic_repos_last_fetched
            or (now - dynamic_repos_last_fetched).total_seconds() > 3600
        ):
            try:
                list_repos = getattr(github_adapter, "list_org_repo_names", None)
                if not callable(list_repos):
                    return []
                fetched = await asyncio.to_thread(list_repos)
                dynamic_repos_cache = [
                    r for r in fetched if isinstance(r, str) and is_repo_allowed(repos_config, r)
                ]
                dynamic_repos_last_fetched = now
            except Exception as e:
                logger.error("Failed to fetch repos for autocomplete: %s", e)
                dynamic_repos_last_fetched = now

        return [
            app_commands.Choice(name=r, value=r)
            for r in dynamic_repos_cache
            if current.lower() in r.lower()
        ][:25]

    async def assign_issue_number_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        if not slash_command_allowed(interaction, config, "assign-issue"):
            return []
        repo = interaction.namespace.repo
        if not repo:
            return []

        owner = getattr(config.github, "org", "")
        if not owner:
            return []

        repo_filter = getattr(getattr(config, "github", None), "repos", None)
        if not is_repo_allowed(repo_filter, repo):
            return []

        now = datetime.now(UTC)
        last_fetched = dynamic_issues_last_fetched.get(repo)

        if not last_fetched or (now - last_fetched).total_seconds() > 60:
            try:
                def fetch_issues() -> list[dict]:
                    list_issues = getattr(github_adapter, "list_repo_open_issues", None)
                    if not callable(list_issues):
                        return []
                    raw = list_issues(owner, repo, limit=100)
                    if raw is None:
                        raise RuntimeError(f"Failed to fetch open issues for {owner}/{repo}")
                    return unassigned_open_issue_autocomplete_entries(raw)

                dynamic_issues_cache[repo] = await asyncio.to_thread(fetch_issues)
                dynamic_issues_last_fetched[repo] = now
            except Exception as e:
                logger.error("Failed to fetch open issues for autocomplete: %s", e)
                if repo not in dynamic_issues_cache:
                    dynamic_issues_cache[repo] = []
                dynamic_issues_last_fetched[repo] = now
            _evict_dynamic_issues_cache()

        choices = []
        for issue in dynamic_issues_cache.get(repo, []):
            name_str = f"#{issue['number']}: {issue['title']}"
            if len(name_str) > 100:
                name_str = name_str[:97] + "..."

            num_str = str(issue["number"])
            if current and current not in num_str and current.lower() not in name_str.lower():
                continue

            choices.append(app_commands.Choice(name=name_str, value=issue["number"]))
            if len(choices) >= 25:
                break
        return choices

    @tree.command(
        name="assign-issue",
        description="Assign a GitHub issue to up to 3 verified Discord users.",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        repo="Repository name to assign the issue in",
        issue_number="The GitHub issue number",
        assignee_1="First user to assign",
        assignee_2="Second user to assign (optional)",
        assignee_3="Third user to assign (optional)",
    )
    @app_commands.autocomplete(repo=assign_issue_repo_autocomplete, issue_number=assign_issue_number_autocomplete)
    async def assign_issue_cmd(
        interaction: discord.Interaction,
        repo: str,
        issue_number: int,
        assignee_1: discord.Member,
        assignee_2: discord.Member | None = None,
        assignee_3: discord.Member | None = None,
    ) -> None:
        if not slash_command_allowed(interaction, config, "assign-issue"):
            await interaction.response.send_message(
                format_slash_command_permission_denied(config, "assign-issue"), ephemeral=True
            )
            return

        if not getattr(config.github.permissions, "write", False):
            await interaction.response.send_message(
                "❌ GitHub write permissions are not enabled. Ask an admin to set "
                "`github.permissions.write: true` in config.",
                ephemeral=True,
            )
            return

        policy = _github_mutation_policy(config)
        mode_msg = _github_mode_blocked_message(policy)
        if mode_msg:
            await interaction.response.send_message(mode_msg, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        
        assignees = []
        seen_discord_ids: set[str] = set()
        for candidate in (assignee_1, assignee_2, assignee_3):
            if candidate is None:
                continue
            candidate_id = str(candidate.id)
            if candidate_id not in seen_discord_ids:
                seen_discord_ids.add(candidate_id)
                assignees.append(candidate)

        def _resolve_assign_targets() -> tuple[list[str], int | None]:
            resolved: list[str] = []
            for assignee in assignees:
                gh_name = resolve_discord_to_github(storage, str(assignee.id))
                if not gh_name:
                    return [], assignee.id
                resolved.append(gh_name)
            return resolved, None

        github_assignees, unlinked_assignee_id = await asyncio.to_thread(_resolve_assign_targets)
        if unlinked_assignee_id is not None:
            await interaction.followup.send(
                f"❌ User <@{unlinked_assignee_id}> has not linked their GitHub account.",
                ephemeral=True,
            )
            return

        owner = getattr(config.github, "org", "")
        if not owner:
            await interaction.followup.send("❌ GitHub organization not configured.", ephemeral=True)
            return

        repo_filter = getattr(getattr(config, "github", None), "repos", None)
        if not is_repo_allowed(repo_filter, repo):
            await interaction.followup.send(
                f"❌ Repository **{repo}** is not allowed by Gitcord configuration.",
                ephemeral=True,
            )
            return

        from ghdcbot.engine.issue_assignment import fetch_issue_context, build_assignment_confirmation_embed
        issue = await asyncio.to_thread(fetch_issue_context, github_adapter, owner, repo, issue_number)
        if not issue:
            await interaction.followup.send(f"❌ Could not find issue {owner}/{repo}#{issue_number}", ephemeral=True)
            return

        if issue.get("state") != "open":
            await interaction.followup.send(f"❌ Issue #{issue_number} is not open.", ephemeral=True)
            return

        if "pull_request" in issue:
            await interaction.followup.send(f"❌ #{issue_number} is a Pull Request, not an Issue.", ephemeral=True)
            return

        existing_assignees = issue.get("assignees", [])
        if existing_assignees:
            await interaction.followup.send(
                f"❌ Issue #{issue_number} is already assigned. Unassign first then assign again.", ephemeral=True
            )
            return

        embed_dict = build_assignment_confirmation_embed(
            issue=issue,
            owner=owner,
            repo=repo,
            current_assignee_github=None,
            current_assignee_discord=None,
            new_assignee_github=", ".join(github_assignees),
            new_assignee_discord=None,
            assignee_activity="Unknown",
            now=datetime.now(UTC),
        )

        view = IssueAssignmentView(
            github_adapter=github_adapter,
            owner=owner,
            repo=repo,
            issue_number=issue_number,
            storage=storage,
            discord_ids=[str(a.id) for a in assignees],
            initial_github_assignees=github_assignees,
            requester_id=interaction.user.id,
            policy=policy,
        )
        await interaction.followup.send(embed=discord.Embed.from_dict(embed_dict), view=view, ephemeral=True)

    ISSUE_LABELS = [
        app_commands.Choice(name="Bug", value="bug"),
        app_commands.Choice(name="Feature", value="feature"),
        app_commands.Choice(name="Enhancement", value="enhancement"),
        app_commands.Choice(name="Documentation", value="documentation"),
        app_commands.Choice(name="Question", value="question"),
    ]
    @tree.command(
        name="create-issue",
        description="Create a GitHub issue directly from Discord (verified users only)",
        guild=discord.Object(id=guild_id),
    )
    @app_commands.describe(
        repo="Repository name to create the issue in",
        title="Issue title (1-256 characters)",
        description="Optional issue description/body",
        label="Optional issue label",
    )

    @app_commands.choices(label=ISSUE_LABELS)

    async def create_issue_cmd(
        interaction: discord.Interaction,
        repo: str,
        title: str,
        description: str = "",
        label: str | None = None,
    ) -> None:
        if not slash_command_allowed(interaction, config, SLASH_CMD_CREATE_ISSUE, allow_all_by_default=True):
            await interaction.response.send_message(
                format_slash_command_permission_denied(config, SLASH_CMD_CREATE_ISSUE), ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        discord_user_id = str(interaction.user.id)
        
        # 1. Verify user
        from ghdcbot.core.modes import MutationPolicy
        from ghdcbot.engine.issue_creation import (
            _github_web_origin,
            build_created_issue_event,
            build_issue_created_embed,
            format_issue_creation_audit_context,
            validate_issue_params,
        )
        from ghdcbot.engine.notifications import send_issue_opened_channel_notification
        
        github_username = await asyncio.to_thread(
            resolve_discord_to_github, storage, discord_user_id
        )
        if not github_username:
            await interaction.followup.send(
                "❌ You must link your GitHub account first. Use `/link` and `/verify-link`.",
                ephemeral=True,
            )
            return
            
        # 2. Check write permissions and runtime mode
        if not getattr(config.github.permissions, "write", False):
            await interaction.followup.send(
                "❌ GitHub write permissions are not enabled. Ask an admin to set `github.permissions.write: true` in config.",
                ephemeral=True,
            )
            return

        policy = _github_mutation_policy(config)
        mode_msg = _github_mode_blocked_message(policy)
        if mode_msg:
            await interaction.followup.send(mode_msg, ephemeral=True)
            return
            
        # 3. Validate inputs
        org = (getattr(config.github, "org", "") or "").strip()
        repo = repo.strip()
        title = title.strip()
        ok, err_msg = validate_issue_params(title, repo, org)
        if not ok:
            await interaction.followup.send(f"❌ {err_msg}", ephemeral=True)
            return
            
        repo_filter = getattr(getattr(config, "github", None), "repos", None)
        if not is_repo_allowed(repo_filter, repo):
            await interaction.followup.send(
                f"❌ Repository **{repo}** is not allowed by Gitcord configuration.",
                ephemeral=True,
            )
            return

        # 4. Create issue
        label_list = [label] if label else None
        
        issue_data = await asyncio.to_thread(
            github_adapter.create_issue,
            org,
            repo,
            title,
            description,
            label_list,
        )
        
        if not issue_data:
            await interaction.followup.send(
                f"❌ Failed to create issue. Repository `{repo}` might not exist or bot lacks access.",
                ephemeral=True,
            )
            return
            
        # 5. Build embed
        embed_dict = build_issue_created_embed(
            issue_data,
            org,
            repo,
            github_username,
            discord_user_id,
            api_base=getattr(config.github, "api_base", None),
        )
        embed = discord.Embed.from_dict(embed_dict)
        
        # 6. Audit log
        append_audit = getattr(storage, "append_audit_event", None)
        if callable(append_audit):
            ctx = format_issue_creation_audit_context(
                org, repo, issue_data.get("number", 0), title, github_username, discord_user_id
            )
            try:
                await asyncio.to_thread(
                    append_audit,
                    {
                        "actor_type": "discord_user",
                        "actor_id": discord_user_id,
                        "event_type": "issue_created",
                        "context": ctx,
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                )
            except Exception as e:
                logger.error("Failed to append audit event for issue creation", exc_info=e)

        # 7. Post announcement embed to repo-mapped Discord channel and track for lifecycle edits
        issue_event = build_created_issue_event(
            issue_data,
            repo,
            github_username,
            fallback_title=title,
            fallback_labels=label_list,
        )
        if issue_event is not None:
            pr_open_channels = getattr(config.discord, "pr_open_channels", None) or {}
            notif_config = getattr(config.discord, "notifications", None)
            if (
                pr_open_channels
                and notif_config
                and notif_config.enabled
                and getattr(notif_config, "issue_opened", False)
            ):
                channel_policy = MutationPolicy(
                    mode=config.runtime.mode,
                    github_write_allowed=config.github.permissions.write,
                    discord_write_allowed=config.discord.permissions.write,
                )
                web_origin = _github_web_origin(getattr(config.github, "api_base", None))
                try:
                    posted = await asyncio.to_thread(
                        send_issue_opened_channel_notification,
                        issue_event,
                        storage,
                        discord_reader,
                        channel_policy,
                        notif_config,
                        pr_open_channels,
                        org,
                        github_web_origin=web_origin,
                    )
                    if not posted:
                        logger.info(
                            "Skipped channel announcement for /create-issue (repo=%s, issue=#%s, notifications_enabled=%s, mapped_repos=%s)",
                            repo,
                            issue_data.get("number"),
                            notif_config.enabled,
                            list(pr_open_channels.keys()),
                        )
                except Exception as e:
                    logger.warning(
                        "Failed to post created issue announcement to Discord channel",
                        exc_info=e,
                    )
            else:
                logger.info(
                    "Skipped channel announcement for /create-issue (repo=%s): pr_open_channels=%s, notifications_enabled=%s",
                    repo,
                    bool(pr_open_channels),
                    bool(notif_config and notif_config.enabled),
                )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @create_issue_cmd.autocomplete("repo")
    async def create_issue_repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if not slash_command_allowed(interaction, config, SLASH_CMD_CREATE_ISSUE, allow_all_by_default=True):
            return []
        discord_user_id = str(interaction.user.id)
        
        # Check permissions
        if not getattr(config.github.permissions, "write", False):
            return []
            
        # Check identity
        github_username = await asyncio.to_thread(
            resolve_discord_to_github, storage, discord_user_id
        )
        if not github_username:
            return []
            
        try:
            repo_names = await asyncio.to_thread(github_adapter.list_org_repo_names)
        except Exception:
            repo_names = []
            
        matches = [r for r in repo_names if current.lower() in r.lower()]
        return [
            app_commands.Choice(name=match, value=match)
            for match in matches[:25]
        ]


    @tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """Handle app command errors, including check failures."""
        await handle_app_command_error(interaction, error, config=config)

    register_social_commands(tree, guild_id, social_service)

    @client.event
    async def on_ready() -> None:
        synced = await tree.sync(guild=discord.Object(id=guild_id))
        cmd_names = [c.name for c in synced]
        logger.info("Bot ready; slash commands synced for guild %s: %s", guild_id, cmd_names)

    client.run(config.discord.token)


def _invalid_repo_name_error(repo_name: str) -> str | None:
    """Return an error message if repo_name is not a bare GitHub repository name."""
    if repo_name in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", repo_name):
        safe_repo = discord.utils.escape_markdown(repo_name)
        if len(safe_repo) > 100:
            safe_repo = safe_repo[:97].rstrip("\\") + "..."
        return (
            f"❌ Invalid repository name **{safe_repo}**. "
            "Enter only the repository name without the owner prefix."
        )
    return None


def main(config_path: str) -> None:
    """Entry point for running the bot (handles ConfigError)."""
    try:
        run_bot(config_path)
    except ConfigError as e:
        logging.getLogger("ghdcbot.bot").error("Config error: %s", e)
        raise SystemExit(1) from e
