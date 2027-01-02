"""Audit export filtering and formatting (read-only, pure functions)."""

from __future__ import annotations

from datetime import datetime, timezone


def filter_audit_events(
    events: list[dict],
    *,
    user: str | None = None,
    event_type: str | None = None,
    from_time: datetime | None = None,
    to_time: datetime | None = None,
) -> list[dict]:
    """Filter audit events by user, event_type, and time range.
    
    Args:
        events: List of audit event dicts
        user: Match actor_id, or github_user or discord_user_id in context.
            GitHub logins are matched case-insensitively.
        event_type: Exact match on event_type field
        from_time: Inclusive lower bound (UTC)
        to_time: Inclusive upper bound (UTC)
    
    Returns:
        Filtered list of events (same structure, no mutation)
    """
    filtered = events
    if user:
        wanted = user.strip().lower()
        filtered = [e for e in filtered if wanted in _event_users(e)]
    if event_type:
        filtered = [e for e in filtered if e.get("event_type") == event_type]
    if from_time:
        from_time_utc = _ensure_utc(from_time)
        max_datetime = datetime.max.replace(tzinfo=timezone.utc)
        filtered = [
            e
            for e in filtered
            if (ts := _try_parse_timestamp(e.get("timestamp", ""))) is not None
            and ts != max_datetime
            and ts >= from_time_utc
        ]
    if to_time:
        to_time_utc = _ensure_utc(to_time)
        max_datetime = datetime.max.replace(tzinfo=timezone.utc)
        filtered = [
            e
            for e in filtered
            if (ts := _try_parse_timestamp(e.get("timestamp", ""))) is not None
            and ts != max_datetime
            and ts <= to_time_utc
        ]
    return filtered


def format_audit_csv(events: list[dict]) -> str:
    """Format audit events as CSV.
    
    Columns: ts, event_type, github_user, discord_user_id, repo, target, details
    """
    import csv
    import io
    import json
    
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts", "event_type", "github_user", "discord_user_id", "repo", "target", "details"])
    for e in events:
        context = _normalize_context(e)
        github_user = context.get("github_user", "")
        discord_user_id = (
            e.get("actor_id", "")
            if e.get("actor_type") == "discord_user"
            else context.get("discord_user_id", "")
        )
        repo = context.get("repo", "")
        target = context.get("target", "") or context.get("location", "") or ""
        details = json.dumps(context, separators=(",", ":"))
        w.writerow([
            e.get("timestamp", ""),
            e.get("event_type", ""),
            github_user,
            discord_user_id,
            repo,
            target,
            details,
        ])
    return buf.getvalue()


def _md_cell(value: object) -> str:
    r"""Make a value safe inside one Markdown table cell (no extra columns or lines).

    Backslashes are escaped first: a value that already contains ``\|`` would otherwise turn
    into ``\\|``, which a GFM renderer reads as a literal backslash followed by an unescaped
    pipe, splitting the row.
    """
    text = str(value).replace("\\", "\\\\").replace("|", "\\|")
    return " ".join(text.splitlines())


def format_audit_markdown(events: list[dict]) -> str:
    """Format audit events as Markdown table, grouped by event_type.
    
    Groups events by event_type, sorts by timestamp ascending.
    """
    if not events:
        return "# Audit Events\n\nNo events found.\n"
    
    # Group by event_type
    by_type: dict[str, list[dict]] = {}
    for e in events:
        et = e.get("event_type", "unknown")
        by_type.setdefault(et, []).append(e)
    
    # Sort event types, then sort events within each group by timestamp
    lines = ["# Audit Events\n"]
    for event_type in sorted(by_type.keys()):
        group_events = sorted(by_type[event_type], key=_markdown_time_key)
        lines.append(f"## {event_type}\n")
        lines.append("| Timestamp | Actor | GitHub User | Details |")
        lines.append("|-----------|-------|-------------|---------|")
        for e in group_events:
            context = _normalize_context(e)
            github_user = context.get("github_user", "")
            actor_type = e.get("actor_type", "")
            actor_id = e.get("actor_id", "")
            actor = f"{actor_type}:{actor_id}" if actor_id else actor_type
            details_parts = []
            for k, v in context.items():
                if k not in ("github_user",):
                    details_parts.append(f"{k}={v}")
            details = ", ".join(details_parts) or "—"
            ts = e.get("timestamp", "")
            lines.append(
                f"| {_md_cell(ts)} | {_md_cell(actor)} | {_md_cell(github_user)} | {_md_cell(details)} |"
            )
        lines.append("")
    return "\n".join(lines)


def _markdown_time_key(event: dict) -> tuple[bool, datetime | None]:
    """Sort by instant, keeping undated or unparseable rows in the report."""
    timestamp = event.get("timestamp")
    if isinstance(timestamp, str) and timestamp:
        try:
            return False, _parse_timestamp(timestamp)
        except (ValueError, OverflowError):
            # Older records can contain free-form timestamps.
            pass
    return True, None


def _normalize_context(event: dict) -> dict:
    """Return event context as a dict, coercing None or non-dict values to {}."""
    context = event.get("context")
    return context if isinstance(context, dict) else {}


def _event_users(event: dict) -> set[str]:
    """Lowercased actor ID, GitHub login(s) and Discord user ID(s) that an event is about."""
    context = _normalize_context(event)
    values: list[object] = [
        event.get("actor_id"),
        context.get("github_user"),
        context.get("discord_user_id"),
    ]
    for key in ("assignees", "discord_ids"):
        items = context.get(key)
        if isinstance(items, (list, tuple, set)):
            values.extend(items)
    return {str(value).strip().lower() for value in values if value}


def _ensure_utc(value: datetime) -> datetime:
    """Normalize timestamps to UTC with tzinfo."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _try_parse_timestamp(value: object) -> datetime | None:
    """Parse an audit event timestamp, returning None if non-string or malformed."""
    if not isinstance(value, str):
        return None
    try:
        return _parse_timestamp(value)
    except (ValueError, OverflowError):
        return None


def _parse_timestamp(value: str) -> datetime:
    """Parse ISO-8601 timestamp to UTC datetime.
    
    Returns datetime.max for empty values to ensure events with missing timestamps
    are excluded from time-range checks (>= from_time and <= to_time).
    """
    if not value:
        return datetime.max.replace(tzinfo=timezone.utc)
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if "Z" in text or "z" in text:
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
