"""Tests for PR context preview feature."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from ghdcbot.engine.pr_context import (
    build_pr_embed,
    current_review_states,
    determine_mentor_signal,
    fetch_pr_context,
    format_idle_duration,
    format_relative_time,
    parse_pr_url,
)


def _review(login: str, state: str) -> dict:
    return {"user": {"login": login}, "state": state}


def test_current_review_states_keeps_each_reviewers_latest_verdict() -> None:
    reviews = [
        _review("alice", "CHANGES_REQUESTED"),
        _review("bob", "APPROVED"),
        _review("Alice", "APPROVED"),  # login casing differs
        _review("bob", "COMMENTED"),  # a comment does not change bob's approval
        _review("carol", "CHANGES_REQUESTED"),
        _review("carol", "DISMISSED"),
    ]
    assert current_review_states(reviews) == ["APPROVED", "APPROVED", "DISMISSED"]


def test_current_review_states_counts_reviews_without_login_separately() -> None:
    reviews = [{"state": "APPROVED"}, {"state": "APPROVED", "user": None}, {"state": "COMMENTED"}]
    assert current_review_states(reviews) == ["APPROVED", "APPROVED"]


def test_approval_after_requested_changes_is_ready_to_merge() -> None:
    """A reviewer who requested changes and then approved no longer blocks the PR."""
    pr = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "contributor"},
        "html_url": "https://github.com/owner/repo/pull/1",
    }
    reviews = [_review("mentor", "CHANGES_REQUESTED"), _review("mentor", "APPROVED")]

    assert determine_mentor_signal(pr, reviews, "success", True) == "Ready to merge"
    embed = build_pr_embed(pr, "owner", "repo", reviews, "success", None)
    checks = next(f for f in embed["fields"] if f["name"] == "Checks")
    assert checks["value"].splitlines() == ["CI: Success", "Reviews: 1 approval"]


def test_parse_pr_url_valid() -> None:
    """Test parsing valid GitHub PR URLs."""
    assert parse_pr_url("https://github.com/owner/repo/pull/123") == ("owner", "repo", 123)
    assert parse_pr_url("https://github.com/owner/repo/pull/123/") == ("owner", "repo", 123)
    assert parse_pr_url("github.com/owner/repo/pull/456") == ("owner", "repo", 456)
    assert parse_pr_url("http://github.com/owner/repo/pull/789") == ("owner", "repo", 789)


def test_parse_pr_url_invalid() -> None:
    """Test parsing invalid URLs returns None."""
    assert parse_pr_url("not a url") is None
    assert parse_pr_url("https://github.com/owner/repo") is None
    assert parse_pr_url("https://github.com/owner/repo/issues/123") is None
    assert parse_pr_url("https://gitlab.com/owner/repo/pull/123") is None
    assert parse_pr_url("") is None


def test_parse_pr_url_rejects_lookalike_and_unsafe_hosts() -> None:
    assert parse_pr_url("https://notgithub.com/owner/repo/pull/1") is None
    assert parse_pr_url("https://evil.com/github.com/owner/repo/pull/1") is None
    assert parse_pr_url("https://github.com.evil.com/owner/repo/pull/1") is None
    assert parse_pr_url("https://user@github.com/owner/repo/pull/1") is None
    assert parse_pr_url("https://github.com:8443/owner/repo/pull/1") is None
    assert parse_pr_url("ftp://github.com/owner/repo/pull/1") is None


def test_parse_pr_url_rejects_malformed_paths() -> None:
    assert parse_pr_url("https://github.com/owner/repo/pull/12abc") is None
    assert parse_pr_url("https://github.com/owner/repo/pull/0") is None
    assert parse_pr_url("https://github.com/../repo/pull/1") is None
    assert parse_pr_url("https://github.com/owner/repo/pulls/1") is None


def test_parse_pr_url_accepts_www_and_pr_subpages() -> None:
    assert parse_pr_url("https://www.github.com/owner/repo/pull/5") == ("owner", "repo", 5)
    assert parse_pr_url("https://github.com/owner/repo/pull/5/files") == ("owner", "repo", 5)
    assert parse_pr_url("https://github.com/owner/repo/pull/5#issuecomment-1") == (
        "owner",
        "repo",
        5,
    )


def test_parse_pr_url_finds_url_in_free_text() -> None:
    pr = ("owner", "repo", 42)
    url = "https://github.com/owner/repo/pull/42"
    assert parse_pr_url(f"please review {url} thanks") == pr
    assert parse_pr_url(f"see <{url}>") == pr
    assert parse_pr_url(f"({url}).") == pr
    assert parse_pr_url(f"**{url}**") == pr
    assert parse_pr_url(f"[my PR]({url})") == pr
    assert parse_pr_url(f"PR:{url}") == pr
    assert parse_pr_url(f"||{url}||") == pr
    assert parse_pr_url("https://notgithub.com/a/b/pull/1 https://github.com/a/b/pull/2") == (
        "a",
        "b",
        2,
    )
    assert parse_pr_url("just chatting, no links here") is None


def test_parse_pr_url_handles_markdown_underscores_and_identifier_edges() -> None:
    pr = ("a", "b", 42)
    url = "https://github.com/a/b/pull/42"
    assert parse_pr_url(f"_{url}_") == pr
    assert parse_pr_url(f"__{url}__") == pr
    assert parse_pr_url(f"see __{url}__ please") == pr
    assert parse_pr_url(f"`{url}`") == pr
    assert parse_pr_url(f"{url}.") == pr
    assert parse_pr_url(f"{url}, thanks") == pr
    # Not a clean PR number.
    assert parse_pr_url("https://github.com/a/b/pull/12-abc") is None
    assert parse_pr_url("https://github.com/a/b/pull/12.5") is None
    assert parse_pr_url("https://github.com/a/b/pull/12_abc") is None
    assert parse_pr_url("https://github.com/a/b/pull/12abc") is None
    # Match must not start inside another hostname.
    assert parse_pr_url("https://\u2603github.com/a/b/pull/1") is None
    assert parse_pr_url("a_github.com/a/b/pull/1") is None
    assert parse_pr_url("xhttps://github.com/a/b/pull/1") is None


def test_format_relative_time() -> None:
    """Test relative time formatting."""
    now = datetime.now(timezone.utc)
    
    # Just now (< 1 minute)
    recent = now - timedelta(seconds=30)
    assert format_relative_time(recent, now) == "Just now"
    
    # Minutes
    minutes_ago = now - timedelta(minutes=5)
    assert format_relative_time(minutes_ago, now) == "5 mins ago"
    assert format_relative_time(now - timedelta(minutes=1), now) == "1 min ago"
    
    # Hours
    hours_ago = now - timedelta(hours=2)
    assert format_relative_time(hours_ago, now) == "2 hours ago"
    assert format_relative_time(now - timedelta(hours=1), now) == "1 hour ago"
    
    # Days
    days_ago = now - timedelta(days=3)
    assert format_relative_time(days_ago, now) == "3 days ago"
    assert format_relative_time(now - timedelta(days=1), now) == "1 day ago"
    
    # Weeks
    weeks_ago = now - timedelta(days=14)
    assert format_relative_time(weeks_ago, now) == "2 weeks ago"
    
    # Months
    months_ago = now - timedelta(days=60)
    assert format_relative_time(months_ago, now) == "2 months ago"
    
    # Years
    years_ago = now - timedelta(days=400)
    assert format_relative_time(years_ago, now) == "1 year ago"
    
    # Unknown
    assert format_relative_time(None, now) == "Unknown"


def test_format_idle_duration() -> None:
    """Test idle duration formatting."""
    now = datetime.now(timezone.utc)
    
    # Active (< 1 hour)
    recent = now - timedelta(minutes=30)
    assert format_idle_duration(recent, now) == "Active"
    
    # Hours
    hours_ago = now - timedelta(hours=2)
    assert format_idle_duration(hours_ago, now) == "Idle for 2 hours"
    
    # Days
    days_ago = now - timedelta(days=3)
    assert format_idle_duration(days_ago, now) == "Idle for 3 days"
    
    # Unknown
    assert format_idle_duration(None, now) == "Unknown"


def test_format_relative_time_normalizes_naive_datetimes() -> None:
    """Naive timestamp or now inputs should default to UTC without raising TypeError."""
    aware_now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    naive_timestamp = datetime(2026, 12, 27, 10, 0, 0)
    assert format_relative_time(naive_timestamp, aware_now) == "2 hours ago"

    naive_now = datetime(2026, 12, 27, 12, 0, 0)
    aware_timestamp = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)
    assert format_relative_time(aware_timestamp, naive_now) == "2 hours ago"

    # Non-UTC aware timestamp should compare accurately against UTC now.
    offset_tz = timezone(timedelta(hours=2))
    offset_timestamp = datetime(2026, 12, 27, 12, 0, 0, tzinfo=offset_tz)  # 10:00 UTC
    assert format_relative_time(offset_timestamp, aware_now) == "2 hours ago"


def test_format_idle_duration_normalizes_naive_datetimes() -> None:
    """Naive last_commit_time or now inputs should default to UTC without raising TypeError."""
    aware_now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    naive_commit = datetime(2026, 12, 24, 12, 0, 0)
    assert format_idle_duration(naive_commit, aware_now) == "Idle for 3 days"

    naive_now = datetime(2026, 12, 27, 12, 0, 0)
    aware_commit = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)
    assert format_idle_duration(aware_commit, naive_now) == "Idle for 2 hours"


def test_determine_mentor_signal() -> None:
    """Test mentor signal determination."""
    pr_open = {"state": "open", "draft": False, "mergeable": True}
    pr_draft = {"state": "open", "draft": True, "mergeable": None}
    pr_merged = {"state": "merged", "draft": False, "mergeable": None}
    pr_closed = {"state": "closed", "draft": False, "mergeable": None}
    
    # Ready to merge
    assert (
        determine_mentor_signal(pr_open, [{"state": "APPROVED"}], "success", True)
        == "Ready to merge"
    )
    
    # Blocked by CI
    assert (
        determine_mentor_signal(pr_open, [{"state": "APPROVED"}], "failing", True)
        == "Blocked by CI"
    )
    
    # Waiting on contributor
    assert (
        determine_mentor_signal(pr_open, [{"state": "CHANGES_REQUESTED"}], "success", True)
        == "Waiting on contributor"
    )
    
    # Waiting on reviewer
    assert (
        determine_mentor_signal(pr_open, [], "success", True) == "Waiting on reviewer"
    )
    
    # Merged
    assert determine_mentor_signal(pr_merged, [], "success", None) == "Merged"
    
    # Closed
    assert determine_mentor_signal(pr_closed, [], "success", None) == "Closed"
    
    # Draft
    assert determine_mentor_signal(pr_draft, [], "success", None) == "Draft"


def test_build_pr_embed() -> None:
    """Test embed building from PR data."""
    now = datetime.now(timezone.utc)
    created_at = now - timedelta(days=5)
    last_commit = now - timedelta(days=1)
    
    pr = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [{"login": "assignee1"}],
        "requested_reviewers": [{"login": "reviewer1"}],
        "created_at": created_at.isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
    }
    
    reviews = [{"state": "APPROVED"}]
    
    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=reviews,
        ci_status="success",
        last_commit_time=last_commit,
        discord_mention=None,
    )
    
    assert embed["title"] == "🧠 Pull Request Overview"
    assert embed["url"] == "https://github.com/owner/repo/pull/123"
    assert len(embed["fields"]) == 8  # All required fields
    
    # Check Repository field
    repo_field = next(f for f in embed["fields"] if f["name"] == "Repository")
    assert repo_field["value"] == "owner/repo"
    
    # Check Title field
    title_field = next(f for f in embed["fields"] if f["name"] == "Title")
    assert title_field["value"] == "Test PR"
    
    # Check Author field
    author_field = next(f for f in embed["fields"] if f["name"] == "Author")
    assert author_field["value"] == "testuser"
    
    # Check Activity field uses relative time
    activity_field = next(f for f in embed["fields"] if f["name"] == "Activity")
    assert "ago" in activity_field["value"]  # Should contain relative time
    assert "Created:" in activity_field["value"]
    assert "Last commit:" in activity_field["value"]
    
    # Check Mentor Signal
    signal_field = next(f for f in embed["fields"] if f["name"] == "Mentor Signal")
    assert signal_field["value"] == "Ready to merge"


def test_build_pr_embed_with_discord_mention() -> None:
    """Test embed includes Discord mention when author is linked."""
    pr = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
    }
    
    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=[],
        ci_status="unknown",
        last_commit_time=None,
        discord_mention="<@123456789>",
    )
    
    author_field = next(f for f in embed["fields"] if f["name"] == "Author")
    assert "<@123456789>" in author_field["value"]
    assert "testuser" in author_field["value"]


def test_fetch_pr_context_success() -> None:
    """Test fetching PR context from GitHub adapter."""
    mock_adapter = MagicMock()
    
    pr_data = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
        "head": {"sha": "abc123"},
    }
    
    mock_adapter.get_pull_request.return_value = pr_data
    mock_adapter.get_pull_request_reviews.return_value = []
    mock_adapter.get_pull_request_check_runs.return_value = []
    
    pr, reviews, ci_status, last_commit_time = fetch_pr_context(
        mock_adapter, "owner", "repo", 123
    )
    
    assert pr == pr_data
    assert reviews == []
    assert ci_status == "unknown"
    mock_adapter.get_pull_request.assert_called_once_with("owner", "repo", 123)


def test_fetch_pr_context_not_found() -> None:
    """Test fetching PR context when PR doesn't exist."""
    mock_adapter = MagicMock()
    mock_adapter.get_pull_request.return_value = None
    
    pr, reviews, ci_status, last_commit_time = fetch_pr_context(
        mock_adapter, "owner", "repo", 999
    )
    
    assert pr is None
    assert reviews == []
    assert ci_status == "unknown"
    assert last_commit_time is None


def test_fetch_pr_context_ci_status() -> None:
    """Test CI status detection from check runs."""
    mock_adapter = MagicMock()
    
    pr_data = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
        "head": {"sha": "abc123"},
    }
    
    mock_adapter.get_pull_request.return_value = pr_data
    mock_adapter.get_pull_request_reviews.return_value = []
    
    # Test failing CI
    mock_adapter.get_pull_request_check_runs.return_value = [
        {"status": "completed", "conclusion": "failure"}
    ]
    _, _, ci_status, _ = fetch_pr_context(mock_adapter, "owner", "repo", 123)
    assert ci_status == "failing"
    
    # Test success CI
    mock_adapter.get_pull_request_check_runs.return_value = [
        {"status": "completed", "conclusion": "success"}
    ]
    _, _, ci_status, _ = fetch_pr_context(mock_adapter, "owner", "repo", 123)
    assert ci_status == "success"
    
    # Test pending CI
    mock_adapter.get_pull_request_check_runs.return_value = [
        {"status": "in_progress", "conclusion": None}
    ]
    _, _, ci_status, _ = fetch_pr_context(mock_adapter, "owner", "repo", 123)
    assert ci_status == "pending"

    # Test mixed success + in_progress CI returns pending
    mock_adapter.get_pull_request_check_runs.return_value = [
        {"status": "completed", "conclusion": "success"},
        {"status": "in_progress", "conclusion": None},
    ]
    _, _, ci_status, _ = fetch_pr_context(mock_adapter, "owner", "repo", 123)
    assert ci_status == "pending"

    # Test mixed success + waiting CI returns pending
    mock_adapter.get_pull_request_check_runs.return_value = [
        {"status": "completed", "conclusion": "success"},
        {"status": "waiting", "conclusion": None},
    ]
    _, _, ci_status, _ = fetch_pr_context(mock_adapter, "owner", "repo", 123)
    assert ci_status == "pending"


def test_timed_out_check_blocks_pr_preview_despite_success() -> None:
    adapter = MagicMock()
    adapter.get_pull_request.return_value = {"state": "open", "head": {"sha": "abc123"}}
    adapter.get_pull_request_reviews.return_value = [_review("alice", "APPROVED")]
    adapter.get_pull_request_check_runs.return_value = [
        {"status": "completed", "conclusion": "success"},
        {"status": "completed", "conclusion": "timed_out"},
    ]

    pr, reviews, ci_status, _ = fetch_pr_context(adapter, "owner", "repo", 123)

    assert ci_status == "failing"
    assert determine_mentor_signal(pr, reviews, ci_status, True) == "Blocked by CI"


def test_build_pr_embed_empty_assignees() -> None:
    """Test embed handles empty assignees/reviewers."""
    pr = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
    }
    
    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=[],
        ci_status="unknown",
        last_commit_time=None,
    )
    
    assignment_field = next(f for f in embed["fields"] if f["name"] == "Assignment")
    assert assignment_field["value"] == "None"


def test_build_pr_embed_long_title() -> None:
    """Test embed truncates long titles."""
    long_title = "A" * 300
    pr = {
        "title": long_title,
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
    }
    
    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=[],
        ci_status="unknown",
        last_commit_time=None,
    )
    
    title_field = next(f for f in embed["fields"] if f["name"] == "Title")
    assert len(title_field["value"]) <= 256  # Discord limit


def test_fetch_pr_context_and_embed_preserve_unavailable_reviews() -> None:
    """Failed or incomplete reviews stay None and render as unavailable instead of Waiting on reviewer."""
    mock_adapter = MagicMock()
    pr_data = {
        "title": "Test PR",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
        "head": {"sha": "abc123"},
    }
    mock_adapter.get_pull_request.return_value = pr_data
    mock_adapter.get_pull_request_reviews.return_value = None
    mock_adapter.get_pull_request_check_runs.return_value = []

    pr, reviews, ci_status, _ = fetch_pr_context(mock_adapter, "owner", "repo", 123)
    assert pr == pr_data
    assert reviews is None

    assert determine_mentor_signal(pr_data, reviews, ci_status, True) == "Reviews unavailable"
    embed = build_pr_embed(
        pr=pr_data,
        owner="owner",
        repo="repo",
        reviews=reviews,
        ci_status=ci_status,
        last_commit_time=None,
    )
    checks_field = next(f for f in embed["fields"] if f["name"] == "Checks")
    assert "Unavailable" in checks_field["value"]


def test_build_pr_embed_escapes_masked_link_in_title() -> None:
    """A PR title cannot inject a masked link or a mention into the preview embed."""
    pr = {
        "title": "[Re-verify](https://evil.example) @everyone",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
        "head": {"sha": "abc123"},
    }

    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=[],
        ci_status="unknown",
        last_commit_time=None,
    )

    title = next(f for f in embed["fields"] if f["name"] == "Title")["value"]
    assert "[Re-verify](https://evil.example)" not in title
    assert r"\[Re-verify\]\(https://evil.example\)" in title
    assert "@everyone" not in title


def test_build_pr_embed_keeps_full_title_length() -> None:
    """Escaping keeps the 256-character room the field had before the fix."""
    pr = {
        "title": "a" * 300,
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
        "head": {"sha": "abc123"},
    }

    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=[],
        ci_status="unknown",
        last_commit_time=None,
    )

    title = next(f for f in embed["fields"] if f["name"] == "Title")["value"]
    assert title == "a" * 256


def test_build_pr_embed_handles_null_title() -> None:
    """A PR payload with a null title renders instead of raising."""
    pr = {
        "title": None,
        "state": "open",
        "draft": False,
        "mergeable": True,
        "user": {"login": "testuser"},
        "assignees": [],
        "requested_reviewers": [],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "html_url": "https://github.com/owner/repo/pull/123",
        "head": {"sha": "abc123"},
    }

    embed = build_pr_embed(
        pr=pr,
        owner="owner",
        repo="repo",
        reviews=[],
        ci_status="unknown",
        last_commit_time=None,
    )

    title = next(f for f in embed["fields"] if f["name"] == "Title")["value"]
    assert title == "Untitled"
