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
