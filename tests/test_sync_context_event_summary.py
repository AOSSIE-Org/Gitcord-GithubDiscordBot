"""The sync event summary must not report adapter event types as unknown (#474)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

from ghdcbot.logging.sync_context import SyncSession


ADAPTER_EVENT_TYPES = (
    "issue_opened",
    "issue_assigned",
    "issue_unassigned",
    "issue_closed",
    "issue_reopened",
    "pr_opened",
    "pr_merged",
    "pr_merged_with_failed_ci",
    "pr_reviewed",
    "pr_review_requested",
    "pr_closed",
    "pr_reopened",
    "pr_reverted",
    "comment",
    "helpful_comment",
)


def test_event_summary_reports_no_unknown_for_adapter_event_types(caplog) -> None:
    events = [SimpleNamespace(event_type=event_type) for event_type in ADAPTER_EVENT_TYPES]

    with caplog.at_level(logging.INFO, logger="Orchestrator"):
        SyncSession().log_event_summary(events)

    summary = next(record for record in caplog.records if record.getMessage() == "GitHub event summary")
    assert "unknown" not in summary.__dict__, summary.__dict__
    for event_type in ADAPTER_EVENT_TYPES:
        assert summary.__dict__[event_type] == 1


def test_event_summary_counts_events_it_does_not_recognise(caplog) -> None:
    """An event the summary has no field for must still be counted as unknown."""
    events = [
        SimpleNamespace(event_type="not_a_real_event"),
        SimpleNamespace(event_type=""),
        SimpleNamespace(event_type=42),
        SimpleNamespace(),
    ]

    with caplog.at_level(logging.INFO, logger="Orchestrator"):
        SyncSession().log_event_summary(events)

    summary = next(record for record in caplog.records if record.getMessage() == "GitHub event summary")
    assert summary.__dict__["unknown"] == 4, summary.__dict__
    assert "not_a_real_event" not in summary.__dict__
