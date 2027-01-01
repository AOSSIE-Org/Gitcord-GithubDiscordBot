from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from ghdcbot.engine.pr_status import PRHealthStatus
from ghdcbot.pr_status_dashboard import (
    _HEALTH_COLORS,
    PRDetailView,
    PRSelectDropdown,
    PRStatusView,
    _pr_status_embed_kwargs,
    build_pr_status_embed,
    build_pr_status_embeds,
    build_single_pr_embed,
)

# Combined Discord limit across all embeds in one message payload.
_DISCORD_COMBINED_LIMIT = 6000


def _make_health(
    *,
    ci_status: str = "passing",
    mergeable: bool | None = True,
    review_state: str = "approved",
    approved_count: int = 1,
    changes_requested_count: int = 0,
    has_coderabbit_comments: bool = False,
    coderabbit_comment_count: int = 0,
    is_draft: bool = False,
    repo: str = "my-repo",
    number: int = 7,
    title: str = "Test PR",
    author: str = "contributor",
    html_url: str | None = None,
    data_unavailable: bool = False,
) -> PRHealthStatus:
    return PRHealthStatus(
        repo=repo,
        number=number,
        title=title,
        author=author,
        html_url=html_url or f"https://github.com/org/{repo}/pull/{number}",
        ci_status=ci_status,
        mergeable=mergeable,
        review_state=review_state,
        approved_count=approved_count,
        changes_requested_count=changes_requested_count,
        has_coderabbit_comments=has_coderabbit_comments,
        coderabbit_comment_count=coderabbit_comment_count,
        is_draft=is_draft,
        state="open",
        data_unavailable=data_unavailable,
    )


def _combined_chars(embeds: list[discord.Embed]) -> int:
    """Mirror of Discord's combined character count for a message payload."""
    return sum(
        len(e.title or "") + len(e.description or "") + (len(e.footer.text) if e.footer else 0)
        for e in embeds
    )


def _verbose_statuses(count: int = 25) -> list[PRHealthStatus]:
    return [
        _make_health(
            repo=f"very-long-repository-name-{i}",
            number=i * 100,
            title=f"Feature implementation with substantial description for module #{i}",
            author=f"lead-senior-developer-account-{i}",
            ci_status="failing" if i % 2 == 0 else "passing",
            review_state="changes_requested" if i % 2 == 0 else "approved",
            mergeable=(i % 3 != 0),
            has_coderabbit_comments=True,
            coderabbit_comment_count=i + 1,
            is_draft=(i % 4 == 0),
        )
        for i in range(count)
    ]


def test_build_pr_status_embeds_single_embed() -> None:
    statuses = [
        _make_health(number=1, title="PR 1"),
        _make_health(number=2, title="PR 2"),
    ]
    embeds = build_pr_status_embeds(statuses, "org", skip=0, total=2)
    assert len(embeds) == 1
    embed = embeds[0]
    assert len(embed.description) <= 4096
    assert "PR 1" in embed.description
    assert "PR 2" in embed.description
    assert embed.footer.text == "Gitcord • Select a PR from dropdown to inspect details"

    single = build_pr_status_embed(statuses, "org", skip=0, total=2)
    assert single.title == embed.title
    assert single.description == embed.description


def test_unknown_mergeable_not_safe_to_merge_in_embeds() -> None:
    from ghdcbot.pr_status_dashboard import build_single_pr_embed

    pr = _make_health(
        ci_status="passing",
        mergeable=None,
        review_state="approved",
        has_coderabbit_comments=False,
    )

    dashboard = build_pr_status_embed([pr], "org", skip=0, total=1)
    assert dashboard.color is not None
    assert dashboard.color.value == 0xFEE75C
    assert "safe" not in (dashboard.description or "").lower()
    assert "attention" in (dashboard.description or "").lower()

    detail = build_single_pr_embed(pr, "org")
    assert detail.color is not None
    assert detail.color.value == 0xFEE75C
    fields = {f.name: f.value for f in detail.fields}
    assert "Safe to Merge" not in fields["📊 Health"]
    assert "Needs Attention" in fields["📊 Health"]
    assert fields["Mergeable"] == "❓ Unknown"


def test_build_pr_status_embeds_respects_combined_6000_char_limit() -> None:
    """25 verbose PRs must produce a payload whose combined chars stay <= 6000."""
    statuses = _verbose_statuses(25)
    embeds = build_pr_status_embeds(statuses, "org", skip=0, total=50)

    total_chars = _combined_chars(embeds)
    assert total_chars <= _DISCORD_COMBINED_LIMIT

    for i, e in enumerate(embeds):
        assert len(e.description or "") <= 4096, f"Embed {i} description exceeded 4096"

    assert len(embeds) <= 10
    assert embeds[0].title == "📊 PR Status Dashboard"
    for e in embeds[1:]:
        assert e.title == "📊 PR Status Dashboard (cont.)"

    assert embeds[-1].footer.text == "Gitcord • Select a PR from dropdown to inspect details"
    for e in embeds[:-1]:
        assert not getattr(e.footer, "text", None)

    all_descriptions = "\n".join(e.description or "" for e in embeds)
    assert "More ▶" in all_descriptions
    shown_count = sum(1 for s in statuses if f"{s.repo}#{s.number}" in all_descriptions)
    assert f"Showing **1–{shown_count}** of **50**" in embeds[0].description


def test_embed_kwargs_helper() -> None:
    e1 = discord.Embed(title="1")
    e2 = discord.Embed(title="2")

    assert _pr_status_embed_kwargs([]) == {}
    assert _pr_status_embed_kwargs([e1]) == {"embed": e1}
    assert _pr_status_embed_kwargs([e1, e2]) == {"embeds": [e1, e2]}


@pytest.mark.asyncio
async def test_dropdown_options_aligned_with_displayed_entries() -> None:
    statuses = [_make_health(repo=f"repo-{i}", number=i, title=f"PR {i}") for i in range(25)]
    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView("org", cfg, MagicMock())
    view.statuses = statuses
    view.total = 25
    view._build_components()

    dropdown = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    option_values = [opt.value for opt in dropdown.options]
    assert len(option_values) == 25
    assert all(":" in val for val in option_values)

    embeds = build_pr_status_embeds(statuses, "org", skip=0, total=25)
    all_descriptions = "\n".join(e.description or "" for e in embeds)
    for val in option_values:
        repo, _, num_str = val.partition(":")
        assert f"{repo}#{num_str}" in all_descriptions


@pytest.mark.asyncio
async def test_dropdown_selects_correct_pr_when_numbers_duplicate_across_repos() -> None:
    """Two repos sharing PR #42 must resolve to distinct PR objects via dropdown callback."""
    pr_a = _make_health(repo="repo-alpha", number=42, title="Alpha PR", ci_status="failing")
    pr_b = _make_health(repo="repo-beta", number=42, title="Beta PR", review_state="approved")
    statuses = [pr_a, pr_b]

    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView(None, cfg, MagicMock())
    view.statuses = statuses
    view.total = 2
    view._build_components()

    dropdown = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    values = [opt.value for opt in dropdown.options]
    assert values == ["repo-alpha:42", "repo-beta:42"]

    # Selecting repo-alpha:42 displays Alpha PR
    dropdown._values = ["repo-alpha:42"]
    interaction_a = MagicMock()
    interaction_a.response.edit_message = AsyncMock()
    await dropdown.callback(interaction_a)
    kwargs_a = interaction_a.response.edit_message.call_args.kwargs
    assert isinstance(kwargs_a["view"], PRDetailView)
    assert kwargs_a["view"].status is pr_a
    assert "repo-alpha#42" in kwargs_a["embed"].title

    # Selecting repo-beta:42 displays Beta PR
    dropdown._values = ["repo-beta:42"]
    interaction_b = MagicMock()
    interaction_b.response.edit_message = AsyncMock()
    await dropdown.callback(interaction_b)
    kwargs_b = interaction_b.response.edit_message.call_args.kwargs
    assert isinstance(kwargs_b["view"], PRDetailView)
    assert kwargs_b["view"].status is pr_b
    assert "repo-beta#42" in kwargs_b["embed"].title


def test_single_and_split_embed_kwargs_combined_limit() -> None:
    statuses = [_make_health(repo="my-repo", number=1)]
    embeds = build_pr_status_embeds(statuses, "org", skip=0, total=1)
    kwargs = _pr_status_embed_kwargs(embeds)
    assert "embed" in kwargs and "embeds" not in kwargs

    verbose = _verbose_statuses(25)
    embeds_all = build_pr_status_embeds(verbose, "org", skip=0, total=25)
    assert _combined_chars(embeds_all) <= _DISCORD_COMBINED_LIMIT
    for e in embeds_all:
        assert len(e.description or "") <= 4096

    embeds_filtered = build_pr_status_embeds(
        verbose, "org", skip=0, total=25, filter_health="blocked"
    )
    assert _combined_chars(embeds_filtered) <= _DISCORD_COMBINED_LIMIT


@pytest.mark.asyncio
async def test_display_pagination_forward_and_back_round_trip() -> None:
    """Display More ▶ and ◀ Prev (page) must reach cut entries and return cleanly."""
    statuses = _verbose_statuses(25)
    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView(None, cfg, MagicMock())
    view.statuses = statuses
    view.total = 25
    view._build_components()

    embeds_first = build_pr_status_embeds(statuses, "org", skip=0, total=25, display_skip=0)
    all_first = "\n".join(e.description or "" for e in embeds_first)
    shown_first = {f"{s.repo}#{s.number}" for s in statuses if f"{s.repo}#{s.number}" in all_first}
    assert len(shown_first) < len(statuses), "Expected combined char limit to split verbose PRs"

    more_btn = next(
        c for c in view.children if isinstance(c, discord.ui.Button) and "More ▶" in (c.label or "")
    )
    interaction_fwd = MagicMock()
    interaction_fwd.response.edit_message = AsyncMock()
    await more_btn.callback(interaction_fwd)

    assert view.display_skip == len(shown_first)
    fwd_kwargs = interaction_fwd.response.edit_message.call_args.kwargs
    fwd_embeds = fwd_kwargs.get("embeds") or [fwd_kwargs["embed"]]
    assert _combined_chars(fwd_embeds) <= _DISCORD_COMBINED_LIMIT
    all_second = "\n".join(e.description or "" for e in fwd_embeds)
    hidden_before = [s for s in statuses if f"{s.repo}#{s.number}" not in shown_first]
    assert any(f"{s.repo}#{s.number}" in all_second for s in hidden_before)
    shown_second_count = sum(1 for s in statuses if f"{s.repo}#{s.number}" in all_second)
    expected_start = len(shown_first) + 1
    expected_end = len(shown_first) + shown_second_count
    assert f"Showing **{expected_start}–{expected_end}** of **25**" in (
        fwd_embeds[0].description or ""
    )

    # Dropdown on page 2 should reflect page 2 entries
    dropdown_p2 = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    for opt in dropdown_p2.options:
        repo, _, num_str = opt.value.partition(":")
        assert f"{repo}#{num_str}" in all_second

    # Clicking ◀ Prev (page) returns to exact previous display_skip (0)
    prev_disp_btn = next(
        c
        for c in view.children
        if isinstance(c, discord.ui.Button) and "Prev (page)" in (c.label or "")
    )
    interaction_back = MagicMock()
    interaction_back.response.edit_message = AsyncMock()
    await prev_disp_btn.callback(interaction_back)
    assert view.display_skip == 0


@pytest.mark.asyncio
async def test_text_fallback_when_embed_send_or_edit_fails() -> None:
    """Fall back to plain text without stale embeds when embed edit or send fails."""
    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    view = PRStatusView("repo", cfg, MagicMock())
    view.statuses = [_make_health(repo="repo", number=1)]
    view.total = 1
    view._build_components()

    # Case 1: edit_message fails on embed, falls back to content + embeds=[]
    blocked_btn = next(
        c for c in view.children if isinstance(c, discord.ui.Button) and "Safe" in (c.label or "")
    )
    interaction = MagicMock()
    interaction.response.edit_message = AsyncMock(
        side_effect=[RuntimeError("embed rejected"), None]
    )
    await blocked_btn.callback(interaction)

    assert interaction.response.edit_message.await_count == 2
    fallback_kwargs = interaction.response.edit_message.call_args_list[1].kwargs
    assert fallback_kwargs["embeds"] == []
    assert "PR Status Dashboard" in fallback_kwargs["content"]

    # Case 2: _fetch_and_send_dashboard falls back to text with suppress_embeds=True
    dash_interaction = MagicMock()
    dash_interaction.edit_original_response = None
    dash_interaction.original_response = None
    dash_interaction.followup.send = AsyncMock(side_effect=[RuntimeError("embed rejected"), None])

    from unittest.mock import patch

    with patch(
        "ghdcbot.pr_status_dashboard.fetch_all_open_pr_health",
        return_value=([_make_health(repo="repo", number=2)], 1),
    ):
        await view._fetch_and_send_dashboard(dash_interaction, skip=0)

    assert dash_interaction.followup.send.await_count == 2
    text_call = dash_interaction.followup.send.call_args_list[1]
    assert text_call.kwargs["suppress_embeds"] is True
    assert "repo#2" in text_call.args[0]


@pytest.mark.asyncio
async def test_org_wide_filtering_and_pagination_across_more_than_25_prs() -> None:
    """Filtering must operate across the full open-PR set (not just the first 25)."""
    from unittest.mock import patch

    # Build 30 PRs: 26 safe PRs + 3 blocked PRs + 1 draft PR (sorted or unsorted input)
    all_prs = [
        _make_health(repo="repo-safe", number=100 + i, review_state="approved")
        for i in range(26)
    ]
    all_prs.extend(
        [
            _make_health(repo="repo-blocked", number=200 + i, ci_status="failing")
            for i in range(3)
        ]
    )
    all_prs.append(_make_health(repo="repo-draft", number=301, is_draft=True))

    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    view = PRStatusView(None, cfg, MagicMock())
    dash_interaction = MagicMock()
    dash_interaction.edit_original_response = AsyncMock()
    dash_interaction.original_response = AsyncMock()

    with patch(
        "ghdcbot.pr_status_dashboard.fetch_all_open_pr_health",
        return_value=(all_prs, len(all_prs)),
    ) as mock_fetch:
        await view._fetch_and_send_dashboard(dash_interaction, skip=0)

    # Dashboard fetch must request a bounded initial batch (25), not max_prs=None.
    assert mock_fetch.call_args.args[3] == 25

    # Filter button counts reflect all 30 PRs.
    buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
    labels = [b.label for b in buttons if b.label]
    assert "All (30)" in labels
    assert "Blocked (3)" in labels
    assert "Safe (26)" in labels
    assert "Draft (1)" in labels

    # First page of unfiltered view shows 1–25 of 30 and enables Next.
    orig_kwargs = dash_interaction.edit_original_response.call_args.kwargs
    first_embed = orig_kwargs.get("embed") or orig_kwargs["embeds"][0]
    assert "1–25" in first_embed.description
    assert "**30** open pull requests" in first_embed.description

    next_btn = next(b for b in buttons if b.custom_id == "pr_status_next_page")
    assert next_btn.disabled is False

    # Clicking Next paginates in memory to PRs 26–30.
    next_interaction = MagicMock()
    next_interaction.response.edit_message = AsyncMock()
    await next_btn.callback(next_interaction)
    assert view.skip == 25
    next_kwargs = next_interaction.response.edit_message.call_args.kwargs
    next_embed = next_kwargs.get("embed") or next_kwargs["embeds"][0]
    assert "26–30" in next_embed.description

    # Clicking Safe (26) resets skip=0 and paginates the 26 safe PRs (25 on page 1, Next enabled).
    safe_btn = next(
        c
        for c in view.children
        if isinstance(c, discord.ui.Button) and "Safe (26)" in (c.label or "")
    )
    safe_interaction = MagicMock()
    safe_interaction.response.edit_message = AsyncMock()
    await safe_btn.callback(safe_interaction)
    assert view.active_filter == "safe_to_merge"
    assert view.skip == 0
    safe_kwargs = safe_interaction.response.edit_message.call_args.kwargs
    safe_embed = safe_kwargs.get("embed") or safe_kwargs["embeds"][0]
    assert "1–25" in safe_embed.description
    assert "**26** matching" in safe_embed.description
    assert "**30** total open" in safe_embed.description

    # Clicking Draft (1) isolates only the draft PR.
    draft_btn = next(
        c
        for c in view.children
        if isinstance(c, discord.ui.Button) and "Draft (1)" in (c.label or "")
    )
    draft_interaction = MagicMock()
    draft_interaction.response.edit_message = AsyncMock()
    await draft_btn.callback(draft_interaction)
    assert view.active_filter == "draft"
    draft_kwargs = draft_interaction.response.edit_message.call_args.kwargs
    draft_embed = draft_kwargs.get("embed") or draft_kwargs["embeds"][0]
    assert "repo-draft#301" in draft_embed.description
    assert "repo-safe#" not in draft_embed.description
    assert "repo-blocked#" not in draft_embed.description


@pytest.mark.asyncio
async def test_titles_sanitized_in_embeds_markdown_and_dropdown() -> None:
    """PR titles with @everyone, <@...>, or markdown links must be sanitized everywhere."""
    from ghdcbot.engine.pr_status import format_all_pr_status, format_single_pr_status
    from ghdcbot.pr_status_dashboard import build_single_pr_embed

    dirty_title = "Fix [click](https://evil.example) @everyone @here <@999> <#888>"
    pr = _make_health(repo="sec-repo", number=77, title=dirty_title)

    # Dashboard embeds
    embeds = build_pr_status_embeds([pr], "org", skip=0, total=1)
    desc = embeds[0].description or ""
    assert "@everyone" not in desc
    assert "@here" not in desc
    assert "<@999>" not in desc
    assert "<#888>" not in desc
    assert "](https://evil.example)" not in desc
    assert "@\u200beveryone" in desc

    # Single-PR embed
    single_embed = build_single_pr_embed(pr, "org")
    assert "@everyone" not in (single_embed.description or "")
    assert "](https://evil.example)" not in (single_embed.description or "")

    # Plain-text formatters
    all_text = "\n".join(format_all_pr_status([pr], "org", skip=0, total=1))
    assert "@everyone" not in all_text
    assert "](https://evil.example)" not in all_text

    single_text = format_single_pr_status(pr, "org")
    assert "@everyone" not in single_text
    assert "](https://evil.example)" not in single_text

    # Dropdown option label
    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView(None, cfg, MagicMock())
    view.statuses = [pr]
    view.total = 1
    view._build_components()
    dropdown = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    opt_label = dropdown.options[0].label
    assert "@everyone" not in opt_label
    assert "<@999>" not in opt_label


@pytest.mark.asyncio
async def test_filtered_empty_state_accurate_in_embed_and_text_fallback() -> None:
    """Filtered empty state must stay accurate in both embed and text fallback."""
    from unittest.mock import patch

    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    view = PRStatusView(None, cfg, MagicMock())
    view.active_filter = "blocked"

    dash_interaction = MagicMock()
    dash_interaction.edit_original_response = None
    dash_interaction.original_response = None
    dash_interaction.followup.send = AsyncMock(side_effect=[RuntimeError("embed failed"), None])

    only_safe = [_make_health(repo="repo", number=5, review_state="approved")]
    with patch(
        "ghdcbot.pr_status_dashboard.fetch_all_open_pr_health",
        return_value=(only_safe, 1),
    ):
        await view._fetch_and_send_dashboard(dash_interaction, skip=0)

    embeds, messages = view._render_dashboard_payload()
    assert "No open PRs currently matching filter" in (embeds[0].description or "")
    assert "No PRs currently matching filter" in messages[0]
    assert "1 total open" in messages[0]

    text_call = dash_interaction.followup.send.call_args_list[1]
    assert text_call.kwargs["suppress_embeds"] is True
    assert "No PRs currently matching filter" in text_call.args[0]


@pytest.mark.asyncio
async def test_fallback_continuation_messages_synced_on_filter_or_page_change() -> None:
    """Stale overflow fallback chunks must be edited or deleted across filter/refresh changes."""
    from unittest.mock import patch

    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    # Enough verbose PRs so format_all_pr_status splits into >= 2 text chunks, plus 1 safe PR.
    statuses = _verbose_statuses(20)
    statuses.append(_make_health(repo="safe-only", number=998, review_state="approved"))

    cont_1 = MagicMock()
    cont_1.edit = AsyncMock()
    cont_1.delete = AsyncMock()
    cont_2 = MagicMock()
    cont_2.edit = AsyncMock()
    cont_2.delete = AsyncMock()
    cont_3 = MagicMock()
    cont_3.edit = AsyncMock()
    cont_3.delete = AsyncMock()

    view = PRStatusView(None, cfg, MagicMock())

    # 1. Dashboard fetch falls back to multi-chunk text and tracks continuation messages.
    dash_interaction = MagicMock()
    dash_interaction.edit_original_response = None
    dash_interaction.original_response = None
    dash_interaction.followup.send = AsyncMock(
        side_effect=[RuntimeError("embed failed"), MagicMock(), cont_1, cont_2, cont_3]
    )

    with patch(
        "ghdcbot.pr_status_dashboard.fetch_all_open_pr_health",
        return_value=(statuses, len(statuses)),
    ):
        await view._fetch_and_send_dashboard(dash_interaction, skip=0)

    assert len(view._fallback_continuations) >= 1
    tracked_initial = list(view._fallback_continuations)

    # 2. Switching to Safe filter (fewer chunks or 1 chunk) via fallback edits/deletes stale chunks.
    safe_btn = next(
        c for c in view.children if isinstance(c, discord.ui.Button) and "Safe" in (c.label or "")
    )
    filter_interaction = MagicMock()
    filter_interaction.response.edit_message = AsyncMock(
        side_effect=[RuntimeError("embed failed"), None]
    )
    filter_interaction.followup.send = AsyncMock()
    await safe_btn.callback(filter_interaction)

    # If Safe produced 0 extra chunks, all initial tracked continuations were deleted.
    _, messages_safe = view._render_dashboard_payload()
    if len(messages_safe) == 1:
        for msg in tracked_initial:
            msg.delete.assert_awaited_once()
        assert view._fallback_continuations == []
    else:
        tracked_initial[0].edit.assert_awaited_once()

    # 3. Simulate a 2-chunk fallback on _edit_interaction_with_fallback, then a 1-chunk filter,
    #    verifying leftover stale continuation is deleted.
    stale_extra = MagicMock()
    stale_extra.edit = AsyncMock()
    stale_extra.delete = AsyncMock()
    view._fallback_continuations = [stale_extra]

    all_btn = next(
        c for c in view.children if isinstance(c, discord.ui.Button) and "All" in (c.label or "")
    )
    embed_ok_interaction = MagicMock()
    embed_ok_interaction.response.edit_message = AsyncMock()
    await all_btn.callback(embed_ok_interaction)

    stale_extra.delete.assert_awaited_once()
    assert view._fallback_continuations == []


@pytest.mark.asyncio
async def test_text_fallback_matches_dropdown_display_window_after_more() -> None:
    """Text fallback after More ▶ must render the exact same PR window as the dropdown."""
    statuses = _verbose_statuses(25)
    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView(None, cfg, MagicMock())
    view.statuses = statuses
    view.total = 25
    view._build_components()

    # Advance display_skip via More ▶ while forcing embed edit to fall back to plain text.
    more_btn = next(
        c for c in view.children if isinstance(c, discord.ui.Button) and "More ▶" in (c.label or "")
    )
    interaction = MagicMock()
    interaction.response.edit_message = AsyncMock(
        side_effect=[RuntimeError("embed failed"), None]
    )
    interaction.followup.send = AsyncMock(return_value=None)
    await more_btn.callback(interaction)

    assert view.display_skip > 0

    dropdown = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    dropdown_prs = {opt.value.replace(":", "#") for opt in dropdown.options}
    assert dropdown_prs

    fallback_kwargs = interaction.response.edit_message.call_args_list[1].kwargs
    fallback_texts = [fallback_kwargs["content"]] + [
        call.args[0] for call in interaction.followup.send.call_args_list
    ]
    combined_fallback = "\n".join(fallback_texts)

    # Every PR in the dropdown appears in the text fallback; PRs from page 1 do not.
    for pr_ref in dropdown_prs:
        assert pr_ref in combined_fallback
    for s in statuses:
        pr_ref = f"{s.repo}#{s.number}"
        if pr_ref not in dropdown_prs:
            assert pr_ref not in combined_fallback

    expected_start = view.display_skip + 1
    expected_end = view.display_skip + len(dropdown_prs)
    assert f"Showing {expected_start}–{expected_end} of 25" in combined_fallback
    assert any(
        isinstance(c, discord.ui.Button) and "Prev (page)" in (c.label or "")
        for c in view.children
    )


@pytest.mark.asyncio
async def test_batched_loading_marks_partial_until_complete() -> None:
    """Initial Show All returns the first 25 PRs promptly, marks partial, then loads the rest."""
    from unittest.mock import patch

    batch_1 = [_make_health(repo="repo-a", number=i, review_state="approved") for i in range(1, 26)]
    batch_2 = [
        _make_health(repo="repo-b", number=101, ci_status="failing"),
        _make_health(repo="repo-b", number=102, is_draft=True),
    ]
    all_total = len(batch_1) + len(batch_2)

    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    view = PRStatusView(None, cfg, MagicMock())
    msg = MagicMock()
    msg.edit = AsyncMock()
    dash_interaction = MagicMock()
    dash_interaction.edit_original_response = AsyncMock()
    dash_interaction.original_response = AsyncMock(return_value=msg)

    with patch(
        "ghdcbot.pr_status_dashboard.fetch_all_open_pr_health",
        side_effect=[(batch_1, all_total), (batch_2, all_total)],
    ) as mock_fetch:
        await view._fetch_and_send_dashboard(dash_interaction, skip=0)

        # Initial render happens immediately with partial notice before batch 2 runs.
        init_embed = dash_interaction.edit_original_response.call_args.kwargs["embed"]
        assert "Loaded **25** of **27**" in (init_embed.description or "")
        assert "partial" in (init_embed.description or "").lower()
        assert view._is_loading_more is True
        assert view._load_task is not None

        # Wait for background batch 2 to finish.
        await view._load_task

    assert mock_fetch.call_count == 2
    assert mock_fetch.call_args_list[0].args[3:5] == (25, 0)
    assert mock_fetch.call_args_list[1].args[3:5] == (25, 25)
    assert mock_fetch.call_args_list[0].args[6] is mock_fetch.call_args_list[1].args[6]
    assert mock_fetch.call_args_list[0].args[7] is False
    assert mock_fetch.call_args_list[1].args[7] is True
    assert view._is_loading_more is False
    assert len(view.statuses) == 27

    # Final edit removes partial notice and exposes PRs from batch 2.
    final_embed = msg.edit.call_args.kwargs["embed"]
    assert "partial" not in (final_embed.description or "").lower()
    buttons = [c for c in view.children if isinstance(c, discord.ui.Button)]
    labels = [b.label for b in buttons if b.label]
    assert "All (27)" in labels
    assert "Blocked (1)" in labels
    assert "Draft (1)" in labels


@pytest.mark.asyncio
async def test_parent_timeout_while_detail_view_open_and_back_restores_live_view() -> None:
    """Timeout on background dashboard must not clobber PRDetailView; Back restores a live view."""
    statuses = [
        _make_health(repo="repo-a", number=10, ci_status="failing"),
        _make_health(repo="repo-a", number=20, review_state="approved"),
    ]
    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView(None, cfg, MagicMock())
    msg = MagicMock()
    msg.edit = AsyncMock()
    view.message = msg
    view.statuses = statuses
    view.total = 2
    view.active_filter = "blocked"
    view._build_components()

    # Open PRDetailView from dropdown -> parent no longer owns the message.
    dropdown = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    dropdown._values = ["repo-a:10"]
    open_interaction = MagicMock()
    open_interaction.response.edit_message = AsyncMock()
    await dropdown.callback(open_interaction)
    detail_view = open_interaction.response.edit_message.call_args.kwargs["view"]
    assert isinstance(detail_view, PRDetailView)
    assert view._owns_message is False

    # Parent dashboard expires while detail view is active -> must not edit message.
    view.stop()
    await view.on_timeout()
    msg.edit.assert_not_awaited()

    # Clicking Back restores a fresh live PRStatusView with preserved state.
    back_interaction = MagicMock()
    back_interaction.response.edit_message = AsyncMock()
    await detail_view._on_back(back_interaction)

    restored_view = back_interaction.response.edit_message.call_args.kwargs["view"]
    assert isinstance(restored_view, PRStatusView)
    assert restored_view is not view
    assert restored_view.is_finished() is False
    assert restored_view._owns_message is True
    assert restored_view.active_filter == "blocked"
    assert restored_view.statuses == statuses
    buttons = [c for c in restored_view.children if isinstance(c, discord.ui.Button)]
    assert any("All (2)" in (b.label or "") and not b.disabled for b in buttons)


@pytest.mark.asyncio
async def test_partial_load_controls_match_rendered_rows_and_more_step() -> None:
    """_build_components and _render_dashboard_payload must agree on partial-load row counts."""
    statuses = _verbose_statuses(25)
    cfg = MagicMock()
    cfg.github.org = "org"
    view = PRStatusView(None, cfg, MagicMock())
    view.statuses = statuses
    view.total = 40
    view._loaded_count = 25
    view._is_loading_more = True
    view._build_components()

    embeds, _ = view._render_dashboard_payload()
    all_desc = "\n".join(e.description or "" for e in embeds)
    rendered_prs = [f"{s.repo}#{s.number}" for s in statuses if f"{s.repo}#{s.number}" in all_desc]
    expected_shown = len(rendered_prs)
    expected_omitted = len(statuses) - expected_shown

    dropdown = next(c for c in view.children if isinstance(c, PRSelectDropdown))
    assert len(dropdown.options) == expected_shown
    assert {opt.value.replace(":", "#") for opt in dropdown.options} == set(rendered_prs)

    if expected_omitted > 0:
        more_btn = next(
            c
            for c in view.children
            if isinstance(c, discord.ui.Button) and "More ▶" in (c.label or "")
        )
        assert f"({expected_omitted} hidden)" in (more_btn.label or "")

        interaction = MagicMock()
        interaction.response.edit_message = AsyncMock()
        await more_btn.callback(interaction)
        assert view.display_skip == expected_shown


@pytest.mark.asyncio
async def test_batch_failure_retains_partial_warning_and_clone_preserves_incompleteness() -> None:
    """Later batch failure must show error + retry, survive filters, and carry across clones."""
    from unittest.mock import patch

    batch_1 = [_make_health(repo="repo-a", number=i, review_state="approved") for i in range(1, 26)]
    all_total = 27

    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    view = PRStatusView(None, cfg, MagicMock())
    msg = MagicMock()
    msg.edit = AsyncMock()
    dash_interaction = MagicMock()
    dash_interaction.edit_original_response = AsyncMock()
    dash_interaction.original_response = AsyncMock(return_value=msg)

    with patch(
        "ghdcbot.pr_status_dashboard.fetch_all_open_pr_health",
        side_effect=[(batch_1, all_total), RuntimeError("rate limited")],
    ):
        await view._fetch_and_send_dashboard(dash_interaction, skip=0)
        assert view._load_task is not None
        await view._load_task

    assert view._is_loading_more is False
    assert view._load_incomplete is True
    assert view._load_failed is True

    # Displayed message is updated with error + Refresh retry + partial count warning.
    failed_embed = msg.edit.call_args.kwargs["embed"]
    failed_desc = failed_embed.description or ""
    assert "Loaded **25** of **27**" in failed_desc
    assert "failed to load remaining PRs" in failed_desc
    assert "Refresh" in failed_desc
    assert "partial" in failed_desc

    # Switching a filter preserves the warning in both embed and fallback text.
    safe_btn = next(
        c for c in view.children if isinstance(c, discord.ui.Button) and "Safe" in (c.label or "")
    )
    filter_interaction = MagicMock()
    filter_interaction.response.edit_message = AsyncMock()
    await safe_btn.callback(filter_interaction)
    filter_embed = filter_interaction.response.edit_message.call_args.kwargs["embed"]
    assert "failed to load remaining PRs" in (filter_embed.description or "")
    assert "Loaded **25** of **27**" in (filter_embed.description or "")

    _, fallback_msgs = view._render_dashboard_payload()
    assert "failed to load remaining PRs" in fallback_msgs[0]
    assert "Refresh" in fallback_msgs[0]

    # Cloning an incomplete dashboard carries incompleteness and failure without active task flag.
    cloned = view._clone_live()
    assert cloned._is_loading_more is False
    assert cloned._load_incomplete is True
    assert cloned._load_failed is True
    assert cloned._loaded_count == 25
    cloned_embeds, _ = cloned._render_dashboard_payload()
    assert "failed to load remaining PRs" in (cloned_embeds[0].description or "")


@pytest.mark.asyncio
async def test_fetch_claim_transferred_to_background_task_and_released_once() -> None:
    """Fetch claim must stay held through background batch loading and release once."""
    import asyncio
    from unittest.mock import patch

    released: list[int] = []
    in_flight: set[int] = set()

    def claim(uid: int) -> str | None:
        if uid in in_flight:
            return "in flight"
        in_flight.add(uid)
        return None

    def release(uid: int) -> None:
        in_flight.discard(uid)
        released.append(uid)

    batch_1 = [_make_health(repo="repo-a", number=i, review_state="approved") for i in range(1, 26)]
    batch_2 = [_make_health(repo="repo-b", number=26, review_state="approved")]
    gate = asyncio.Event()

    async def fake_to_thread(fn, *args, **kwargs):
        if args[4] == 0:
            return batch_1, 26
        await gate.wait()
        return batch_2, 26

    cfg = MagicMock()
    cfg.github.org = "org"
    cfg.discord.notifications = None

    view = PRStatusView(None, cfg, MagicMock(), claim_fetch=claim, release_fetch=release)
    msg = MagicMock()
    msg.edit = AsyncMock()
    interaction = MagicMock()
    interaction.user.id = 42
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    interaction.original_response = AsyncMock(return_value=msg)

    with patch("ghdcbot.pr_status_dashboard.asyncio.to_thread", side_effect=fake_to_thread):
        await view._send_dashboard(interaction, skip=0)
        # Claim remains held while background task is still running.
        assert 42 in in_flight
        assert released == []

        gate.set()
        assert view._load_task is not None
        await view._load_task
        # Allow task done_callback to fire.
        await asyncio.sleep(0)

    assert 42 not in in_flight
    assert released == [42]

    # Initial-fetch failure still releases exactly once.
    released.clear()
    with patch(
        "ghdcbot.pr_status_dashboard.asyncio.to_thread",
        side_effect=RuntimeError("boom"),
    ):
        await view._send_dashboard(interaction, skip=0)
    assert 42 not in in_flight
    assert released == [42]

    # Cancellation of background task releases exactly once.
    released.clear()
    gate_cancel = asyncio.Event()

    async def fake_to_thread_cancel(fn, *args, **kwargs):
        if args[4] == 0:
            return batch_1, 26
        await gate_cancel.wait()
        return batch_2, 26

    with patch("ghdcbot.pr_status_dashboard.asyncio.to_thread", side_effect=fake_to_thread_cancel):
        await view._send_dashboard(interaction, skip=0)
        assert 42 in in_flight
        task = view._load_task
        assert task is not None
        view._cancel_background_load()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0)

    assert 42 not in in_flight
    assert released == [42]


def test_dashboard_embed_renders_unavailable_review_and_coderabbit_state() -> None:
    status = _make_health(
        number=42,
        title="Incomplete review fetch",
        review_state="unknown",
        approved_count=0,
        has_coderabbit_comments=False,
        data_unavailable=True,
    )
    embeds = build_pr_status_embeds([status], "org", skip=0, total=1)
    assert len(embeds) == 1
    embed = embeds[0]
    desc = embed.description or ""
    assert "⚠️ **1** unavailable" in desc
    assert "`Review: ⚠️ Unavailable`" in desc
    assert "`Review: 💬 Comment`" not in desc
    assert "`CodeRabbit: unavailable`" in desc
    assert embed.color is not None and embed.color.value == _HEALTH_COLORS["unavailable"]


def test_dashboard_embed_preserves_known_review_when_only_coderabbit_unavailable() -> None:
    status = _make_health(
        number=43,
        title="Reviews loaded, threads failed",
        review_state="approved",
        approved_count=1,
        has_coderabbit_comments=False,
        data_unavailable=True,
    )
    embed = build_pr_status_embeds([status], "org", skip=0, total=1)[0]
    desc = embed.description or ""
    assert "`Review: ✅ Approved`" in desc
    assert "`CodeRabbit: unavailable`" in desc


def test_single_pr_embed_renders_unavailable_review_and_coderabbit_fields() -> None:
    status = _make_health(
        number=42,
        title="Incomplete review fetch",
        review_state="unknown",
        approved_count=0,
        has_coderabbit_comments=False,
        data_unavailable=True,
    )
    embed = build_single_pr_embed(status, "org")
    fields = {field.name: field.value for field in embed.fields}
    assert fields["Reviews"] == "❓ Unavailable (read failed or incomplete)"
    assert fields["CodeRabbit"] == "⚠️ Unavailable (review/thread data incomplete)"
    assert embed.color is not None and embed.color.value == _HEALTH_COLORS["unavailable"]
    assert "No pending suggestions" not in fields["CodeRabbit"]


def test_single_pr_embed_preserves_known_review_when_only_coderabbit_unavailable() -> None:
    status = _make_health(
        number=44,
        title="Reviews loaded, threads failed",
        review_state="approved",
        approved_count=1,
        has_coderabbit_comments=False,
        data_unavailable=True,
    )
    embed = build_single_pr_embed(status, "org")
    fields = {field.name: field.value for field in embed.fields}
    assert "Approved (1 approval)" in fields["Reviews"]
    assert fields["CodeRabbit"] == "⚠️ Unavailable (review/thread data incomplete)"
