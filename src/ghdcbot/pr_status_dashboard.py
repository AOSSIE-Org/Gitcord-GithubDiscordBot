"""Interactive Discord UI components and embed builders for ``/pr-status``."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import discord

from ghdcbot.engine.pr_status import (
    CI_EMOJI,
    CI_LABEL,
    HEALTH_EMOJI,
    HEALTH_LABEL,
    PR_STATUS_MAX_PRS,
    REVIEW_EMOJI,
    REVIEW_LABEL,
    PRHealthStatus,
    fetch_all_open_pr_health,
    format_all_pr_status,
    format_single_pr_status,
    sanitize_discord_title,
    sort_and_count_pr_statuses,
    truncate_text,
)

logger = logging.getLogger(__name__)

_HEALTH_COLORS = {
    "blocked": 0xED4245,
    "needs_attention": 0xFEE75C,
    "unavailable": 0xFEE75C,
    "safe_to_merge": 0x57F287,
}
_DEFAULT_COLOR = 0x5865F2
_DASHBOARD_FOOTER = "Gitcord • Select a PR from dropdown to inspect details"
_MAX_EMBED_DESC = 4000
_MAX_COMBINED_EMBED_CHARS = 5800
_MAX_EMBEDS_PER_MESSAGE = 10
_MAX_DROPDOWN_OPTIONS = 25


def _health_color(counts: dict[str, int]) -> int:
    for key in ("blocked", "needs_attention", "unavailable", "safe_to_merge"):
        if counts.get(key, 0) > 0:
            return _HEALTH_COLORS[key]
    return _DEFAULT_COLOR


def _pr_status_embed_kwargs(embeds: list[discord.Embed]) -> dict[str, Any]:
    if not embeds:
        return {}
    if len(embeds) == 1:
        return {"embed": embeds[0]}
    return {"embeds": embeds}


def build_pr_status_initial_embed(repo: str | None, org: str) -> discord.Embed:
    """Build the landing card embed for ``/pr-status`` before an action is chosen."""
    repo_display = f"`{repo}`" if repo else f"all `{org}` repositories"
    embed = discord.Embed(
        title="📋 Pull Request Health Monitor",
        description=(
            f"Select an option below to inspect open pull requests for **{repo_display}**.\n\n"
            "**Available Actions:**\n"
            "> • **📄 Show All Open PRs** — View interactive health dashboard with "
            "CI checks, reviews, and merge conflicts.\n"
            "> • **🔍 Check Specific PR** — Look up detailed status and diagnostics "
            "for a single pull request."
        ),
        color=_DEFAULT_COLOR,
    )
    embed.add_field(
        name="⚡ Health Insights",
        value=(
            "> • Real-time CI check runs\n"
            "> • Review approval & changes tracking\n"
            "> • Merge conflict detection\n"
            "> • CodeRabbit pending comments"
        ),
        inline=False,
    )
    embed.set_footer(text=f"Gitcord • {org} • Click a button below to get started")
    return embed


def _format_embed_entry_block(status: PRHealthStatus) -> list[str]:
    """Build the two markdown lines representing one PR inside the dashboard embed."""
    health_emoji = HEALTH_EMOJI.get(status.health_indicator, "❓")
    ci_emoji = CI_EMOJI.get(status.ci_status, "❓")
    detail_chips = [f"`CI: {ci_emoji}`"]

    if status.data_unavailable and status.review_state == "unknown":
        detail_chips.append("`Review: ⚠️ Unavailable`")
    elif status.review_state == "approved":
        detail_chips.append("`Review: ✅ Approved`")
    elif status.review_state == "changes_requested":
        detail_chips.append("`Review: 🔄 Changes requested`")
    elif status.review_state == "awaiting_review":
        detail_chips.append("`Review: ⏳ Awaiting`")
    else:
        detail_chips.append("`Review: 💬 Comment`")

    if status.mergeable is False:
        detail_chips.append("`⚠️ Conflicts`")
    elif status.mergeable is True:
        detail_chips.append("`Mergeable: ✅`")

    if status.data_unavailable:
        detail_chips.append("`CodeRabbit: unavailable`")
    elif status.has_coderabbit_comments:
        detail_chips.append(f"`🐰 CodeRabbit: {status.coderabbit_comment_count} pending`")
    if status.is_draft:
        detail_chips.append("`Draft`")

    title_text = truncate_text(sanitize_discord_title(status.title), 60)
    repo_pr = f"{status.repo}#{status.number}"
    link_md = f"[{repo_pr}](<{status.html_url}>)" if status.html_url else repo_pr
    author_chip = f"`@{status.author}` • " if status.author else ""

    return [
        f"{health_emoji} **{link_md}** — {title_text}",
        f"> {author_chip}{' '.join(detail_chips)}\n",
    ]


def _format_showing_line(
    org: str,
    *,
    total: int,
    overall_total: int,
    filter_health: str | None,
    has_all_counts: bool,
    visible_start: int,
    visible_end: int,
    visible_count: int,
    force_range: bool = False,
) -> str:
    """Build the dashboard header line reflecting the actually rendered PR slice."""
    if visible_count == 0 and not force_range:
        return f"Showing **0** of **{overall_total}** open pull requests across **{org}**"

    is_partial = force_range or visible_count < total or visible_start > 1
    if has_all_counts and filter_health:
        if is_partial:
            return (
                f"Showing **{visible_start}–{visible_end}** of **{total}** matching "
                f"(**{overall_total}** total open) across **{org}**"
            )
        return (
            f"Showing **{visible_count}** matching "
            f"(**{overall_total}** total open) across **{org}**"
        )
    if filter_health:
        if is_partial:
            return (
                f"Showing **{visible_start}–{visible_end}** of **{total}** matching "
                f"across **{org}**"
            )
        return f"Showing **{visible_count}** of **{total}** open pull requests across **{org}**"
    if is_partial:
        return (
            f"Showing **{visible_start}–{visible_end}** of **{total}** "
            f"open pull requests across **{org}**"
        )
    return f"Showing **{visible_count}** of **{total}** open pull requests across **{org}**"


def _build_pr_status_embeds_full(
    statuses: list[PRHealthStatus],
    org: str,
    skip: int = 0,
    total: int = 0,
    filter_health: str | None = None,
    display_skip: int = 0,
    *,
    all_counts: dict[str, int] | None = None,
    total_all: int | None = None,
    partial_loaded: int | None = None,
    load_failed: bool = False,
) -> tuple[list[discord.Embed], int, int]:
    """Build dashboard embeds honoring Discord's per-embed and combined char limits.

    When ``all_counts`` and ``total_all`` are provided, summary counts and headers
    reflect the complete open-PR set while ``statuses`` holds the current page slice.
    Returns ``(embeds, entries_shown, omitted_this_page)``.
    """
    _, page_counts, filtered = sort_and_count_pr_statuses(statuses, filter_health=filter_health)
    counts = all_counts if all_counts is not None else page_counts
    overall_total = total_all if total_all is not None else total
    color = _health_color(counts)

    title = "📊 PR Status Dashboard"
    if filter_health:
        label = HEALTH_LABEL.get(filter_health, filter_health)
        title += f" • Filtered: {label}"

    probe_showing_line = _format_showing_line(
        org,
        total=total,
        overall_total=overall_total,
        filter_health=filter_health,
        has_all_counts=(all_counts is not None),
        visible_start=skip + display_skip + 1,
        visible_end=max(skip + display_skip + 1, skip + len(filtered)),
        visible_count=len(filtered),
        force_range=bool(filtered),
    )

    desc_lines = [probe_showing_line]
    summary_parts = []
    if counts["blocked"] > 0:
        summary_parts.append(f"🔴 **{counts['blocked']}** blocked")
    if counts["needs_attention"] > 0:
        summary_parts.append(f"🟡 **{counts['needs_attention']}** attention")
    if counts["safe_to_merge"] > 0:
        summary_parts.append(f"🟢 **{counts['safe_to_merge']}** safe")
    if counts["draft"] > 0:
        summary_parts.append(f"⬜ **{counts['draft']}** draft")
    if counts.get("unavailable", 0) > 0:
        summary_parts.append(f"⚠️ **{counts['unavailable']}** unavailable")
    if summary_parts:
        desc_lines.append(" • ".join(summary_parts))
    if partial_loaded is not None and overall_total > partial_loaded:
        if load_failed:
            desc_lines.append(
                f"⚠️ *Loaded **{partial_loaded}** of **{overall_total}** open PRs — "
                "failed to load remaining PRs; counts and filters are partial. "
                "Use **Refresh** to retry.*"
            )
        else:
            desc_lines.append(
                f"⏳ *Loaded **{partial_loaded}** of **{overall_total}** open PRs — "
                "counts and filters are partial until loading completes.*"
            )
    desc_lines.append("")

    if not filtered:
        filter_label = HEALTH_LABEL.get(filter_health, filter_health) if filter_health else ""
        if overall_total == 0:
            desc_lines.append("*No open pull requests found.*")
        elif filter_health:
            desc_lines.append(f"*No open PRs currently matching filter '{filter_label}'.*")
        else:
            desc_lines.append(
                f"*No PRs in range (skip={skip}, total={total}). "
                "Use **Show All Open PRs** to restart.*"
            )
        embed = discord.Embed(title=title, description="\n".join(desc_lines), color=color)
        embed.set_footer(text=_DASHBOARD_FOOTER)
        return [embed], 0, 0

    cont_suffix = " (cont.)"
    title_len = len(title)
    cont_title_len = len(title) + len(cont_suffix)
    footer_len = len(_DASHBOARD_FOOTER)

    def _combined_chars(descs: list[str], next_desc: str) -> int:
        all_descs = descs + [next_desc]
        return (
            sum(
                (cont_title_len if idx > 0 else title_len) + len(d)
                for idx, d in enumerate(all_descs)
            )
            + footer_len
        )

    display_filtered = filtered[display_skip:] if display_skip > 0 else filtered
    entry_blocks = [_format_embed_entry_block(s) for s in display_filtered]

    embed_descs: list[str] = []
    current_lines: list[str] = list(desc_lines)
    entries_shown = 0

    for block in entry_blocks:
        block_text = "\n".join(block)
        candidate = "\n".join(current_lines + block)

        if current_lines and len(candidate) > _MAX_EMBED_DESC:
            if len(embed_descs) >= _MAX_EMBEDS_PER_MESSAGE - 1:
                break
            sealed = "\n".join(current_lines)
            if _combined_chars(embed_descs + [sealed], block_text) > _MAX_COMBINED_EMBED_CHARS:
                break
            embed_descs.append(sealed)
            current_lines = list(block)
            entries_shown += 1
        else:
            if _combined_chars(embed_descs, candidate) > _MAX_COMBINED_EMBED_CHARS:
                break
            current_lines = list(current_lines) + block if current_lines else list(block)
            entries_shown += 1

    omitted_next_page = total - (skip + len(statuses))
    omitted_this_page = len(display_filtered) - entries_shown

    notice: str | None = None
    if omitted_this_page > 0:
        notice = (
            f"*…{omitted_this_page} more PR(s) on this page not shown. "
            "Use **More ▶** below to view them.*"
        )
    elif omitted_next_page > 0:
        notice = f"*…and {omitted_next_page} more. Use **Next** below to paginate.*"

    if notice:
        candidate_with_notice = "\n".join(current_lines + [notice])
        if len(candidate_with_notice) <= _MAX_EMBED_DESC and (
            _combined_chars(embed_descs, candidate_with_notice) <= _MAX_COMBINED_EMBED_CHARS
        ):
            current_lines = list(current_lines) + [notice]
        elif (
            len(embed_descs) < _MAX_EMBEDS_PER_MESSAGE - 1
            and _combined_chars(embed_descs + ["\n".join(current_lines)], notice)
            <= _MAX_COMBINED_EMBED_CHARS
        ):
            embed_descs.append("\n".join(current_lines))
            current_lines = [notice]

    if current_lines:
        embed_descs.append("\n".join(current_lines))
    if not embed_descs:
        embed_descs = ["\n".join(desc_lines)]

    actual_showing_line = _format_showing_line(
        org,
        total=total,
        overall_total=overall_total,
        filter_health=filter_health,
        has_all_counts=(all_counts is not None),
        visible_start=skip + display_skip + 1,
        visible_end=skip + display_skip + entries_shown,
        visible_count=entries_shown,
    )
    if embed_descs[0].startswith(probe_showing_line):
        embed_descs[0] = actual_showing_line + embed_descs[0][len(probe_showing_line) :]

    embeds: list[discord.Embed] = []
    total_parts = len(embed_descs)
    for idx, desc in enumerate(embed_descs):
        part_title = title if idx == 0 else f"{title}{cont_suffix}"
        embed = discord.Embed(title=part_title, description=desc, color=color)
        if idx == total_parts - 1:
            embed.set_footer(text=_DASHBOARD_FOOTER)
        embeds.append(embed)

    return embeds, entries_shown, omitted_this_page


def build_pr_status_embeds(
    statuses: list[PRHealthStatus],
    org: str,
    skip: int = 0,
    total: int = 0,
    filter_health: str | None = None,
    display_skip: int = 0,
    *,
    all_counts: dict[str, int] | None = None,
    total_all: int | None = None,
) -> list[discord.Embed]:
    """Build dashboard embeds for the current server and display page."""
    embeds, _, _ = _build_pr_status_embeds_full(
        statuses,
        org,
        skip=skip,
        total=total,
        filter_health=filter_health,
        display_skip=display_skip,
        all_counts=all_counts,
        total_all=total_all,
    )
    return embeds


def build_pr_status_embed(
    statuses: list[PRHealthStatus],
    org: str,
    skip: int = 0,
    total: int = 0,
    filter_health: str | None = None,
) -> discord.Embed:
    """Build the primary dashboard card embed for PR status."""
    return build_pr_status_embeds(
        statuses, org, skip=skip, total=total, filter_health=filter_health
    )[0]


def build_single_pr_embed(
    status: PRHealthStatus,
    org: str,
    *,
    footer_text: str = "Gitcord • Use 'Back to Dashboard' to return",
) -> discord.Embed:
    """Build a detailed health card embed for a single pull request."""
    color = _HEALTH_COLORS.get(status.health_indicator, _DEFAULT_COLOR)
    health_label = HEALTH_LABEL.get(status.health_indicator, "Unknown")
    safe_title = sanitize_discord_title(status.title)

    embed = discord.Embed(
        title=f"📋 PR Health: {status.repo}#{status.number}",
        url=status.html_url if status.html_url else None,
        description=f"**{truncate_text(safe_title, 80)}**",
        color=color,
    )
    if status.repo:
        embed.set_author(name=f"{org}/{status.repo}", url=f"https://github.com/{org}/{status.repo}")
    embed.add_field(
        name="👤 Author",
        value=f"`@{status.author}`" if status.author else "`Unknown`",
        inline=True,
    )
    embed.add_field(name="📊 Health", value=f"**{health_label}**", inline=True)
    embed.add_field(name="State", value=f"`{status.state.capitalize()}`", inline=True)

    if status.state not in ("merged", "closed"):
        ci_emoji = CI_EMOJI.get(status.ci_status, "❓")
        ci_label = CI_LABEL.get(status.ci_status, "Unknown")
        embed.add_field(name="CI Status", value=f"{ci_emoji} {ci_label}", inline=True)

        rev_emoji = REVIEW_EMOJI.get(status.review_state, "❓")
        rev_label = (
            "Unavailable (read failed or incomplete)"
            if status.data_unavailable and status.review_state == "unknown"
            else REVIEW_LABEL.get(status.review_state, "Unknown")
        )
        rev_detail = rev_label
        if status.approved_count > 0:
            rev_detail += (
                f" ({status.approved_count} approval{'s' if status.approved_count != 1 else ''})"
            )
        if status.changes_requested_count > 0:
            rev_detail += (
                f" ({status.changes_requested_count} change request"
                f"{'s' if status.changes_requested_count != 1 else ''})"
            )
        embed.add_field(name="Reviews", value=f"{rev_emoji} {rev_detail}", inline=True)

        if status.mergeable is False:
            merge_str = "⚠️ Conflicts"
        elif status.mergeable is True:
            merge_str = "✅ Yes"
        else:
            merge_str = "❓ Unknown"
        embed.add_field(name="Mergeable", value=merge_str, inline=True)

        if status.data_unavailable:
            cr_str = "⚠️ Unavailable (review/thread data incomplete)"
        elif status.has_coderabbit_comments:
            cr_str = (
                f"🟡 {status.coderabbit_comment_count} suggestion"
                f"{'s' if status.coderabbit_comment_count != 1 else ''} pending"
            )
        else:
            cr_str = "✅ No pending suggestions"
        embed.add_field(name="CodeRabbit", value=cr_str, inline=True)

        if status.is_draft:
            embed.add_field(name="Draft", value="📝 Yes", inline=True)

    embed.set_footer(text=footer_text)
    return embed


async def send_single_pr_status(
    interaction: discord.Interaction,
    status: PRHealthStatus,
    org: str,
) -> None:
    """Send a single-PR embed response, falling back to plain text on failure."""
    embed = build_single_pr_embed(status, org, footer_text="Gitcord • PR Health")
    view = discord.ui.View()
    if status.html_url:
        view.add_item(
            discord.ui.Button(
                label="Open on GitHub",
                url=status.html_url,
                style=discord.ButtonStyle.link,
                emoji="🔗",
            )
        )
    try:
        kwargs: dict[str, Any] = {"embed": embed, "ephemeral": True}
        if view.children:
            kwargs["view"] = view
        await interaction.followup.send(**kwargs)
    except Exception:
        logger.debug("Single-PR embed send failed; falling back to plain text", exc_info=True)
        message = format_single_pr_status(status, org)
        await interaction.followup.send(message, ephemeral=True, suppress_embeds=True)


async def _edit_interaction_with_fallback(
    interaction: discord.Interaction,
    *,
    view: discord.ui.View,
    embeds: list[discord.Embed],
    fallback_messages: list[str],
    continuation_owner: PRStatusView | None = None,
) -> None:
    """Edit an interaction message with embeds, falling back to plain text on failure."""
    owner = continuation_owner
    if owner is None:
        if isinstance(view, PRStatusView):
            owner = view
        elif isinstance(view, PRDetailView):
            owner = view.parent_view

    embed_kwargs = _pr_status_embed_kwargs(embeds)
    try:
        await interaction.response.edit_message(content="", view=view, **embed_kwargs)
    except Exception:
        first_msg = fallback_messages[0] if fallback_messages else ""
        await interaction.response.edit_message(content=first_msg, embeds=[], view=view)
        if owner is not None:
            await owner._sync_fallback_continuations(interaction, fallback_messages[1:])
        else:
            for extra in fallback_messages[1:]:
                try:
                    await interaction.followup.send(extra, ephemeral=True, suppress_embeds=True)
                except Exception:
                    logger.debug("Failed to send overflow text fallback chunk", exc_info=True)
        return

    if owner is not None and owner._fallback_continuations:
        await owner._sync_fallback_continuations(interaction, [])


def _default_claim_fetch(user_id: Any) -> str | None:
    from ghdcbot import bot as bot_module

    return bot_module._claim_pr_status_fetch(user_id)


def _default_release_fetch(user_id: Any) -> None:
    from ghdcbot import bot as bot_module

    bot_module._release_pr_status_fetch(user_id)


def _default_modal(repo: str | None, config: Any, github_adapter: Any) -> discord.ui.Modal:
    from ghdcbot import bot as bot_module

    return bot_module.PRStatusModal(repo, config, github_adapter)


class PRDetailView(discord.ui.View):
    """View displayed when drilling into a single PR's health breakdown."""

    def __init__(
        self, status: PRHealthStatus, parent_view: PRStatusView, timeout: float = 300.0
    ) -> None:
        super().__init__(timeout=timeout)
        self.status = status
        self.parent_view = parent_view

        if status.html_url:
            self.add_item(
                discord.ui.Button(
                    label="Open on GitHub",
                    url=status.html_url,
                    style=discord.ButtonStyle.link,
                    emoji="🔗",
                    row=0,
                )
            )

    @discord.ui.button(
        label="Back to Dashboard", style=discord.ButtonStyle.primary, emoji="⬅️", row=0
    )
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._on_back(interaction)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        target = self.parent_view
        if target.is_finished():
            target = target._clone_live()
        target._owns_message = True
        target._build_components()
        embeds, messages = target._render_dashboard_payload()
        await _edit_interaction_with_fallback(
            interaction,
            view=target,
            embeds=embeds,
            fallback_messages=messages,
        )


class PRSelectDropdown(discord.ui.Select):
    """Dropdown menu to inspect health details for a PR on the current dashboard page."""

    def __init__(self, pr_view: PRStatusView, options: list[discord.SelectOption]) -> None:
        super().__init__(
            placeholder="🔍 Select a PR to inspect health details...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )
        self.pr_view = pr_view

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            raw = self.values[0]
            repo, sep, num_str = raw.rpartition(":")
            if not sep:
                return
            selected_num = int(num_str)
        except (ValueError, IndexError):
            return

        matched = next(
            (s for s in self.pr_view.statuses if s.repo == repo and s.number == selected_num),
            None,
        )
        if not matched:
            await interaction.response.send_message(
                "❌ PR not found in current view.", ephemeral=True
            )
            return

        org = self.pr_view.config.github.org
        embed = build_single_pr_embed(matched, org)
        detail_content = format_single_pr_status(matched, org)
        detail_view = PRDetailView(matched, self.pr_view)
        self.pr_view._owns_message = False
        await _edit_interaction_with_fallback(
            interaction,
            view=detail_view,
            embeds=[embed],
            fallback_messages=[detail_content],
        )


class PRStatusView(discord.ui.View):
    """Interactive Discord view for ``/pr-status`` pagination, filtering, and PR drill-down."""

    def __init__(
        self,
        repo: str | None,
        config: Any,
        github_adapter: Any,
        timeout: float = 300.0,
        *,
        claim_fetch: Callable[[Any], str | None] | None = None,
        release_fetch: Callable[[Any], None] | None = None,
        modal_factory: Callable[[str | None, Any, Any], discord.ui.Modal] | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.repo = repo
        self.config = config
        self.github_adapter = github_adapter
        self.skip = 0
        self.total = 0
        self.statuses: list[PRHealthStatus] = []
        self.active_filter: str | None = None
        self.display_skip = 0
        self._display_history: list[int] = []
        self._fallback_continuations: list[Any] = []
        self._loaded_count = 0
        self._is_loading_more = False
        self._load_incomplete = False
        self._load_failed = False
        self._load_generation = 0
        self._load_task: asyncio.Task[None] | None = None
        self._open_pr_snapshot: list[dict] = []
        self._open_pr_snapshot_initialized = False
        self._active_claim_users: set[Any] = set()
        self._owns_message = True
        self.message: discord.Message | None = None
        self._claim_fetch = claim_fetch or _default_claim_fetch
        self._release_fetch = release_fetch or _default_release_fetch
        self._modal_factory = modal_factory or _default_modal
        self._build_components()

    def _add_action_button(
        self,
        *,
        label: str,
        style: discord.ButtonStyle,
        callback: Callable[[discord.Interaction], Any],
        row: int,
        emoji: str | None = None,
        custom_id: str | None = None,
        disabled: bool = False,
    ) -> None:
        btn = discord.ui.Button(
            label=label,
            style=style,
            emoji=emoji,
            custom_id=custom_id,
            disabled=disabled,
            row=row,
        )
        btn.callback = callback  # type: ignore[method-assign]
        self.add_item(btn)

    def _get_page_context(
        self,
    ) -> tuple[dict[str, int], list[PRHealthStatus], list[PRHealthStatus], int]:
        """Compute full-set counts, filtered PRs, current page slice, and overall total."""
        _, counts, filtered = sort_and_count_pr_statuses(
            self.statuses, filter_health=self.active_filter
        )
        filtered_total = len(filtered)
        if filtered_total == 0:
            self.skip = 0
        elif self.skip >= filtered_total:
            self.skip = ((filtered_total - 1) // PR_STATUS_MAX_PRS) * PR_STATUS_MAX_PRS
        page_slice = filtered[self.skip : self.skip + PR_STATUS_MAX_PRS]
        return counts, filtered, page_slice, max(self.total, len(self.statuses))

    def _get_display_slice(
        self, page_statuses: list[PRHealthStatus], entries_shown: int
    ) -> list[PRHealthStatus]:
        """Slice ``page_statuses`` to the window rendered on the current display page."""
        display_slice = (
            page_statuses[self.display_skip :] if self.display_skip > 0 else page_statuses
        )
        if entries_shown > 0:
            display_slice = display_slice[:entries_shown]
        return display_slice

    def _partial_state(self) -> tuple[int | None, bool]:
        """Return ``(partial_loaded, load_failed)`` when results are incomplete."""
        if (self._is_loading_more or self._load_incomplete) and self._loaded_count < self.total:
            return self._loaded_count, self._load_failed
        return None, False

    def _build_components(self) -> None:
        self.clear_items()

        if not self.statuses:
            self._add_action_button(
                label="Show All Open PRs",
                style=discord.ButtonStyle.primary,
                emoji="📄",
                row=0,
                callback=lambda i: self.show_all(i),
            )
            self._add_action_button(
                label="Check Specific PR",
                style=discord.ButtonStyle.secondary,
                emoji="🔍",
                row=0,
                callback=lambda i: self.specific_pr(i),
            )
            self._add_action_button(
                label="Next page",
                style=discord.ButtonStyle.secondary,
                emoji="➡️",
                custom_id="pr_status_next_page",
                disabled=(self.total <= 0 or (self.skip + PR_STATUS_MAX_PRS) >= self.total),
                row=0,
                callback=lambda i: self.next_page(i),
            )
            return

        org = self.config.github.org
        counts, filtered, page_statuses, total_all = self._get_page_context()
        filtered_total = len(filtered)
        partial_loaded, load_failed = self._partial_state()
        _, entries_shown, omitted_this_page = _build_pr_status_embeds_full(
            page_statuses,
            org,
            skip=self.skip,
            total=filtered_total,
            filter_health=self.active_filter,
            display_skip=self.display_skip,
            all_counts=counts,
            total_all=total_all,
            partial_loaded=partial_loaded,
            load_failed=load_failed,
        )

        # Align dropdown options with the entries rendered on the current display page.
        display_slice = self._get_display_slice(page_statuses, entries_shown)
        dropdown_items = display_slice[:_MAX_DROPDOWN_OPTIONS]
        if dropdown_items:
            options = [
                discord.SelectOption(
                    label=f"#{s.number}: {truncate_text(sanitize_discord_title(s.title), 40)}",
                    value=f"{s.repo}:{s.number}",
                    description=truncate_text(
                        f"{s.repo} · {REVIEW_LABEL.get(s.review_state, s.review_state)}",
                        50,
                    ),
                    emoji=HEALTH_EMOJI.get(s.health_indicator, "❓"),
                )
                for s in dropdown_items
            ]
            self.add_item(PRSelectDropdown(self, options))

        # Row 1: Health filter buttons (max 5 per Discord ActionRow)
        filter_specs: list[tuple[str, str | None, str, discord.ButtonStyle, int]] = [
            ("All", None, "📋", discord.ButtonStyle.primary, len(self.statuses)),
            ("Blocked", "blocked", "🔴", discord.ButtonStyle.danger, counts["blocked"]),
            (
                "Attention",
                "needs_attention",
                "🟡",
                discord.ButtonStyle.primary,
                counts["needs_attention"],
            ),
            ("Safe", "safe_to_merge", "🟢", discord.ButtonStyle.success, counts["safe_to_merge"]),
            ("Draft", "draft", "⬜", discord.ButtonStyle.primary, counts["draft"]),
        ]
        for label_prefix, health_key, emoji, active_style, count in filter_specs:
            if health_key is not None and count <= 0:
                continue
            is_active = self.active_filter == health_key
            self._add_action_button(
                label=f"{label_prefix} ({count})",
                style=active_style if is_active else discord.ButtonStyle.secondary,
                emoji=emoji,
                row=1,
                callback=lambda i, hk=health_key: self._apply_filter(i, hk),
            )

        # Row 2: Action & filtered-set pagination buttons
        self._add_action_button(
            label="Refresh",
            style=discord.ButtonStyle.secondary,
            emoji="🔄",
            row=2,
            callback=lambda i: self._send_dashboard(i, skip=self.skip),
        )
        self._add_action_button(
            label="Custom PR #",
            style=discord.ButtonStyle.secondary,
            emoji="🔍",
            row=2,
            callback=lambda i: self.specific_pr(i),
        )
        self._add_action_button(
            label="Prev",
            style=discord.ButtonStyle.secondary,
            emoji="⬅️",
            disabled=(self.skip <= 0),
            row=2,
            callback=lambda i: self._show_page(
                i, skip=max(0, self.skip - PR_STATUS_MAX_PRS)
            ),
        )
        self._add_action_button(
            label="Next",
            style=discord.ButtonStyle.secondary,
            emoji="➡️",
            custom_id="pr_status_next_page",
            disabled=(
                filtered_total <= 0 or (self.skip + PR_STATUS_MAX_PRS) >= filtered_total
            ),
            row=2,
            callback=lambda i: self.next_page(i),
        )

        # Row 3: Display-level pagination when combined Discord char budget cuts entries
        if self.display_skip > 0:
            self._add_action_button(
                label="◀ Prev (page)",
                style=discord.ButtonStyle.secondary,
                row=3,
                callback=lambda i, shown=entries_shown: self._step_display_back(i, shown),
            )
        if omitted_this_page > 0:
            self._add_action_button(
                label=f"More ▶ ({omitted_this_page} hidden)",
                style=discord.ButtonStyle.secondary,
                row=3,
                callback=lambda i, shown=entries_shown: self._step_display_forward(i, shown),
            )

    def _render_dashboard_payload(self) -> tuple[list[discord.Embed], list[str]]:
        org = self.config.github.org
        counts, filtered, page_statuses, total_all = self._get_page_context()
        filtered_total = len(filtered)
        partial_loaded, load_failed = self._partial_state()
        embeds, entries_shown, omitted_this_page = _build_pr_status_embeds_full(
            page_statuses,
            org,
            skip=self.skip,
            total=filtered_total,
            filter_health=self.active_filter,
            display_skip=self.display_skip,
            all_counts=counts,
            total_all=total_all,
            partial_loaded=partial_loaded,
            load_failed=load_failed,
        )
        display_statuses = self._get_display_slice(page_statuses, entries_shown)
        messages = format_all_pr_status(
            display_statuses,
            org,
            skip=self.skip + self.display_skip,
            total=filtered_total,
            filter_health=self.active_filter,
            all_counts=counts,
            total_all=total_all,
            omitted_on_page=omitted_this_page,
            partial_loaded=partial_loaded,
            load_failed=load_failed,
        )
        if not messages:
            messages = ["📋 **PR Status Dashboard**\n\nNo open PRs found."]
        return embeds, messages

    async def _show_page(self, interaction: discord.Interaction, *, skip: int) -> None:
        """Paginate across the already-fetched filtered PR set without re-fetching."""
        self.skip = max(0, skip)
        self.display_skip = 0
        self._display_history.clear()
        self._build_components()
        embeds, messages = self._render_dashboard_payload()
        await _edit_interaction_with_fallback(
            interaction, view=self, embeds=embeds, fallback_messages=messages
        )

    async def _apply_filter(self, interaction: discord.Interaction, health_key: str | None) -> None:
        if health_key is None:
            self.active_filter = None
        else:
            self.active_filter = None if self.active_filter == health_key else health_key
        self.skip = 0
        self.display_skip = 0
        self._display_history.clear()
        self._build_components()
        embeds, messages = self._render_dashboard_payload()
        await _edit_interaction_with_fallback(
            interaction, view=self, embeds=embeds, fallback_messages=messages
        )

    async def _step_display_forward(
        self, interaction: discord.Interaction, entries_shown: int
    ) -> None:
        self._display_history.append(self.display_skip)
        await self._show_display_page(interaction, self.display_skip + max(1, entries_shown))

    async def _step_display_back(
        self, interaction: discord.Interaction, entries_shown: int
    ) -> None:
        prev_skip = (
            self._display_history.pop()
            if self._display_history
            else max(0, self.display_skip - max(1, entries_shown))
        )
        await self._show_display_page(interaction, prev_skip)

    async def _sync_fallback_continuations(
        self,
        interaction: discord.Interaction,
        extras: list[str],
    ) -> None:
        """Update, prune, or append overflow fallback messages to avoid stale chunks."""
        existing = self._fallback_continuations
        new_tracked: list[Any] = []

        for idx, chunk in enumerate(extras):
            if idx < len(existing):
                msg = existing[idx]
                edit_fn = getattr(msg, "edit", None)
                if callable(edit_fn):
                    try:
                        await edit_fn(content=chunk)
                        new_tracked.append(msg)
                        continue
                    except Exception:
                        logger.debug(
                            "Failed to edit continuation fallback message", exc_info=True
                        )
            try:
                sent = await interaction.followup.send(
                    chunk, ephemeral=True, suppress_embeds=True, wait=True
                )
                if sent is not None:
                    new_tracked.append(sent)
            except Exception:
                logger.debug("Failed to send overflow text fallback chunk", exc_info=True)

        for stale in existing[len(extras) :]:
            delete_fn = getattr(stale, "delete", None)
            deleted = False
            if callable(delete_fn):
                try:
                    await delete_fn()
                    deleted = True
                except Exception:
                    logger.debug(
                        "Could not delete stale continuation fallback message", exc_info=True
                    )
            if not deleted:
                edit_fn = getattr(stale, "edit", None)
                if callable(edit_fn):
                    try:
                        await edit_fn(content="*(Superseded by updated PR status view.)*")
                    except Exception:
                        logger.debug(
                            "Could not clear stale continuation fallback message", exc_info=True
                        )

        self._fallback_continuations = new_tracked

    async def _show_display_page(
        self, interaction: discord.Interaction, new_display_skip: int
    ) -> None:
        """Re-render the dashboard embed at a different ``display_skip`` without re-fetching."""
        self.display_skip = max(0, new_display_skip)
        self._build_components()
        embeds, messages = self._render_dashboard_payload()
        await _edit_interaction_with_fallback(
            interaction, view=self, embeds=embeds, fallback_messages=messages
        )

    async def _send_dashboard(self, interaction: discord.Interaction, *, skip: int) -> None:
        user_id = interaction.user.id
        refusal = self._claim_fetch(user_id)
        if refusal:
            await interaction.response.send_message(refusal, ephemeral=True)
            return
        self._active_claim_users.add(user_id)
        try:
            await interaction.response.defer(ephemeral=True)
            await self._fetch_and_send_dashboard(interaction, skip=skip)
        finally:
            if user_id in self._active_claim_users:
                self._active_claim_users.discard(user_id)
                self._release_fetch(user_id)

    def _cancel_background_load(self) -> None:
        self._load_generation += 1
        task = self._load_task
        self._load_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _load_remaining_batches(
        self,
        interaction: discord.Interaction,
        *,
        generation: int,
        start_skip: int,
        coderabbit_logins: list[str] | None,
    ) -> None:
        """Fetch remaining PR health batches and update the dashboard with progress."""
        next_skip = start_skip
        seen = {(s.repo, s.number) for s in self.statuses}
        try:
            while generation == self._load_generation and next_skip < self.total:
                try:
                    batch, total = await asyncio.to_thread(
                        fetch_all_open_pr_health,
                        self.github_adapter,
                        self.config.github.org,
                        coderabbit_logins,
                        PR_STATUS_MAX_PRS,
                        next_skip,
                        self.repo,
                        self._open_pr_snapshot,
                        True,
                    )
                except Exception:
                    logger.warning(
                        "Failed to load PR health batch",
                        extra={"skip": next_skip, "repo": self.repo},
                        exc_info=True,
                    )
                    if generation == self._load_generation:
                        self._is_loading_more = False
                        self._load_incomplete = next_skip < self.total
                        self._load_failed = True
                        self._build_components()
                        await self._refresh_rendered_message(interaction)
                    break

                if generation != self._load_generation:
                    return

                self.total = max(self.total, total)
                for status in batch:
                    key = (status.repo, status.number)
                    if key not in seen:
                        seen.add(key)
                        self.statuses.append(status)

                if len(self.statuses) >= self.total:
                    next_skip = self.total
                else:
                    next_skip = min(self.total, next_skip + PR_STATUS_MAX_PRS)

                self._loaded_count = next_skip
                self._load_incomplete = next_skip < self.total
                self._is_loading_more = next_skip < self.total
                self._load_failed = False
                self._build_components()
                await self._refresh_rendered_message(interaction)
        except asyncio.CancelledError:
            return
        finally:
            if generation == self._load_generation:
                self._is_loading_more = False
                if self._load_task is asyncio.current_task():
                    self._load_task = None

    def _clone_live(self) -> PRStatusView:
        """Return a fresh, non-expired copy preserving current dashboard state."""
        cloned = PRStatusView(
            self.repo,
            self.config,
            self.github_adapter,
            timeout=self.timeout if self.timeout is not None else 300.0,
            claim_fetch=self._claim_fetch,
            release_fetch=self._release_fetch,
            modal_factory=self._modal_factory,
        )
        cloned.skip = self.skip
        cloned.total = self.total
        cloned.statuses = list(self.statuses)
        cloned.active_filter = self.active_filter
        cloned.display_skip = self.display_skip
        cloned._display_history = list(self._display_history)
        cloned._fallback_continuations = list(self._fallback_continuations)
        cloned._loaded_count = self._loaded_count
        cloned._is_loading_more = False
        cloned._load_incomplete = self._load_incomplete or (
            self._is_loading_more and self._loaded_count < self.total
        )
        cloned._load_failed = self._load_failed
        cloned.message = self.message
        cloned._owns_message = True
        return cloned

    async def _refresh_rendered_message(self, interaction: discord.Interaction) -> None:
        """Best-effort edit of the dashboard message after a background batch completes."""
        if not self._owns_message or self.message is None:
            return
        edit_fn = getattr(self.message, "edit", None)
        if not callable(edit_fn):
            return
        embeds, messages = self._render_dashboard_payload()
        embed_kwargs = _pr_status_embed_kwargs(embeds)
        try:
            await edit_fn(content="", view=self, **embed_kwargs)
            if self._fallback_continuations:
                await self._sync_fallback_continuations(interaction, [])
        except Exception:
            first_msg = messages[0] if messages else ""
            try:
                await edit_fn(content=first_msg, embeds=[], view=self)
                await self._sync_fallback_continuations(interaction, messages[1:])
            except Exception:
                logger.debug("Could not update dashboard during batch load", exc_info=True)

    async def _fetch_and_send_dashboard(
        self, interaction: discord.Interaction, *, skip: int
    ) -> None:
        self._cancel_background_load()
        generation = self._load_generation
        self._open_pr_snapshot = []
        self._open_pr_snapshot_initialized = False

        notification_config = getattr(self.config.discord, "notifications", None)
        coderabbit_logins = (
            getattr(notification_config, "coderabbit_bot_logins", None)
            if notification_config
            else None
        )

        try:
            statuses, total = await asyncio.to_thread(
                fetch_all_open_pr_health,
                self.github_adapter,
                self.config.github.org,
                coderabbit_logins,
                PR_STATUS_MAX_PRS,
                0,
                self.repo,
                self._open_pr_snapshot,
                self._open_pr_snapshot_initialized,
            )
        except Exception:
            logger.exception("Failed to fetch initial open PR health batch")
            await interaction.followup.send(
                "❌ Error fetching PR dashboard. Please try again later.",
                ephemeral=True,
            )
            return

        if generation != self._load_generation:
            return
        self._open_pr_snapshot_initialized = True

        initial_loaded = total if len(statuses) >= total else min(total, PR_STATUS_MAX_PRS)
        self.skip = skip
        self.total = total
        self.statuses = list(statuses)
        self._loaded_count = initial_loaded
        self._is_loading_more = initial_loaded < total
        self._load_incomplete = initial_loaded < total
        self._load_failed = False
        self.display_skip = 0
        self._display_history.clear()
        self._build_components()

        embeds, messages = self._render_dashboard_payload()
        first_msg = messages[0]
        embed_kwargs = _pr_status_embed_kwargs(embeds)

        updated = False
        used_text_fallback = False
        edit_orig = getattr(interaction, "edit_original_response", None)
        if callable(edit_orig):
            try:
                await edit_orig(content="", view=self, **embed_kwargs)
                updated = True
            except Exception:
                logger.debug(
                    "edit_original_response with embeds failed, trying fallback", exc_info=True
                )

        if not updated:
            try:
                await interaction.followup.send(view=self, ephemeral=True, **embed_kwargs)
            except Exception:
                await interaction.followup.send(
                    first_msg, view=self, ephemeral=True, suppress_embeds=True
                )
                used_text_fallback = True

        get_orig = getattr(interaction, "original_response", None)
        if callable(get_orig):
            try:
                self.message = await get_orig()
            except Exception:
                logger.debug("Could not capture PRStatusView original_response", exc_info=True)

        if used_text_fallback:
            await self._sync_fallback_continuations(interaction, messages[1:])
        elif self._fallback_continuations:
            await self._sync_fallback_continuations(interaction, [])

        if self._is_loading_more:
            user_id = getattr(getattr(interaction, "user", None), "id", None)
            task = asyncio.create_task(
                self._load_remaining_batches(
                    interaction,
                    generation=generation,
                    start_skip=initial_loaded,
                    coderabbit_logins=coderabbit_logins,
                )
            )
            self._load_task = task
            if user_id is not None and user_id in self._active_claim_users:
                self._active_claim_users.discard(user_id)
                task.add_done_callback(lambda _t, uid=user_id: self._release_fetch(uid))

    async def show_all(
        self, interaction: discord.Interaction, button: discord.ui.Button | None = None
    ) -> None:
        self.active_filter = None
        await self._send_dashboard(interaction, skip=0)

    async def next_page(
        self, interaction: discord.Interaction, button: discord.ui.Button | None = None
    ) -> None:
        if self.statuses:
            await self._show_page(interaction, skip=self.skip + PR_STATUS_MAX_PRS)
        else:
            await self._send_dashboard(interaction, skip=self.skip + PR_STATUS_MAX_PRS)

    async def specific_pr(
        self, interaction: discord.Interaction, button: discord.ui.Button | None = None
    ) -> None:
        await interaction.response.send_modal(
            self._modal_factory(self.repo, self.config, self.github_adapter)
        )

    async def on_timeout(self) -> None:
        self._cancel_background_load()
        for item in self.children:
            if hasattr(item, "disabled"):
                item.disabled = True
        if not self._owns_message or self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except Exception:
            logger.debug("Could not disable PRStatusView after timeout", exc_info=True)
