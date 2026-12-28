"""Read-only helpers for listing a contributor's open pull requests."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable, Sequence

from ghdcbot.engine.pr_list import filter_prs_by_repo


def list_open_prs_for_author(
    open_prs: Iterable[dict],
    github_user: str,
    repo: str | None = None,
) -> list[dict]:
    """Return open PR dicts authored by github_user, newest first."""
    target = github_user.strip().lower()
    matched = [
        pr
        for pr in open_prs
        if (pr.get("author") or "").strip().lower() == target
    ]
    matched = filter_prs_by_repo(matched, repo)
    return sorted(matched, key=_opened_at_sort_key, reverse=True)


def format_open_prs_report(
    *,
    contributor_mention: str,
    github_user: str,
    prs: Sequence[dict],
    org: str,
    max_items: int = 20,
    repo: str | None = None,
    incomplete: bool = False,
) -> str:
    """Build a Discord message listing open PRs for a contributor."""
    header = f"Open PRs for {contributor_mention} (GitHub: {github_user})"
    repo_name = (repo or "").strip()
    if repo_name:
        header = f"{header} in `{repo_name}`"
    warning = "⚠️ GitHub returned incomplete search results, so some PRs may be missing."
    if not prs:
        if incomplete:
            return f"{header}\n\n{warning}"
        scope = f"`{repo_name}`" if repo_name else "configured repos"
        return f"{header}\n\nNo open PRs found in {scope}."

    lines = [header, ""]
    if incomplete:
        lines.extend([warning, ""])
    shown = list(prs[:max_items])
    for index, pr in enumerate(shown, start=1):
        repo = pr.get("repo", "?")
        number = pr.get("number", "?")
        title = (pr.get("title") or "No title").strip()
        if len(title) > 80:
            title = f"{title[:77]}..."
        opened = _format_opened_at(pr.get("created_at"))
        url = pr.get("html_url") or f"https://github.com/{org}/{repo}/pull/{number}"
        lines.append(f"{index}. **{repo}**#{number} — {title}")
        lines.append(f"   opened {opened}")
        lines.append(f"   {url}")

    remaining = len(prs) - len(shown)
    if remaining > 0:
        lines.append("")
        lines.append(f"…and {remaining} more open PR(s) not shown.")
    return "\n".join(lines)


# Discord message hard limit is 2000; keep room for headers and formatting.
_MAX_MESSAGE_CHARS = 1900


def chunk_open_prs_report(
    report: str,
    *,
    max_chars: int = _MAX_MESSAGE_CHARS,
) -> list[str]:
    """Split an open-prs report into Discord-safe chunks on line boundaries without cutting PR entries."""
    if len(report) <= max_chars:
        return [report]

    lines = report.split("\n")
    entries: list[list[str]] = []
    current_entry: list[str] = []

    for line in lines:
        if line.startswith("   ") and current_entry:
            current_entry.append(line)
        else:
            if current_entry:
                entries.append(current_entry)
            current_entry = [line]
    if current_entry:
        entries.append(current_entry)

    chunks: list[str] = []
    current_chunk_lines: list[str] = []
    current_chunk_len = 0

    for entry in entries:
        entry_text = "\n".join(entry)
        add_len = len(entry_text) + (1 if current_chunk_lines else 0)

        if current_chunk_lines and current_chunk_len + add_len > max_chars:
            chunks.append("\n".join(current_chunk_lines))
            current_chunk_lines = []
            current_chunk_len = 0
            add_len = len(entry_text)

        current_chunk_lines.extend(entry)
        current_chunk_len += add_len

    if current_chunk_lines:
        chunks.append("\n".join(current_chunk_lines))

    return chunks or [report]


def format_open_prs_messages(
    *,
    contributor_mention: str,
    github_user: str,
    prs: Sequence[dict],
    org: str,
    max_items: int = 20,
    repo: str | None = None,
    incomplete: bool = False,
    max_chars: int = _MAX_MESSAGE_CHARS,
) -> list[str]:
    """Build one or more Discord messages listing open PRs under the length limit."""
    report = format_open_prs_report(
        contributor_mention=contributor_mention,
        github_user=github_user,
        prs=prs,
        org=org,
        max_items=max_items,
        repo=repo,
        incomplete=incomplete,
    )
    return chunk_open_prs_report(report, max_chars=max_chars)


def _opened_at_sort_key(pr: dict) -> datetime:
    parsed = _parse_created_at(pr.get("created_at"))
    return parsed or datetime.min.replace(tzinfo=timezone.utc)


def _parse_created_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_opened_at(value: object) -> str:
    parsed = _parse_created_at(value)
    if parsed is None:
        return "unknown time"
    return parsed.strftime("%Y-%m-%d %H:%M UTC")
