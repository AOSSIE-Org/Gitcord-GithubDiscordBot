"""Release notes & changelog drafter from merged pull requests."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ghdcbot.engine.issue_creation import _escape_discord_link_text

_CONVENTIONAL_PREFIX_RE = re.compile(
    r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]+)\))?(?P<breaking>!)?:\s*(?P<subject>.+)$"
)

_TYPE_TO_CATEGORY: dict[str, str] = {
    "feat": "Features",
    "feature": "Features",
    "fix": "Bug Fixes",
    "bugfix": "Bug Fixes",
    "perf": "Performance",
    "refactor": "Refactoring",
    "docs": "Documentation",
    "doc": "Documentation",
    "test": "Tests",
    "tests": "Tests",
    "ci": "Maintenance",
    "build": "Maintenance",
    "chore": "Maintenance",
    "style": "Maintenance",
    "revert": "Reverts",
}

_CATEGORY_ORDER: tuple[str, ...] = (
    "Breaking Changes",
    "Features",
    "Bug Fixes",
    "Performance",
    "Refactoring",
    "Documentation",
    "Tests",
    "Maintenance",
    "Reverts",
    "Other Changes",
)


@dataclass(frozen=True)
class ReleasePR:
    """Normalized merged pull request entry for release notes."""

    number: int
    title: str
    author: str
    html_url: str
    merged_at: datetime | None
    category: str
    is_breaking: bool
    scope: str | None = None
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReleaseNotesDraft:
    """Structured release notes draft ready for Markdown or Discord rendering."""

    org: str
    repo: str
    sections: dict[str, tuple[ReleasePR, ...]]
    contributors: tuple[str, ...]
    discord_by_github: dict[str, str]
    total_prs: int
    tag_name: str | None = None
    since: datetime | None = None
    base_branch: str | None = None
    incomplete: bool = False


def parse_since_date(value: str | None) -> datetime | None:
    """Parse a YYYY-MM-DD or ISO-8601 timestamp into a UTC-aware datetime.

    Returns None when value is None or blank. Raises ValueError on invalid input.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            f"Invalid date '{raw}'. Use YYYY-MM-DD or ISO-8601 (e.g. 2026-01-15)."
        ) from exc


def _parse_iso_utc(value: Any) -> datetime | None:
    """Parse an optional ISO-8601 string into UTC, returning None if invalid."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _escape_markdown_title(text: str) -> str:
    """Escape HTML tags and Markdown metacharacters in PR titles for Markdown output."""
    escaped = (
        str(text)
        .replace("\\", "\\\\")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    for ch in ("[", "]", "*", "_", "`"):
        escaped = escaped.replace(ch, f"\\{ch}")
    return escaped


def _neutralize_discord_mentions(text: str) -> str:
    """Prevent @everyone, @here, and raw <@...> mentions in untrusted PR titles/logins."""
    return (
        str(text)
        .replace("@", "@\u200b")
        .replace("<#", "<#\u200b")
        .replace("<@&", "<@&\u200b")
    )


def categorize_pr_title(
    title: str, labels: Sequence[str] = ()
) -> tuple[str, bool, str | None]:
    """Classify a PR title (and optional labels) into (category, is_breaking, scope)."""
    clean_title = " ".join(str(title or "").splitlines()).strip()
    lower_labels = {str(lbl).strip().lower() for lbl in labels if str(lbl).strip()}
    label_breaking = any(
        lbl in {"breaking", "breaking-change", "breaking change"} for lbl in lower_labels
    )

    match = _CONVENTIONAL_PREFIX_RE.match(clean_title)
    if match:
        ctype = match.group("type").lower()
        scope = (match.group("scope") or "").strip() or None
        is_breaking = bool(match.group("breaking")) or label_breaking
        category = _TYPE_TO_CATEGORY.get(ctype, "Other Changes")
        return category, is_breaking, scope

    if any(lbl in {"bug", "fix", "bugfix"} for lbl in lower_labels):
        return "Bug Fixes", label_breaking, None
    if any(lbl in {"feature", "enhancement", "feat"} for lbl in lower_labels):
        return "Features", label_breaking, None
    if any(lbl in {"documentation", "docs"} for lbl in lower_labels):
        return "Documentation", label_breaking, None
    if any(lbl in {"performance", "perf"} for lbl in lower_labels):
        return "Performance", label_breaking, None
    if any(lbl in {"dependencies", "maintenance", "chore", "ci"} for lbl in lower_labels):
        return "Maintenance", label_breaking, None
    return "Other Changes", label_breaking, None


def build_release_notes_draft(
    prs: Sequence[Mapping[str, Any]],
    *,
    org: str,
    repo: str,
    tag_name: str | None = None,
    since: datetime | None = None,
    base_branch: str | None = None,
    incomplete: bool = False,
    discord_by_github: Mapping[str, str] | None = None,
) -> ReleaseNotesDraft:
    """Build a deterministic ReleaseNotesDraft from raw merged PR dictionaries."""
    seen_numbers: set[int] = set()
    normalized: list[ReleasePR] = []

    for raw in prs:
        if not isinstance(raw, Mapping):
            continue
        raw_num = raw.get("number")
        if not isinstance(raw_num, int) or isinstance(raw_num, bool) or raw_num <= 0:
            continue
        if raw_num in seen_numbers:
            continue
        seen_numbers.add(raw_num)

        title = " ".join(str(raw.get("title") or f"PR #{raw_num}").splitlines()).strip()
        author = str(raw.get("author") or "unknown").strip() or "unknown"
        html_url = str(raw.get("html_url") or "").strip()
        merged_at = _parse_iso_utc(raw.get("merged_at"))
        raw_labels = raw.get("labels")
        labels: tuple[str, ...] = (
            tuple(str(lbl).strip() for lbl in raw_labels if str(lbl).strip())
            if isinstance(raw_labels, (list, tuple))
            else ()
        )
        category, is_breaking, scope = categorize_pr_title(title, labels)
        normalized.append(
            ReleasePR(
                number=raw_num,
                title=title,
                author=author,
                html_url=html_url,
                merged_at=merged_at,
                category=category,
                is_breaking=is_breaking,
                scope=scope,
                labels=labels,
            )
        )

    normalized.sort(
        key=lambda pr: (
            pr.merged_at or datetime.min.replace(tzinfo=UTC),
            pr.number,
        ),
        reverse=True,
    )

    grouped: dict[str, list[ReleasePR]] = {cat: [] for cat in _CATEGORY_ORDER}
    contributors_map: dict[str, str] = {}

    for pr in normalized:
        if pr.is_breaking:
            grouped["Breaking Changes"].append(pr)
        grouped.setdefault(pr.category, []).append(pr)
        if pr.author and pr.author.lower() != "unknown":
            contributors_map.setdefault(pr.author.lower(), pr.author)

    sections = {
        cat: tuple(items)
        for cat, items in grouped.items()
        if items
    }
    sorted_contributors = tuple(
        contributors_map[k] for k in sorted(contributors_map.keys())
    )
    discord_map = {
        str(gh).strip().lower(): str(did).strip()
        for gh, did in (discord_by_github or {}).items()
        if str(gh).strip() and str(did).strip()
    }

    return ReleaseNotesDraft(
        org=org,
        repo=repo,
        sections=sections,
        contributors=sorted_contributors,
        discord_by_github=discord_map,
        total_prs=len(normalized),
        tag_name=tag_name,
        since=since,
        base_branch=base_branch,
        incomplete=incomplete,
    )


def format_release_notes_markdown(
    draft: ReleaseNotesDraft,
    *,
    include_discord_mentions: bool = False,
) -> str:
    """Render a ReleaseNotesDraft as GitHub-ready Markdown."""
    lines: list[str] = [f"# Release Notes — {draft.org}/{draft.repo}", ""]
    meta_parts: list[str] = []
    if draft.tag_name:
        meta_parts.append(f"Since `{draft.tag_name}`")
    if draft.since is not None:
        meta_parts.append(f"Merged after `{draft.since.strftime('%Y-%m-%d %H:%M UTC')}`")
    if draft.base_branch:
        meta_parts.append(f"Base branch: `{draft.base_branch}`")
    if meta_parts:
        lines.append(" · ".join(meta_parts))
        lines.append("")

    if draft.incomplete:
        lines.append(
            "> **Warning:** GitHub pagination was incomplete; some merged PRs may be omitted."
        )
        lines.append("")

    if draft.total_prs == 0:
        lines.append("No merged pull requests found in this range.")
        return "\n".join(lines)

    lines.append(f"## What's Changed ({draft.total_prs} PRs)")
    lines.append("")
    for category, items in draft.sections.items():
        lines.append(f"### {category}")
        for pr in items:
            pr_ref = f"[#{pr.number}]({pr.html_url})" if pr.html_url else f"#{pr.number}"
            lines.append(f"- {_escape_markdown_title(pr.title)} by @{pr.author} in {pr_ref}")
        lines.append("")

    if draft.contributors:
        lines.append("## Contributors")
        rendered: list[str] = []
        for login in draft.contributors:
            discord_id = draft.discord_by_github.get(login.lower())
            if include_discord_mentions and discord_id:
                rendered.append(f"@{login} (<@{discord_id}>)")
            else:
                rendered.append(f"@{login}")
        lines.append(", ".join(rendered))

    return "\n".join(lines).rstrip()


def format_release_notes_discord(
    draft: ReleaseNotesDraft,
    *,
    max_length: int = 1900,
) -> str:
    """Render a Discord-safe summary of the release notes draft within max_length."""
    lines: list[str] = [f"**Release Notes Draft — `{draft.org}/{draft.repo}`**"]
    meta: list[str] = []
    if draft.tag_name:
        meta.append(f"since `{draft.tag_name}`")
    if draft.since is not None:
        meta.append(f"after `{draft.since.strftime('%Y-%m-%d')}`")
    if draft.base_branch:
        safe_base = _neutralize_discord_mentions(draft.base_branch)
        if len(safe_base) > 80:
            safe_base = f"{safe_base[:79]}…"
        meta.append(f"base `{safe_base}`")
    if meta:
        lines.append(f"Range: {' · '.join(meta)} ({draft.total_prs} merged PRs)")
    else:
        lines.append(f"Merged PRs: {draft.total_prs}")

    if draft.incomplete:
        lines.append("⚠️ GitHub pagination was incomplete; some merged PRs may be missing.")

    if draft.total_prs == 0:
        lines.append("No merged pull requests found in this range.")
        return "\n".join(lines)[:max_length]

    for category, items in draft.sections.items():
        header = f"\n**{category}** ({len(items)})"
        if len("\n".join(lines) + header) >= max_length - 80:
            lines.append("\n… *(see attached `.md` file for full release notes)*")
            return "\n".join(lines)[:max_length]
        lines.append(header)
        for pr in items:
            safe_title = _neutralize_discord_mentions(_escape_discord_link_text(pr.title))
            safe_author = _neutralize_discord_mentions(pr.author)
            pr_link = f"[#{pr.number}](<{pr.html_url}>)" if pr.html_url else f"#{pr.number}"
            entry = f"• {safe_title} ({pr_link} by `{safe_author}`)"
            if len("\n".join(lines) + "\n" + entry) >= max_length - 80:
                lines.append("• … *(see attached `.md` file for full release notes)*")
                return "\n".join(lines)[:max_length]
            lines.append(entry)

    if draft.contributors:
        safe_contribs = ", ".join(
            f"`{_neutralize_discord_mentions(c)}`" for c in draft.contributors
        )
        contrib_line = f"\n**Contributors:** {safe_contribs}"
        if len("\n".join(lines) + "\n" + contrib_line) <= max_length:
            lines.append(contrib_line)
        else:
            trunc_marker = "\n… *(see attached `.md` file for full release notes)*"
            while lines and len("\n".join(lines) + trunc_marker) > max_length:
                lines.pop()
            lines.append(trunc_marker)

    return "\n".join(lines)[:max_length]
