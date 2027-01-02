"""Out-of-office (OOO) availability parsing, validation, and formatting helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

MAX_OOO_DAYS = 90
MAX_OOO_REASON_CHARS = 120


def parse_ooo_duration(
    *,
    days: int | None = None,
    until: str | None = None,
    now: datetime | None = None,
) -> datetime:
    """Resolve an OOO end timestamp (UTC) from ``days`` or an ISO ``until`` date/timestamp.

    Raises ValueError on missing, non-positive, past, or excessive (> 90 days) inputs.
    """
    ref = _ensure_utc(now or datetime.now(timezone.utc))

    if days is not None and until is not None and until.strip():
        raise ValueError("Provide either `days` or `until`, not both.")

    if until is not None and until.strip():
        text = until.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(
                "Invalid `until` date. Use YYYY-MM-DD or an ISO-8601 UTC timestamp."
            ) from exc
        # Date-only string (e.g. 2026-12-20) -> end of that UTC day (23:59:59)
        if len(until.strip()) == 10 and parsed.hour == 0 and parsed.minute == 0 and parsed.second == 0:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        try:
            target = _ensure_utc(parsed)
        except OverflowError as exc:
            raise ValueError(
                "Invalid `until` date. Use YYYY-MM-DD or an ISO-8601 UTC timestamp."
            ) from exc
    elif days is not None:
        if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > MAX_OOO_DAYS:
            raise ValueError(f"`days` must be an integer between 1 and {MAX_OOO_DAYS}.")
        target = ref + timedelta(days=days)
    else:
        raise ValueError("Specify either `days` (1–90) or an `until` date (YYYY-MM-DD).")

    if target <= ref:
        raise ValueError("The out-of-office end time must be in the future.")
    if target - ref > timedelta(days=MAX_OOO_DAYS):
        raise ValueError(f"Out-of-office duration cannot exceed {MAX_OOO_DAYS} days.")
    return target


def sanitize_ooo_reason(reason: str | None) -> str | None:
    """Normalize and cap an optional OOO reason string."""
    if not isinstance(reason, str):
        return None
    cleaned = " ".join(reason.split()).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_OOO_REASON_CHARS:
        return cleaned[: MAX_OOO_REASON_CHARS - 1] + "…"
    return cleaned


def format_ooo_status_message(record: dict | None) -> str:
    """Format an OOO status response for Discord."""
    if not record:
        return "You are currently marked as **available** for review assignments."
    until = str(record.get("unavailable_until") or "")[:16].replace("T", " ")
    reason = record.get("reason")
    msg = f"You are currently **out of office** until `{until} UTC`."
    if reason:
        msg += f"\nReason: {reason}"
    return msg


def _escape_discord_markdown(text: str) -> str:
    """Escape Discord Markdown characters so untrusted OOO reasons cannot inject links or styling."""
    return "".join(f"\\{ch}" if ch in "\\*_`~|[]()<>#" else ch for ch in text)


def format_ooo_list_message(
    records: list[dict] | tuple[dict, ...],
    *,
    limit: int = 3900,
) -> str:
    """Format active OOO contributor records for ``/ooo list`` (stays within embed limit)."""
    if not records:
        return "No contributors are currently marked out of office."

    max_len = max(1, limit)
    marker_reserve = len("\n…and 9999 more")
    budget = max(0, max_len - marker_reserve)
    lines: list[str] = []
    used = 0
    for idx, record in enumerate(records):
        discord_id = str(record.get("discord_user_id") or "").strip()
        github_user = str(record.get("github_user") or "").strip()
        until = str(record.get("unavailable_until") or "")[:16].replace("T", " ")
        mention = f"<@{discord_id}>" if discord_id else "unknown"
        gh_part = f" (`{github_user}`)" if github_user else ""
        until_part = f"`{until} UTC`" if until else "`unknown`"
        entry = f"• {mention}{gh_part} - until {until_part}"
        reason = sanitize_ooo_reason(record.get("reason"))
        if reason:
            entry += f"\n  Reason: {_escape_discord_markdown(reason)}"

        cost = len(entry) + (1 if lines else 0)
        if used + cost > budget:
            remaining = len(records) - idx
            if not lines:
                marker = f"\n…and {remaining - 1} more" if remaining > 1 else ""
                available = max_len - len(marker)
                if available <= 0:
                    return marker.lstrip("\n")[:max_len]
                if len(entry) > available:
                    entry = entry[: max(0, available - 1)] + "…" if available > 1 else entry[:available]
                lines.append(entry)
                if marker:
                    lines.append(marker.lstrip("\n"))
                break
            lines.append(f"…and {remaining} more")
            break
        lines.append(entry)
        used += cost

    return "\n".join(lines)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
