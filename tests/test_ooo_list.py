"""Tests for the /ooo list formatter and storage integration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.engine.availability import format_ooo_list_message


def test_format_ooo_list_message_empty() -> None:
    assert format_ooo_list_message([]) == "No contributors are currently marked out of office."


def test_format_ooo_list_message_renders_entries_and_sanitizes_reason() -> None:
    records = [
        {
            "discord_user_id": "111",
            "github_user": "alice",
            "unavailable_until": "2027-01-10T23:59:59+00:00",
            "reason": "  On   vacation\nnext week ",
        },
        {
            "discord_user_id": "222",
            "github_user": None,
            "unavailable_until": "2027-01-12T08:30:00+00:00",
            "reason": None,
        },
    ]

    result = format_ooo_list_message(records)

    assert "• <@111> (`alice`) - until `2027-01-10 23:59 UTC`" in result
    assert "  Reason: On vacation next week" in result
    assert "• <@222> - until `2027-01-12 08:30 UTC`" in result
    assert "Reason: None" not in result


def test_format_ooo_list_message_truncates_at_limit() -> None:
    records = [
        {
            "discord_user_id": str(i),
            "github_user": f"user-{i}",
            "unavailable_until": "2027-01-10T23:59:59+00:00",
            "reason": "Away for exams",
        }
        for i in range(10)
    ]

    result = format_ooo_list_message(records, limit=180)

    assert "…and " in result
    assert " more" in result
    assert len(result) <= 180


def test_format_ooo_list_message_with_sqlite_active_and_expired(tmp_path) -> None:
    now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    storage.set_contributor_ooo("101", "active-dev", now + timedelta(days=3), reason="Conference")
    storage.set_contributor_ooo("202", "expired-dev", now - timedelta(days=1), reason="Old")

    active = storage.list_active_ooo_contributors(now=now)
    rendered = format_ooo_list_message(active)

    assert len(active) == 1
    assert "<@101>" in rendered
    assert "`active-dev`" in rendered
    assert "Conference" in rendered
    assert "expired-dev" not in rendered
