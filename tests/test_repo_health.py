"""Tests for repository health, review-latency, and contributor retention analytics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.core.models import ContributionEvent
from ghdcbot.engine.repo_health import (
    clamp_health_days,
    compute_repo_health,
    format_repo_health_embed,
)


class TestClampHealthDays:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, 30),
            (True, 30),
            (0, 7),
            (-5, 7),
            (7, 7),
            (60, 60),
            (999, 180),
        ],
    )
    def test_clamps_window(self, raw: int | None, expected: int) -> None:
        assert clamp_health_days(raw) == expected


class TestRepoHealthAnalytics:
    def test_empty_storage_returns_zero_metrics_and_na_latency(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        report = compute_repo_health(storage, org="AOSSIE-Org", now=now)
        assert report.prs_opened == 0
        assert report.prs_merged == 0
        assert report.retention_rate is None
        assert report.median_time_to_first_review_hours is None
        assert report.median_time_to_merge_hours is None
        assert report.bus_factor_warning is False

        embed = format_repo_health_embed(report)
        assert "AOSSIE-Org" in embed["title"]
        assert "N/A" in embed["description"]

    def test_latency_retention_and_bus_factor_calculations(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 30, 12, 0, tzinfo=timezone.utc)

        # Returning contributor alice had activity 45 days ago (before 30d window)
        prior_time = now - timedelta(days=45)
        pr1_open = now - timedelta(days=10)
        pr1_rev = pr1_open + timedelta(hours=4)
        pr1_merge = pr1_open + timedelta(hours=24)

        pr2_open = now - timedelta(days=5)
        pr2_rev = pr2_open + timedelta(hours=12)
        pr2_merge = pr2_open + timedelta(hours=48)

        pr3_open = now - timedelta(days=3)
        pr3_merge = pr3_open + timedelta(hours=6)

        pr4_open = now - timedelta(days=2)
        pr4_merge = pr4_open + timedelta(hours=10)

        events = [
            ContributionEvent("alice", "issue_opened", "Gitcord", prior_time, {"issue_number": 1}),
            # PR 1 by alice, reviewed by bob after 4h, merged after 24h
            ContributionEvent("alice", "pr_opened", "Gitcord", pr1_open, {"pr_number": 10}),
            # Self-review/comment should be ignored for first-review latency
            ContributionEvent("alice", "pr_reviewed", "Gitcord", pr1_open + timedelta(hours=1), {"pr_number": 10}),
            ContributionEvent("bob", "pr_reviewed", "Gitcord", pr1_rev, {"pr_number": 10}),
            ContributionEvent("alice", "pr_merged", "Gitcord", pr1_merge, {"pr_number": 10}),
            # PR 2 by bob, reviewed by alice after 12h, merged after 48h
            ContributionEvent("bob", "pr_opened", "Gitcord", pr2_open, {"pr_number": 11}),
            ContributionEvent("alice", "pr_reviewed", "Gitcord", pr2_rev, {"pr_number": 11}),
            ContributionEvent("bob", "pr_merged", "Gitcord", pr2_merge, {"pr_number": 11}),
            # PR 3 & 4 by alice (3 of 4 merges by alice -> 75% > 50% bus factor warning)
            ContributionEvent("alice", "pr_opened", "Gitcord", pr3_open, {"pr_number": 12}),
            ContributionEvent("alice", "pr_merged", "Gitcord", pr3_merge, {"pr_number": 12}),
            ContributionEvent("alice", "pr_opened", "Gitcord", pr4_open, {"pr_number": 13}),
            ContributionEvent("alice", "pr_merged", "Gitcord", pr4_merge, {"pr_number": 13}),
            # Bot activity should not count toward human contributor retention
            ContributionEvent("coderabbitai[bot]", "pr_reviewed", "Gitcord", pr3_open + timedelta(minutes=5), {"pr_number": 12}),
            # Other repo should be excluded when filtering by repo="gitcord"
            ContributionEvent("carol", "pr_merged", "OtherRepo", now - timedelta(days=1), {"pr_number": 99}),
        ]
        storage.record_contributions(events)

        report = compute_repo_health(
            storage, org="AOSSIE-Org", repo="gitcord", days=30, now=now
        )
        assert report.prs_opened == 4
        assert report.prs_merged == 4
        assert report.active_repos == 1
        # alice is returning, bob is new -> 1 returning, 1 new -> 50% retention
        assert report.returning_contributors == 1
        assert report.new_contributors == 1
        assert report.retention_rate == pytest.approx(0.5)
        # Review latencies exclude bot reviews: [4h, 12h] -> median 8.0h, p90 11.2h
        assert report.review_latency_samples == 2
        assert report.median_time_to_first_review_hours == pytest.approx(8.0)
        assert report.p90_time_to_first_review_hours == pytest.approx(11.2)
        # Merge latencies: [6h, 10h, 24h, 48h] -> median 17.0h, p90 40.8h
        assert report.merge_latency_samples == 4
        assert report.median_time_to_merge_hours == pytest.approx(17.0)
        assert report.p90_time_to_merge_hours == pytest.approx(40.8)
        assert report.top_contributor == "alice"
        assert report.top_contributor_merge_share == pytest.approx(0.75)
        assert report.bus_factor_warning is True

        embed = format_repo_health_embed(report)
        assert embed["color"] == 0xF59E0B
        assert "75% of merges" in embed["description"]
        assert "low sample" in embed["description"]
        assert "bounded lookback" in embed["footer"]["text"]

    def test_compute_repo_health_applies_repo_filter_and_excludes_recipient_only_events(
        self, tmp_path
    ) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import RepoFilterConfig
        from ghdcbot.core.models import ContributionEvent
        from ghdcbot.engine.repo_health import compute_repo_health

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        events = [
            # Allowed repo: bob had only issue_assigned 45 days ago -> today's PR makes him NEW, not returning
            ContributionEvent("bob", "issue_assigned", "AllowedRepo", now - timedelta(days=45), {"issue_number": 1}),
            ContributionEvent("bob", "pr_opened", "AllowedRepo", now - timedelta(days=2), {"pr_number": 10}),
            # In-window recipient-only events should not make carol active
            ContributionEvent("carol", "issue_assigned", "AllowedRepo", now - timedelta(days=1), {"issue_number": 2}),
            ContributionEvent("carol", "issue_unassigned", "AllowedRepo", now - timedelta(hours=12), {"issue_number": 2}),
            # Disallowed/removed repo events should be excluded when repo_filter is provided
            ContributionEvent("secret_user", "pr_opened", "RemovedRepo", now - timedelta(days=3), {"pr_number": 50}),
            ContributionEvent("secret_user", "pr_merged", "RemovedRepo", now - timedelta(days=2), {"pr_number": 50}),
            ContributionEvent("secret_user", "pr_merged", "RemovedRepo", now - timedelta(days=2), {"pr_number": 51}),
            ContributionEvent("secret_user", "pr_merged", "RemovedRepo", now - timedelta(days=2), {"pr_number": 52}),
            ContributionEvent("secret_user", "pr_merged", "RemovedRepo", now - timedelta(days=2), {"pr_number": 53}),
        ]
        storage.record_contributions(events)

        repo_filter = RepoFilterConfig(mode="allow", names=["AllowedRepo"])
        filtered = compute_repo_health(
            storage, org="AOSSIE-Org", days=30, now=now, repo_filter=repo_filter
        )
        assert filtered.active_repos == 1
        assert filtered.prs_opened == 1
        assert filtered.prs_merged == 0
        assert filtered.new_contributors == 1
        assert filtered.returning_contributors == 0
        assert filtered.top_contributor is None

        unrestricted = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        assert unrestricted.active_repos == 2
        assert unrestricted.prs_opened == 2
        assert unrestricted.prs_merged == 4
        assert unrestricted.top_contributor == "secret_user"

    def test_compute_repo_health_excludes_deleted_placeholder_from_human_metrics(
        self, tmp_path
    ) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.core.models import ContributionEvent
        from ghdcbot.engine.repo_health import compute_repo_health

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        events = [
            # Unattributed issue authors ("unknown") across both windows should not count as returning/new humans
            ContributionEvent("unknown", "issue_opened", "Gitcord", now - timedelta(days=45), {"issue_number": 90}),
            ContributionEvent("unknown", "issue_opened", "Gitcord", now - timedelta(days=2), {"issue_number": 91}),
        ]
        for idx in range(1, 5):
            open_ts = now - timedelta(days=3, hours=idx)
            merge_ts = open_ts + timedelta(hours=4)
            events.append(ContributionEvent("<deleted>", "pr_opened", "Gitcord", open_ts, {"pr_number": idx}))
            events.append(ContributionEvent("<deleted>", "pr_merged", "Gitcord", merge_ts, {"pr_number": idx}))
        storage.record_contributions(events)

        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        assert report.prs_opened == 4
        assert report.prs_merged == 4
        assert report.issues_opened == 1
        assert report.merge_latency_samples == 4
        assert report.median_time_to_merge_hours == pytest.approx(4.0)
        assert report.new_contributors == 0
        assert report.returning_contributors == 0
        assert report.top_contributor is None
        assert report.bus_factor_warning is False

    def test_compute_repo_health_deduplicates_pr_opened_snapshots(self, tmp_path) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.core.models import ContributionEvent
        from ghdcbot.engine.repo_health import compute_repo_health

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        events = [
            # Same PR #10 persisted twice with different metadata/case
            ContributionEvent("alice", "pr_opened", "Gitcord", now - timedelta(days=2), {"pr_number": 10, "title": "v1"}),
            ContributionEvent("alice", "pr_opened", "gitcord", now - timedelta(days=2), {"pr_number": 10, "title": "v2"}),
            # Distinct PR #11 should still be counted separately
            ContributionEvent("bob", "pr_opened", "Gitcord", now - timedelta(days=1), {"pr_number": 11, "title": "other"}),
            # Duplicate issue_opened snapshot vs distinct close timestamps
            ContributionEvent("alice", "issue_opened", "Gitcord", now - timedelta(days=3), {"issue_number": 20, "title": "t1"}),
            ContributionEvent("alice", "issue_opened", "gitcord", now - timedelta(days=3), {"issue_number": 20, "title": "t2"}),
            ContributionEvent("alice", "issue_closed", "Gitcord", now - timedelta(days=2), {"issue_number": 20, "title": "t1"}),
            ContributionEvent("alice", "issue_closed", "gitcord", now - timedelta(days=2), {"issue_number": 20, "title": "t2"}),
            ContributionEvent("alice", "issue_closed", "Gitcord", now - timedelta(days=1), {"issue_number": 20, "title": "reopened-then-closed"}),
            # Duplicate review_id (APPROVED -> DISMISSED) vs distinct review_id
            ContributionEvent("carol", "pr_reviewed", "Gitcord", now - timedelta(days=1), {"pr_number": 10, "review_id": 501, "state": "APPROVED"}),
            ContributionEvent("carol", "pr_reviewed", "gitcord", now - timedelta(days=1), {"pr_number": 10, "review_id": 501, "state": "DISMISSED"}),
            ContributionEvent("carol", "pr_reviewed", "Gitcord", now - timedelta(hours=12), {"pr_number": 11, "review_id": 502, "state": "COMMENTED"}),
            # 4 distinct merges split 2/2, plus 1 repeated merge under different repo casing
            ContributionEvent("alice", "pr_merged", "Gitcord", now - timedelta(days=2), {"pr_number": 10}),
            ContributionEvent("alice", "pr_merged", "gitcord", now - timedelta(days=2), {"pr_number": 10}),
            ContributionEvent("alice", "pr_merged", "Gitcord", now - timedelta(days=1), {"pr_number": 12}),
            ContributionEvent("bob", "pr_merged", "Gitcord", now - timedelta(days=1), {"pr_number": 11}),
            ContributionEvent("bob", "pr_merged", "Gitcord", now - timedelta(days=1), {"pr_number": 13}),
        ]
        storage.record_contributions(events)

        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        assert report.active_repos == 1
        assert report.prs_opened == 2
        assert report.prs_merged == 4
        assert report.bus_factor_warning is False
        assert report.issues_opened == 1
        assert report.issues_closed == 2
        assert report.reviews_submitted == 2

    def test_compute_repo_health_uses_reopen_actor_and_payload_pr_author(self, tmp_path) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.core.models import ContributionEvent
        from ghdcbot.engine.repo_health import compute_repo_health

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        pr_open = now - timedelta(days=2)
        events = [
            # Alice is assignee, Bob reopened -> Bob should be counted as new contributor, not Alice
            ContributionEvent(
                "alice",
                "issue_reopened",
                "Gitcord",
                now - timedelta(days=1),
                {"issue_number": 5, "reopened_by": "bob"},
            ),
            # Eve is PR author; Carol reopened and Dave closed -> Carol & Dave count, not Eve
            ContributionEvent(
                "eve",
                "pr_reopened",
                "Gitcord",
                now - timedelta(days=1),
                {"pr_number": 31, "reopened_by": "carol"},
            ),
            ContributionEvent(
                "eve",
                "pr_closed",
                "Gitcord",
                now - timedelta(hours=12),
                {"pr_number": 31, "closed_by": "dave"},
            ),
            # PR opened as oldlogin, self-reviewed after rename as newlogin with pr_author=newlogin
            ContributionEvent("oldlogin", "pr_opened", "Gitcord", pr_open, {"pr_number": 30}),
            ContributionEvent(
                "newlogin",
                "pr_reviewed",
                "Gitcord",
                pr_open + timedelta(hours=1),
                {"pr_number": 30, "review_id": 601, "pr_author": "newlogin"},
            ),
            ContributionEvent(
                "reviewer2",
                "pr_reviewed",
                "Gitcord",
                pr_open + timedelta(hours=4),
                {"pr_number": 30, "review_id": 602, "pr_author": "newlogin"},
            ),
        ]
        storage.record_contributions(events)

        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        # Active human contributors: bob, carol, dave, oldlogin, newlogin, reviewer2 (NOT alice or eve)
        assert report.new_contributors == 6
        assert report.median_time_to_first_review_hours == pytest.approx(4.0)

    def test_compute_repo_health_excludes_unknown_lifecycle_actors_but_keeps_unassigned_reopen(
        self, tmp_path
    ) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.core.models import ContributionEvent
        from ghdcbot.engine.repo_health import compute_repo_health

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        events = [
            # Unknown actors (missing closed_by / reopened_by) must NOT credit author/assignee
            ContributionEvent("ghost_pr_author", "pr_closed", "Gitcord", now - timedelta(days=2), {"pr_number": 1}),
            ContributionEvent("ghost_pr_author2", "pr_reopened", "Gitcord", now - timedelta(days=2), {"pr_number": 2}),
            ContributionEvent("ghost_issue_author", "issue_closed", "Gitcord", now - timedelta(days=2), {"issue_number": 3}),
            ContributionEvent(
                "ghost_assignee",
                "issue_reopened",
                "Gitcord",
                now - timedelta(days=2),
                {"issue_number": 4, "assignee": "ghost_assignee"},
            ),
            # Unassigned issue_reopened (no assignee key, no reopened_by) credits github_user
            ContributionEvent("frank", "issue_reopened", "Gitcord", now - timedelta(days=1), {"issue_number": 5}),
            # Known closed_by on issue_closed credits closed_by
            ContributionEvent(
                "grace",
                "issue_closed",
                "Gitcord",
                now - timedelta(days=1),
                {"issue_number": 6, "closed_by": "grace"},
            ),
        ]
        storage.record_contributions(events)

        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        assert report.new_contributors == 2
        assert report.issues_closed == 2

    def test_get_repo_suggestions_preserves_configured_repos_when_discovery_returns_empty(
        self, tmp_path
    ) -> None:
        import asyncio
        from unittest.mock import MagicMock

        from ghdcbot.config.models import (
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            RepoFilterConfig,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.pr_status import get_repo_suggestions

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(
                org="AOSSIE-Org",
                token="t",
                repos=RepoFilterConfig(mode="allow", names=["Gitcord"]),
            ),
            discord=DiscordConfig(guild_id="g", token="d"),
        )
        adapter = MagicMock()
        adapter.list_org_repo_names.return_value = []

        suggestions = asyncio.run(get_repo_suggestions(cfg, adapter, "git"))
        assert suggestions == ["Gitcord"]

    def test_compute_repo_health_excludes_pr_review_requested_from_retention_and_active_repos(
        self, tmp_path
    ) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        events = [
            # Prior pr_review_requested must not make alice a returning contributor
            ContributionEvent(
                "alice",
                "pr_review_requested",
                "Gitcord",
                now - timedelta(days=45),
                {"pr_number": 1, "requested_by": "mentor"},
            ),
            ContributionEvent(
                "alice",
                "pr_opened",
                "Gitcord",
                now - timedelta(days=2),
                {"pr_number": 2},
            ),
            # In-window pr_review_requested alone must not make bob active
            # or mark QuietRepo as an active repo
            ContributionEvent(
                "bob",
                "pr_review_requested",
                "QuietRepo",
                now - timedelta(days=1),
                {"pr_number": 3, "requested_by": "mentor"},
            ),
        ]
        storage.record_contributions(events)

        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        assert report.new_contributors == 1
        assert report.returning_contributors == 0
        assert report.retention_rate == pytest.approx(0.0)
        assert report.active_repos == 1

    def test_list_org_repo_names_recovers_cache_after_earlier_incomplete_listing(
        self, monkeypatch
    ) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        monkeypatch.setattr("ghdcbot.config.loader._ACTIVE_CONFIG", None)
        adapter = GitHubRestAdapter(org="AOSSIE-Org", token="t", api_base="https://api.github.com")
        calls = 0

        def _fake_list_repos_from_path(path: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                return [], 500, True
            return [{"name": "Gitcord"}], 200, False

        adapter._list_repos_from_path_with_status = MagicMock(  # type: ignore[method-assign]
            side_effect=_fake_list_repos_from_path
        )

        # First call fails -> not cached, sticky flag becomes True
        assert adapter.list_org_repo_names() == []
        assert adapter.sync_repo_listing_incomplete is True
        # Second call succeeds -> cached despite sticky sync_repo_listing_incomplete
        assert adapter.list_org_repo_names() == ["Gitcord"]
        assert adapter.sync_repo_listing_incomplete is True
        # Third call hits 60s cache without calling _list_repos_from_path_with_status again
        assert adapter.list_org_repo_names() == ["Gitcord"]
        assert calls == 2

    def test_issue_reopened_unassigned_sets_reopened_by_despite_later_assignee(
        self, tmp_path
    ) -> None:
        from ghdcbot.adapters.github.rest import GitHubRestAdapter
        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.engine.repo_health import compute_repo_health

        adapter = GitHubRestAdapter(org="AOSSIE-Org", token="t", api_base="https://api.github.com")
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        reopen_ts = (now - timedelta(days=1)).isoformat()
        assign_ts = (now - timedelta(hours=12)).isoformat()

        # Issue currently has assignee "alice" (assigned AFTER bob reopened it)
        issue = {
            "number": 77,
            "title": "Reopened issue",
            "state": "open",
            "labels": [],
            "assignee": {"login": "alice"},
            "assignees": [{"login": "alice"}],
        }
        timeline = [
            {"event": "reopened", "created_at": reopen_ts, "actor": {"login": "bob"}},
            {"event": "assigned", "created_at": assign_ts, "assignee": {"login": "alice"}},
        ]
        events = list(
            adapter._issue_reopened_events(
                "AOSSIE-Org", "Gitcord", issue, now - timedelta(days=7), timeline
            )
        )
        assert len(events) == 1
        assert events[0].github_user == "bob"
        assert events[0].payload["reopened_by"] == "bob"
        assert events[0].payload["assignee"] == "alice"

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.record_contributions(events)
        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        assert report.new_contributors == 1

    def test_compute_repo_health_bounds_history_lookback_and_skips_unattributed_review_latency(
        self,
    ) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.core.models import ContributionEvent
        from ghdcbot.engine.repo_health import compute_repo_health

        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        storage = MagicMock()
        # PR #5 has no opening author and no pr_author on pr_reviewed -> must not pair latency
        storage.list_contributions.return_value = [
            ContributionEvent("<deleted>", "pr_opened", "Gitcord", now - timedelta(days=2), {"pr_number": 5}),
            ContributionEvent("alice", "pr_reviewed", "Gitcord", now - timedelta(days=1), {"pr_number": 5, "review_id": 1}),
        ]

        report = compute_repo_health(storage, org="AOSSIE-Org", days=30, now=now)
        since_arg = storage.list_contributions.call_args[0][0]
        assert since_arg == now - timedelta(days=120)
        assert report.review_latency_samples == 0
        assert report.median_time_to_first_review_hours is None

    def test_list_org_repo_names_returns_cached_or_empty_when_lock_contended(self) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter("token", "AOSSIE-Org", "https://api.github.com")
        adapter._list_repos = MagicMock()

        # When lock is held and no cache exists, returns [] immediately without calling _list_repos
        assert adapter._repo_names_lock.acquire(blocking=False)
        try:
            assert adapter.list_org_repo_names() == []
            adapter._list_repos.assert_not_called()

            # When lock is held and cache exists, returns cached names immediately
            adapter._repo_names_cache = (0.0, ["Gitcord", "Website"])
            assert adapter.list_org_repo_names() == ["Gitcord", "Website"]
            adapter._list_repos.assert_not_called()
        finally:
            adapter._repo_names_lock.release()

    @pytest.mark.asyncio
    async def test_get_repo_suggestions_preserves_configured_names_on_partial_discovery(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        from ghdcbot.engine.pr_status import get_repo_suggestions

        config = SimpleNamespace(
            github=SimpleNamespace(repos=SimpleNamespace(mode="allow", names=["Gitcord", "Website"])),
            discord=SimpleNamespace(pr_open_channels={}),
            repo_contributor_roles={},
        )
        github_adapter = MagicMock()
        # Partial discovery returns only "Website"
        github_adapter.list_org_repo_names.return_value = ["Website"]

        suggestions = await get_repo_suggestions(config, github_adapter, "git")
        assert suggestions == ["Gitcord"]
