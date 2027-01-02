"""Helpers for /issue: list recent open issues for a repository."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ghdcbot.config.access import cfg_get
from ghdcbot.engine.issue_assignment import resolve_github_to_discord
from ghdcbot.engine.pr_status import (
    get_configured_repo_names,
    is_repo_allowed,
)

_MAX_MESSAGE_CHARS = 1900
_MAX_LABEL_DISPLAY_CHARS = 100
_DEFAULT_LIMIT = 10
_MAX_LIMIT = 50


def clamp_issue_limit(limit: int | None = None) -> int:
    """Normalize limit for /issue (default 10, min 1, max 50)."""
    raw = _DEFAULT_LIMIT if limit is None else int(limit)
    return max(1, min(raw, _MAX_LIMIT))


def normalize_issue_labels(label: str | None) -> str | None:
    """Turn the /issue label option into GitHub's comma-separated ``labels`` value.

    Spaces inside a label are kept ("good first issue"); empty entries are dropped.
    Returns None when nothing usable is left.
    """
    names = [part.strip() for part in (label or "").split(",")]
    joined = ",".join(name for name in names if name)
    return joined or None


def filter_open_issues(items: Iterable[dict], limit: int = 10) -> list[dict]:
    """Filter out PRs and non-open issues, returning up to ``limit`` issues."""
    n = clamp_issue_limit(limit)
    filtered: list[dict] = []
    for item in items:
        # GitHub /issues endpoint returns both issues and PRs.
        # PRs always have a "pull_request" key in the payload.
        if "pull_request" in item:
            continue
        state = str(item.get("state") or "").strip().lower()
        if state != "open":
            continue
        filtered.append(item)
        if len(filtered) >= n:
            break
    return filtered


def _suppress_discord_embed(url: str) -> str:
    """Wrap URL in <> so Discord does not render a link preview embed."""
    text = (url or "").strip()
    if not text:
        return text
    if text.startswith("<") and text.endswith(">"):
        return text
    return f"<{text}>"


def _build_github_to_discord_map(storage: Any) -> dict[str, str] | None:
    """Load verified GitHub->Discord mappings once to avoid N+1 SQLite queries."""
    if storage is None:
        return None
    verified = getattr(storage, "list_verified_identity_mappings", None)
    if not callable(verified):
        return None
    lookup: dict[str, str] = {}
    for mapping in verified() or ():
        gh = (
            getattr(mapping, "github_user", None)
            or (mapping.get("github_user") if isinstance(mapping, dict) else None)
        )
        discord_id = (
            getattr(mapping, "discord_user_id", None)
            or (mapping.get("discord_user_id") if isinstance(mapping, dict) else None)
        )
        if gh and discord_id:
            lookup[str(gh).strip().removeprefix("@").strip().lower()] = str(discord_id)
    return lookup


def format_single_issue_entry(
    issue: dict,
    org: str,
    repo: str,
    storage: Any = None,
    *,
    github_to_discord: Mapping[str, str] | None = None,
) -> list[str]:
    """Format a single issue into markdown lines.

    Includes:
    - Issue number & title with link (<> embeds suppressed)
    - Status (Open 🟢)
    - Who opened it (resolving Discord ID if linked)
    - Comments count
    - Labels (if any)
    """
    number = issue.get("number", "?")
    title = (issue.get("title") or "No title").strip()
    url = issue.get("html_url") or f"https://github.com/{org}/{repo}/issues/{number}"
    suppressed_url = _suppress_discord_embed(str(url))

    # Author resolution
    author = (issue.get("user") or {}).get("login") or "unknown"
    author_display = author
    if github_to_discord is not None:
        discord_id = github_to_discord.get(author.strip().removeprefix("@").strip().lower())
        if discord_id:
            author_display = f"<@{discord_id}> ({author})"
    elif storage is not None:
        discord_id = resolve_github_to_discord(storage, author)
        if discord_id:
            author_display = f"<@{discord_id}> ({author})"

    # Comments count
    comments = int(issue.get("comments") or 0)
    comments_str = f"💬 {comments} comment" + ("s" if comments != 1 else "")

    # Labels
    raw_labels = issue.get("labels") or []
    label_names = [
        lbl.get("name")
        for lbl in raw_labels
        if isinstance(lbl, dict) and lbl.get("name")
    ]
    label_str = f"🏷️ {', '.join(label_names)}" if label_names else ""

    meta_parts = [
        "Status: `Open 🟢`",
        f"Opened by: {author_display}",
        comments_str,
    ]
    if label_str:
        meta_parts.append(label_str)

    title_line = f"• [#{number}]({suppressed_url}) — **{title}**"
    meta_line = "  " + " • ".join(meta_parts)

    return [title_line, meta_line]


def _chunk_message_lines(lines: Sequence[str], *, max_chars: int = _MAX_MESSAGE_CHARS) -> list[str]:
    """Pack lines into Discord-sized messages; continue with a short marker."""
    if not lines:
        return [""]

    limit = int(max_chars)
    if limit < 1:
        raise ValueError("max_chars must be at least 1")

    continuation = "*(continued)*"
    non_empty_indexes = [index for index, line in enumerate(lines) if line]
    if not non_empty_indexes:
        return [""]
    first_non_empty = non_empty_indexes[0]
    last_non_empty = non_empty_indexes[-1]

    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    pending_continuation = False

    def flush() -> None:
        nonlocal current, current_len, pending_continuation
        if not current:
            return
        chunks.append("\n".join(current).rstrip("\n"))
        current = []
        current_len = 0
        pending_continuation = True

    for index, raw_line in enumerate(lines):
        line = raw_line
        if not line and (index <= first_non_empty or index >= last_non_empty):
            continue
        if not line:
            if current and current_len + 1 <= limit:
                current.append(line)
                current_len += 1
            else:
                flush()
            continue
        if len(line) > limit:
            line = line[: limit - 1] + "…" if limit > 1 else "…"

        if pending_continuation:
            pending_continuation = False
            if len(continuation) + 1 + len(line) <= limit:
                current = [continuation]
                current_len = len(continuation)
                current.append(line)
                current_len += 1 + len(line)
                continue
            current = [line]
            current_len = len(line)
            continue

        add_len = len(line) + (1 if current else 0)
        if current and current_len + add_len > limit:
            flush()
            pending_continuation = False
            if len(continuation) + 1 + len(line) <= limit:
                current = [continuation]
                current_len = len(continuation)
                current.append(line)
                current_len += 1 + len(line)
                continue
            current = [line]
            current_len = len(line)
            continue

        if current:
            current.append(line)
            current_len += add_len
        else:
            current = [line]
            current_len = len(line)

    flush()
    return chunks or [""]


def format_issue_list_messages(
    issues: Sequence[dict],
    org: str,
    repo: str,
    limit: int = 10,
    storage: Any = None,
    label: str | None = None,
    unassigned: bool = False,
) -> list[str]:
    """Build one or more Discord messages under the length limit."""
    n = clamp_issue_limit(limit)
    if not issues:
        filters: list[str] = []
        if label:
            shown_label = label
            if len(shown_label) > _MAX_LABEL_DISPLAY_CHARS:
                shown_label = shown_label[: _MAX_LABEL_DISPLAY_CHARS - 1] + "…"
            filters.append(f"label **{shown_label}**")
        if unassigned:
            filters.append("no assignee")
        if filters:
            return [f"No open issues found in **{repo}** with {' and '.join(filters)}."]
        return [f"No open issues found in **{repo}**."]

    header = f"Recent Open Issues in **{repo}** — last {len(issues)} (limit {n})"
    lines = [header, ""]
    github_to_discord = _build_github_to_discord_map(storage)

    for issue in issues:
        lines.extend(
            format_single_issue_entry(
                issue,
                org=org,
                repo=repo,
                storage=storage,
                github_to_discord=github_to_discord,
            )
        )
        lines.append("")

    while lines and lines[-1] == "":
        lines.pop()

    return _chunk_message_lines(lines, max_chars=_MAX_MESSAGE_CHARS)


def resolve_repo_for_issue(
    config: Any,
    channel_id: int | str | None = None,
    channel_name: str | None = None,
    repo: str | None = None,
    *,
    parent_channel_id: int | str | None = None,
    parent_channel_name: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve repository name for an issue listing query.

    Resolution order:
    1. Explicit ``repo`` argument (validated against config filters).
    2. Current channel (``pr_open_channels`` match, then channel name match).
    3. Thread parent channel (``pr_open_channels`` match, then parent channel name match).
    4. Exactly one configured repository in Gitcord config.
    5. Returns error prompting user to specify repository.
    """
    repo_filter = None
    if config:
        github_cfg = cfg_get(config, "github")
        if github_cfg:
            repo_filter = cfg_get(github_cfg, "repos")

    # 1. Explicit repo argument
    if repo and repo.strip():
        cleaned = repo.strip()
        if not is_repo_allowed(repo_filter, cleaned):
            return None, f"❌ Repository **{cleaned}** is not allowed by Gitcord configuration."
        return cleaned, None

    # Available configured repos
    configured_repos = [
        candidate
        for candidate in get_configured_repo_names(config)
        if is_repo_allowed(repo_filter, candidate)
    ]

    discord_cfg = cfg_get(config, "discord") if config else None
    pr_open_channels = cfg_get(discord_cfg, "pr_open_channels") if discord_cfg else None

    def _match_channel(cid: int | str | None, raw_name: str | None) -> str | None:
        if cid and isinstance(pr_open_channels, dict):
            target_id = str(cid)
            for r, mapped_cid in pr_open_channels.items():
                if str(mapped_cid) == target_id and is_repo_allowed(repo_filter, r):
                    return r
        if raw_name:
            clean_chan = raw_name.strip().lstrip("#").lower().replace("-", "_")
            for r in configured_repos:
                if r.lower().replace("-", "_") == clean_chan:
                    return r
        return None

    # 2. Check current channel (ID in pr_open_channels, then channel_name),
    # 3. Fall back to thread parent channel (parent_channel_id, then parent_channel_name).
    for candidate_id, candidate_name in (
        (channel_id, channel_name),
        (parent_channel_id, parent_channel_name),
    ):
        matched = _match_channel(candidate_id, candidate_name)
        if matched is not None:
            return matched, None

    # 4. If exactly one repository is configured
    if len(configured_repos) == 1:
        return configured_repos[0], None

    # 5. Cannot resolve
    if not configured_repos:
        return None, "❌ No repositories configured in Gitcord."

    return None, "❌ Could not auto-detect repository from this channel. Please run this command in a project channel or specify repo."


DEFAULT_NEWCOMER_LABELS: tuple[str, ...] = ("good first issue", "help wanted")
_MAX_NEWCOMER_SCAN_REPOS = 10


def filter_unassigned_open_issues(items: Iterable[dict], limit: int = 10) -> list[dict]:
    """Return up to ``limit`` open non-PR issues that currently have no assignees."""
    open_issues = filter_open_issues(items, limit=_MAX_LIMIT)
    n = clamp_issue_limit(limit)
    result: list[dict] = []
    for item in open_issues:
        if item.get("assignee") or item.get("assignees"):
            continue
        result.append(item)
        if len(result) >= n:
            break
    return result


def resolve_repos_for_good_first_issues(
    config: Any,
    channel_id: int | str | None = None,
    channel_name: str | None = None,
    repo: str | None = None,
    *,
    parent_channel_id: int | str | None = None,
    parent_channel_name: str | None = None,
) -> tuple[list[str], str | None]:
    """Resolve one target repo (explicit/channel) or fall back to allowed configured repos."""
    if repo and repo.strip():
        resolved, err = resolve_repo_for_issue(
            config=config,
            channel_id=channel_id,
            channel_name=channel_name,
            repo=repo,
            parent_channel_id=parent_channel_id,
            parent_channel_name=parent_channel_name,
        )
        return ([resolved] if resolved else []), err

    resolved, _ = resolve_repo_for_issue(
        config=config,
        channel_id=channel_id,
        channel_name=channel_name,
        repo=None,
        parent_channel_id=parent_channel_id,
        parent_channel_name=parent_channel_name,
    )
    if resolved:
        return [resolved], None

    github_cfg = cfg_get(config, "github") if config else None
    repo_filter = cfg_get(github_cfg, "repos") if github_cfg else None
    configured = [
        r for r in get_configured_repo_names(config) if is_repo_allowed(repo_filter, r)
    ]
    if not configured:
        return [], "❌ No repositories configured in Gitcord."
    return configured[:_MAX_NEWCOMER_SCAN_REPOS], None


def collect_good_first_issues(
    github_adapter: Any,
    org: str,
    repos: Sequence[str],
    *,
    label: str | None = None,
    limit: int = 10,
) -> tuple[list[tuple[str, dict]], list[str]]:
    """Fetch open, unassigned newcomer issues across ``repos``.

    When ``label`` is omitted, queries each label in ``DEFAULT_NEWCOMER_LABELS``
    (OR semantics) and deduplicates by ``(repo, number)``.
    Returns ``(items, failed_repos)`` sorted newest-first up to ``limit``.
    """
    list_issues = getattr(github_adapter, "list_repo_open_issues", None)
    if not callable(list_issues):
        raise TypeError("GitHub adapter does not support list_repo_open_issues")

    n = clamp_issue_limit(limit)
    normalized = normalize_issue_labels(label)
    label_queries: tuple[str, ...] = (
        (normalized,) if normalized else DEFAULT_NEWCOMER_LABELS
    )

    seen: set[tuple[str, Any]] = set()
    collected: list[tuple[str, dict]] = []
    failed_repos: list[str] = []

    for repo_name in repos:
        repo_failed = False
        for lbl in label_queries:
            try:
                raw = list_issues(org, repo_name, n, labels=lbl, unassigned=True)
            except Exception:
                repo_failed = True
                continue
            if raw is None:
                repo_failed = True
                continue
            for item in filter_unassigned_open_issues(raw, limit=n):
                key = (repo_name.lower(), item.get("number"))
                if key not in seen:
                    seen.add(key)
                    collected.append((repo_name, item))
        if repo_failed and not any(r.lower() == repo_name.lower() for r, _ in collected):
            failed_repos.append(repo_name)

    collected.sort(
        key=lambda pair: (str(pair[1].get("created_at") or ""), int(pair[1].get("number") or 0)),
        reverse=True,
    )
    return collected[:n], failed_repos


def format_good_first_issue_messages(
    items: Sequence[tuple[str, dict]],
    org: str,
    *,
    repos: Sequence[str],
    label: str | None = None,
    limit: int = 10,
    storage: Any = None,
) -> list[str]:
    """Format newcomer-friendly open unassigned issues into Discord-sized messages."""
    n = clamp_issue_limit(limit)
    normalized = normalize_issue_labels(label)
    label_desc = (
        f"**{normalized[:_MAX_LABEL_DISPLAY_CHARS]}**"
        if normalized
        else " or ".join(f"`{lbl}`" for lbl in DEFAULT_NEWCOMER_LABELS)
    )
    scope_desc = f"**{repos[0]}**" if len(repos) == 1 else f"**{len(repos)} repositories**"

    if not items:
        return [
            f"🌱 No open, unassigned issues found in {scope_desc} with {label_desc}."
        ]

    header = (
        f"🌱 **Good First Issues** in {scope_desc} — "
        f"{len(items)} unassigned (limit {n}, filter: {label_desc})"
    )
    lines = [header, ""]
    github_to_discord = _build_github_to_discord_map(storage)
    show_repo_prefix = len(repos) > 1

    for repo_name, issue in items:
        entry = format_single_issue_entry(
            issue,
            org=org,
            repo=repo_name,
            storage=storage,
            github_to_discord=github_to_discord,
        )
        if show_repo_prefix and entry:
            entry[0] = entry[0].replace("• [", f"• **{repo_name}** [", 1)
        lines.extend(entry)
        lines.append("")

    while lines and lines[-1] == "":
        lines.pop()

    return _chunk_message_lines(lines, max_chars=_MAX_MESSAGE_CHARS)
