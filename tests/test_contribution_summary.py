from datetime import datetime, timedelta, timezone

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.core.models import ContributionEvent
from ghdcbot.engine import metrics


def test_list_contribution_summaries_counts_activity(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    events = [
        ContributionEvent(
            github_user="alice",
            event_type="issue_opened",
            repo="repo",
            created_at=period_end - timedelta(days=1),
            payload={},
        ),
        ContributionEvent(
            github_user="alice",
            event_type="issue_opened",
            repo="repo",
            created_at=period_end - timedelta(days=1),
            payload={},
        ),
        ContributionEvent(
            github_user="alice",
            event_type="pr_reviewed",
            repo="repo",
            created_at=period_end - timedelta(days=2),
            payload={},
        ),
        ContributionEvent(
            github_user="bob",
            event_type="pr_merged",
            repo="repo",
            created_at=period_end - timedelta(days=3),
            payload={},
        ),
        ContributionEvent(
            github_user="bob",
            event_type="comment",
            repo="repo",
            created_at=period_end - timedelta(days=4),
            payload={},
        ),
        ContributionEvent(
            github_user="carol",
            event_type="issue_opened",
            repo="repo",
            created_at=period_end - timedelta(days=40),
            payload={},
        ),
    ]
    storage.record_contributions(events)

    summaries = storage.list_contribution_summaries(period_start, period_end)

    assert [summary.github_user for summary in summaries] == ["alice", "bob"]

    alice, bob = summaries
    assert alice.issues_opened == 1
    assert alice.prs_opened == 0
    assert alice.prs_merged == 0
    assert alice.prs_reviewed == 1
    assert alice.comments == 0
    assert alice.total_score == 0

    assert bob.issues_opened == 0
    assert bob.prs_opened == 0
    assert bob.prs_merged == 1
    assert bob.prs_reviewed == 0
    assert bob.comments == 1
    assert bob.total_score == 0


def test_pr_opened_and_merged_counted_separately(tmp_path) -> None:
    """A PR opened and merged in the same period must not double-count.

    This is the exact scenario from the bug report: a single PR that is
    opened and later merged should yield prs_opened=1 and prs_merged=1,
    not prs_opened=2.
    """
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    events = [
        ContributionEvent(
            github_user="dave",
            event_type="pr_opened",
            repo="repo",
            created_at=period_end - timedelta(days=10),
            payload={"pr_number": 42},
        ),
        ContributionEvent(
            github_user="dave",
            event_type="pr_merged",
            repo="repo",
            created_at=period_end - timedelta(days=5),
            payload={"pr_number": 42},
        ),
    ]
    storage.record_contributions(events)

    summaries = storage.list_contribution_summaries(period_start, period_end)

    assert len(summaries) == 1
    dave = summaries[0]
    assert dave.github_user == "dave"
    assert dave.prs_opened == 1
    assert dave.prs_merged == 1


def test_pr_opened_before_window_and_merged_within_window(tmp_path) -> None:
    """A PR opened before period_start but merged within the period must not count as opened.

    Only the pr_merged event occurred inside the window, so prs_opened must be 0
    and prs_merged must be 1.
    """
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    events = [
        ContributionEvent(
            github_user="eve",
            event_type="pr_opened",
            repo="repo",
            created_at=period_end - timedelta(days=45),
            payload={"pr_number": 55},
        ),
        ContributionEvent(
            github_user="eve",
            event_type="pr_merged",
            repo="repo",
            created_at=period_end - timedelta(days=5),
            payload={"pr_number": 55},
        ),
    ]
    storage.record_contributions(events)

    summaries = storage.list_contribution_summaries(period_start, period_end)

    assert len(summaries) == 1
    eve = summaries[0]
    assert eve.github_user == "eve"
    assert eve.prs_opened == 0
    assert eve.prs_merged == 1


def test_list_contribution_summaries_rejects_deprecated_scoring_args(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    with pytest.raises(ValueError, match="Score arguments are deprecated"):
        storage.list_contribution_summaries(period_start, period_end, weights={"pr_merged": 10})

    with pytest.raises(ValueError, match="Score arguments are deprecated"):
        storage.list_contribution_summaries(
            period_start, period_end, difficulty_weights={"easy": 5}
        )


def test_list_contribution_summaries_case_insensitive_aggregation(tmp_path) -> None:
    """Events with different GitHub login casing are merged into a single summary."""
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    events = [
        ContributionEvent(
            github_user="OctoCat",
            event_type="issue_opened",
            repo="repo",
            created_at=period_end - timedelta(days=10),
            payload={"issue_number": 1},
        ),
        ContributionEvent(
            github_user="octocat",
            event_type="pr_opened",
            repo="repo",
            created_at=period_end - timedelta(days=8),
            payload={"pr_number": 2},
        ),
        ContributionEvent(
            github_user="OCTOCAT",
            event_type="comment",
            repo="repo",
            created_at=period_end - timedelta(days=6),
            payload={"comment_id": 3},
        ),
        ContributionEvent(
            github_user="octoCat",
            event_type="pr_merged",
            repo="repo",
            created_at=period_end - timedelta(days=4),
            payload={"pr_number": 2},
        ),
    ]
    storage.record_contributions(events)

    summaries = storage.list_contribution_summaries(period_start, period_end)
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.github_user.lower() == "octocat"
    assert summary.issues_opened == 1
    assert summary.prs_opened == 1
    assert summary.comments == 1
    assert summary.prs_merged == 1


def test_list_contribution_summaries_canonical_casing_from_identity_links(tmp_path) -> None:
    """When a linked identity exists, the canonical username casing is used in the summary."""
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    storage.create_identity_claim(
        discord_user_id="123456",
        github_user="OctoCat",
        verification_code="code123",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    storage.mark_identity_verified("123456", "OctoCat")

    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    events = [
        ContributionEvent(
            github_user="octocat",
            event_type="issue_opened",
            repo="repo",
            created_at=period_end - timedelta(days=5),
            payload={"issue_number": 99},
        ),
    ]
    storage.record_contributions(events)

    summaries = storage.list_contribution_summaries(period_start, period_end)
    assert len(summaries) == 1
    assert summaries[0].github_user == "OctoCat"
    assert summaries[0].issues_opened == 1


def test_list_contribution_summaries_unverified_claim_ignored(tmp_path) -> None:
    """An unverified or pending identity claim does not override the contribution's casing."""
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    storage.create_identity_claim(
        discord_user_id="123456",
        github_user="octocat",
        verification_code="code123",
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )

    period_end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    period_start = period_end - timedelta(days=30)

    events = [
        ContributionEvent(
            github_user="OctoCat",
            event_type="issue_opened",
            repo="repo",
            created_at=period_end - timedelta(days=5),
            payload={"issue_number": 100},
        ),
    ]
    storage.record_contributions(events)

    summaries = storage.list_contribution_summaries(period_start, period_end)
    assert len(summaries) == 1
    assert summaries[0].github_user == "OctoCat"
    assert summaries[0].issues_opened == 1


def test_build_contribution_summary_message_normalizes_naive_now(monkeypatch):
    observed_windows = []

    def fake_get_contribution_metrics(storage, period_start, period_end, weights=None):
        assert period_start.tzinfo == timezone.utc
        assert period_end.tzinfo == timezone.utc
        observed_windows.append((period_start, period_end))
        return []
    monkeypatch.setattr(
        metrics,
        "get_contribution_metrics",
        fake_get_contribution_metrics,
    )

    naive_now = datetime(2024, 1, 31, 12, 0, 0)

    result = metrics.build_contribution_summary_message(
        storage=None,
        github_user="alice",
        now=naive_now,
    )

    assert len(observed_windows) == 2
    assert "Last 7 days:" in result
    assert "Last 30 days:" in result
