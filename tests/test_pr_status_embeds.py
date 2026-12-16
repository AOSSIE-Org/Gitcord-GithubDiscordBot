from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from ghdcbot.engine.pr_status import PRHealthStatus
from ghdcbot.pr_status_dashboard import (
    PRDetailView,
    PRSelectDropdown,
    PRStatusView,
    _pr_status_embed_kwargs,
    build_pr_status_embed,
    build_pr_status_embeds,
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
