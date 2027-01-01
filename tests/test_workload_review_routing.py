"""Tests for workload-aware & availability-aware reviewer routing and /ooo helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.core.models import Score
from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy
from ghdcbot.engine.availability import (
    MAX_OOO_DAYS,
    MAX_OOO_REASON_CHARS,
    format_ooo_status_message,
    parse_ooo_duration,
    sanitize_ooo_reason,
)
from ghdcbot.engine.planning import plan_github_assignments


class TestAvailabilityHelpers:
    def test_parse_ooo_duration_with_days(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        until = parse_ooo_duration(days=7, now=now)
        assert until == now + timedelta(days=7)

    def test_parse_ooo_duration_with_date_string(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        until = parse_ooo_duration(until="2026-06-10", now=now)
        assert until == datetime(2026, 6, 10, 23, 59, 59, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"days": 0},
            {"days": -3},
            {"days": MAX_OOO_DAYS + 1},
            {"days": True},
            {"days": 3, "until": "2026-06-10"},
            {"until": "not-a-date"},
            {"until": "2026-05-01"},
            {"until": "2027-01-01"},
        ],
    )
    def test_parse_ooo_duration_rejects_invalid_inputs(self, kwargs: dict) -> None:
        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        with pytest.raises(ValueError):
            parse_ooo_duration(now=now, **kwargs)

    def test_parse_ooo_duration_rejects_utc_overflow_timestamp(self) -> None:
        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        with pytest.raises(ValueError, match="Invalid `until` date"):
            parse_ooo_duration(now=now, until="0001-01-01T00:00:00+01:00")

    def test_sanitize_ooo_reason_and_format(self) -> None:
        assert sanitize_ooo_reason(None) is None
        assert sanitize_ooo_reason("   \n\t  ") is None
        assert sanitize_ooo_reason("  Vacation\nin   Spain ") == "Vacation in Spain"
        long_reason = "x" * (MAX_OOO_REASON_CHARS + 20)
        sanitized = sanitize_ooo_reason(long_reason)
        assert sanitized is not None
        assert len(sanitized) == MAX_OOO_REASON_CHARS
        assert sanitized.endswith("…")
        assert "available" in format_ooo_status_message(None)
        msg = format_ooo_status_message(
            {"unavailable_until": "2026-06-10T23:59:59+00:00", "reason": "Exams"}
        )
        assert "2026-06-10 23:59 UTC" in msg
        assert "Exams" in msg


class TestSqliteAvailabilityStorage:
    def test_ooo_crud_and_expiration(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        future = now + timedelta(days=5)
        past = now - timedelta(hours=1)

        rec = storage.set_contributor_ooo("111", "Alice", future, "Conference")
        assert rec["github_user"] == "Alice"
        assert storage.get_contributor_ooo("111", now=now) is not None
        assert len(storage.list_active_ooo_contributors(now=now)) == 1

        # Expired record is ignored automatically
        storage.set_contributor_ooo("222", "Bob", past, "Expired")
        active = storage.list_active_ooo_contributors(now=now)
        assert [r["discord_user_id"] for r in active] == ["111"]
        assert storage.get_contributor_ooo("222", now=now) is None

        assert storage.clear_contributor_ooo("222", now=now) is False
        storage.set_contributor_ooo("333", "Carol", now, "Ends now")
        assert storage.clear_contributor_ooo("333", now=now) is False
        assert storage.clear_contributor_ooo("111", now=now) is True
        assert storage.clear_contributor_ooo("111", now=now) is False

        assert storage.get_contributor_ooo("111", now=now) is None


class TestWorkloadAwareReviewRouting:
    def test_selects_reviewer_with_lowest_active_load(self) -> None:
        prs = [
            # PR 1 already has alice requested -> alice has load 1
            {"repo": "r", "number": 1, "author": "dave", "requested_reviewers": [{"login": "alice"}]},
            # PR 2 already has alice requested -> alice has load 2
            {"repo": "r", "number": 2, "author": "dave", "requested_reviewers": ["alice"]},
            # PR 3 & PR 4 need reviewers
            {"repo": "r", "number": 3, "author": "dave"},
            {"repo": "r", "number": 4, "author": "dave"},
        ]
        plans = plan_github_assignments(
            issues=[],
            pull_requests=prs,
            role_to_github_users={"Reviewer": ["alice", "bob", "carol"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            workload_aware=True,
        )
        # bob and carol start with load 0, alice has load 2 -> PR 3 goes to bob, PR 4 goes to carol
        assert [(p.target_number, p.assignee) for p in plans] == [(3, "bob"), (4, "carol")]
        assert plans[0].source["selection_strategy"] == "workload_aware"
        assert plans[0].source["active_review_load"] == 0

    def test_skips_draft_prs_and_ooo_reviewers(self) -> None:
        prs = [
            {"repo": "r", "number": 1, "author": "dave", "draft": True},
            {"repo": "r", "number": 2, "author": "dave", "draft": False},
        ]
        plans = plan_github_assignments(
            issues=[],
            pull_requests=prs,
            role_to_github_users={"Reviewer": ["alice", "bob"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            workload_aware=True,
            ooo_github_users={"ALICE"},
        )
        assert [(p.target_number, p.assignee) for p in plans] == [(2, "bob")]
        assert plans[0].source["excluded_ooo_count"] == 1

    def test_returns_empty_when_all_non_author_reviewers_ooo(self) -> None:
        plans = plan_github_assignments(
            issues=[],
            pull_requests=[{"repo": "r", "number": 10, "author": "alice"}],
            role_to_github_users={"Reviewer": ["alice", "bob"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            workload_aware=True,
            ooo_github_users={"bob"},
        )
        assert plans == []

    def test_plan_github_assignments_defaults_to_legacy_rotation(self) -> None:
        prs = [
            {"repo": "r", "number": 1, "author": "dave", "draft": True, "requested_reviewers": ["carol"]},
            {"repo": "r", "number": 2, "author": "dave"},
        ]
        plans = plan_github_assignments(
            issues=[],
            pull_requests=prs,
            role_to_github_users={"Reviewer": ["alice", "bob"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            ooo_github_users={"alice"},
        )
        assert [(p.target_number, p.assignee) for p in plans] == [(1, "alice"), (2, "bob")]
        assert plans[0].source["selection_strategy"] == "round_robin"

    def test_assignment_strategy_respects_ooo_draft_and_loads(self) -> None:
        strategy = RoleBasedAssignmentStrategy(
            role_to_github_users={"Reviewer": ["alice", "bob", "carol"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            ooo_github_users={"bob"},
            workload_aware=True,
        )
        prs = [
            {"repo": "r", "number": 1, "author": "dave", "draft": True},
            {"repo": "r", "number": 2, "author": "dave", "requested_reviewers": [{"login": "alice"}]},
            {"repo": "r", "number": 3, "author": "dave"},
        ]
        plans = strategy.plan_review_requests(prs, [Score("alice", datetime.now(timezone.utc), datetime.now(timezone.utc), 10)])
        assert len(plans) == 1
        assert plans[0].pr_number == 3
        assert plans[0].reviewer == "carol"

    def test_rest_adapter_projection_preserves_draft_and_requested_reviewers(self) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter(token="t", org="o", api_base="https://api.github.com")
        adapter._paginate = MagicMock(
            return_value=[
                [
                    {
                        "number": 1,
                        "user": {"login": "dave"},
                        "title": "Draft PR",
                        "html_url": "https://github.com/o/r/pull/1",
                        "created_at": "2026-06-01T00:00:00Z",
                        "head": {"sha": "abc"},
                        "draft": True,
                        "requested_reviewers": [],
                    },
                    {
                        "number": 2,
                        "user": {"login": "dave"},
                        "title": "Already requested",
                        "html_url": "https://github.com/o/r/pull/2",
                        "created_at": "2026-06-01T00:00:00Z",
                        "head": {"sha": "def"},
                        "draft": False,
                        "requested_reviewers": [{"login": "alice"}],
                    },
                    {
                        "number": 3,
                        "user": {"login": "dave"},
                        "title": "Needs reviewer",
                        "html_url": "https://github.com/o/r/pull/3",
                        "created_at": "2026-06-01T00:00:00Z",
                        "head": {"sha": "ghi"},
                        "draft": False,
                        "requested_reviewers": [],
                    },
                    {
                        "number": 4,
                        "user": {"login": "dave"},
                        "title": "Team review PR",
                        "html_url": "https://github.com/o/r/pull/4",
                        "created_at": "2026-06-01T00:00:00Z",
                        "head": {"sha": "jkl"},
                        "draft": False,
                        "requested_reviewers": [],
                        "requested_teams": [{"slug": "core-reviewers"}],
                    },
                ]
            ]
        )
        projected = list(
            adapter._list_repo_open_prs({"owner": {"login": "o"}, "name": "r"})
        )
        strategy = RoleBasedAssignmentStrategy(
            role_to_github_users={"Reviewer": ["alice", "bob"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            workload_aware=True,
        )
        plans = strategy.plan_review_requests(projected, [])
        # PR 1 is draft (skipped), PR 2 already has alice (load=1, skipped), PR 4 has team request (skipped), PR 3 goes to bob (load=0)
        assert [(p.pr_number, p.reviewer) for p in plans] == [(3, "bob")]
        assert plans[0].active_review_load == 0

    def test_non_array_pr_page_marks_listing_incomplete_and_pr_status_rejects_partial(self) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.github.rest import GitHubRestAdapter
        from ghdcbot.engine.pr_status import fetch_all_open_pr_health

        adapter = GitHubRestAdapter("token", "o", "https://api")
        page1 = MagicMock(status_code=200, headers={"Link": '<https://api?page=2>; rel="next"'})
        page1.json.return_value = [{"number": 1, "user": {"login": "dave"}, "requested_reviewers": []}]
        page2 = MagicMock(status_code=200, headers={})
        page2.json.return_value = {"message": "unexpected object"}
        adapter._request = MagicMock(side_effect=[page1, page2])

        prs, incomplete = adapter._list_repo_open_prs_with_status({"owner": {"login": "o"}, "name": "r"})
        assert len(prs) == 1
        assert incomplete is True

        adapter.list_open_pull_requests_with_status = MagicMock(
            return_value=(prs, True, frozenset({"b"}))
        )
        # Unscoped listing rejects any incomplete repo
        with pytest.raises(RuntimeError, match="incomplete"):
            fetch_all_open_pr_health(adapter, "o")
        # Repo-scoped listing for the failed repo rejects
        with pytest.raises(RuntimeError, match="incomplete"):
            fetch_all_open_pr_health(adapter, "o", repo="b")
        # Repo-scoped listing for an unaffected repo proceeds normally
        health, total = fetch_all_open_pr_health(adapter, "o", repo="r")
        assert total == 1
        assert isinstance(health, list)

    def test_orchestrator_suppresses_review_plans_when_ooo_lookup_fails(self, tmp_path, monkeypatch) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.list_active_ooo_contributors = MagicMock(side_effect=RuntimeError("db locked"))  # type: ignore[method-assign]

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = [{"repo": "r", "number": 10, "assignees": []}]
        github_reader.list_open_pull_requests.return_value = [{"repo": "r", "number": 20, "author": "dave"}]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            False,
        )
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                issue_assignees=["Reviewer"],
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[IdentityMapping(discord_user_id="1", github_user="alice")],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Issue assignment ran, but review plans were suppressed due to OOO lookup failure
        github_writer.assign_issue.assert_called_once_with("o", "r", 10, "alice")
        github_writer.request_review.assert_not_called()

    def test_orchestrator_excludes_current_identity_when_ooo_row_has_old_github_login(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.set_contributor_ooo(
            "1",
            "alice",
            unavailable_until=datetime.now(timezone.utc) + timedelta(days=2),
            reason="away",
        )

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = []
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 20, "author": "dave"}
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            False,
        )
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"], "2": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[
                IdentityMapping(discord_user_id="1", github_user="bob"),
                IdentityMapping(discord_user_id="2", github_user="carol"),
            ],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        github_writer.request_review.assert_called_once_with("r", 20, "carol")

    def test_orchestrator_excludes_all_mapped_logins_and_respects_reassigned_ownership(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        # Contributor 1 originally set OOO as "alice", then unlinked alice and linked bob+carol,
        # while contributor 2 verified "alice".
        storage.set_contributor_ooo(
            "1",
            "alice",
            unavailable_until=datetime.now(timezone.utc) + timedelta(days=2),
            reason="away",
        )

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = []
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 21, "author": "dave"}
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            False,
        )
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"], "2": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[
                IdentityMapping(discord_user_id="1", github_user="bob"),
                IdentityMapping(discord_user_id="1", github_user="carol"),
                IdentityMapping(discord_user_id="2", github_user="alice"),
            ],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Both bob and carol are excluded (contributor 1 is OOO), while alice (now owned by 2) is routed.
        github_writer.request_review.assert_called_once_with("r", 21, "alice")

    def test_orchestrator_report_includes_workload_metadata_and_consistent_identity_snapshot(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        expires = datetime.now(timezone.utc) + timedelta(hours=1)

        def _verify(did: str, gh: str) -> None:
            storage.create_identity_claim(did, gh, "code", expires)
            storage.mark_identity_verified(did, gh)

        # Initially contributor 1 is verified as "alice" and not OOO.
        _verify("1", "alice")

        def _mutate_identity_during_ingestion(*_args, **_kwargs):
            # Simulate identity change + OOO set during ingestion:
            # Contributor 1 unlinks alice; contributor 2 verifies alice and goes OOO.
            storage.unlink_identity("1", 0)
            _verify("1", "bob")
            _verify("2", "alice")
            storage.set_contributor_ooo(
                "2",
                "alice",
                unavailable_until=datetime.now(timezone.utc) + timedelta(days=2),
                reason="away",
            )
            return []

        github_reader = MagicMock()
        github_reader.list_contributions.side_effect = _mutate_identity_during_ingestion
        github_reader.list_open_issues.return_value = []
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 10, "author": "dave", "requested_reviewers": ["bob"]},
            {"repo": "r", "number": 11, "author": "dave", "requested_reviewers": []},
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            False,
        )
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"], "2": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": False}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        import json

        audit_data = json.loads((tmp_path / "reports" / "audit.json").read_text(encoding="utf-8"))
        review_plans = [
            p for p in audit_data["github_assignment_plans"] if p.get("target_type") == "pull_request"
        ]
        assert len(review_plans) == 1
        plan = review_plans[0]
        assert plan["target_number"] == 11
        assert plan["assignee"] == "bob"
        assert plan["source"] == {
            "origin": "assignment_strategy",
            "selection_strategy": "workload_aware",
            "load_metric": "open_pr_requested_reviewers_plus_run_plans",
            "active_review_load": 1,
            "excluded_ooo_count": 1,
        }

    def test_rest_adapter_marks_pr_listing_incomplete_on_page2_error(self) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.github.rest import GitHubPaginationError, GitHubRestAdapter

        adapter = GitHubRestAdapter(org="o", token="t", api_base="https://api.github.com")
        adapter._list_repos = MagicMock(return_value=[{"name": "r", "owner": {"login": "o"}}])  # type: ignore[method-assign]

        def _fake_paginate(path: str, params: dict, *, raise_on_error: bool = False):
            assert raise_on_error is True
            yield [{"number": 1, "user": {"login": "dave"}, "draft": False, "requested_reviewers": []}]
            raise GitHubPaginationError("page 2 failed")

        adapter._paginate = MagicMock(side_effect=_fake_paginate)  # type: ignore[method-assign]

        prs = list(adapter.list_open_pull_requests())
        assert len(prs) == 1
        assert adapter.pr_listing_incomplete is True

    def test_rest_adapter_resets_pr_listing_incomplete_after_prior_issue_repo_failure(self) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.github.rest import GitHubRestAdapter

        adapter = GitHubRestAdapter(org="o", token="t", api_base="https://api.github.com")
        adapter._repo_listing_incomplete = True
        adapter._list_repos = MagicMock(return_value=[{"name": "r", "owner": {"login": "o"}}])  # type: ignore[method-assign]
        adapter._paginate = MagicMock(  # type: ignore[method-assign]
            return_value=iter(
                [[{"number": 1, "user": {"login": "dave"}, "draft": False, "requested_reviewers": []}]]
            )
        )

        prs = list(adapter.list_open_pull_requests())
        assert len(prs) == 1
        assert adapter.pr_listing_incomplete is False
        assert adapter.sync_repo_listing_incomplete is True

    def test_orchestrator_suppresses_review_plans_when_pr_listing_incomplete(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = [{"repo": "r", "number": 10, "assignees": []}]
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 20, "author": "dave"}
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            True,
        )
        github_reader.pr_listing_incomplete = True
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                issue_assignees=["Reviewer"],
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[IdentityMapping(discord_user_id="1", github_user="alice")],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Issue assignment ran, but review plans were suppressed due to incomplete PR listing
        github_writer.assign_issue.assert_called_once_with("o", "r", 10, "alice")
        github_writer.request_review.assert_not_called()

    def test_orchestrator_suppresses_review_plans_when_identity_lookup_fails(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.set_contributor_ooo(
            "1",
            "bob",
            unavailable_until=datetime.now(timezone.utc) + timedelta(days=2),
            reason="away",
        )
        storage.list_verified_identity_mappings = MagicMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("db error")
        )

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = [{"repo": "r", "number": 10, "assignees": []}]
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 20, "author": "dave"}
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            False,
        )
        github_reader.pr_listing_incomplete = False
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"], "2": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                issue_assignees=["Reviewer"],
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[
                IdentityMapping(discord_user_id="1", github_user="alice"),
                IdentityMapping(discord_user_id="2", github_user="bob"),
            ],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Issue assignment ran, but review plans were suppressed due to identity read failure
        github_writer.assign_issue.assert_called_once_with("o", "r", 10, "alice")
        github_writer.request_review.assert_not_called()

        # Verify audit report output in DRY_RUN mode (reports are generated in DRY_RUN/OBSERVER)
        cfg.runtime.mode = RunMode.DRY_RUN
        orch.run_once()

        import json

        audit_data = json.loads((tmp_path / "reports" / "audit.json").read_text(encoding="utf-8"))
        assert audit_data["review_planning_suppressed_reasons"] == ["identity_lookup_failed"]

    def test_orchestrator_preserves_initial_verified_identities_when_refresh_fails(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.list_verified_identity_mappings = MagicMock(  # type: ignore[method-assign]
            side_effect=[
                [IdentityMapping(discord_user_id="1", github_user="bob")],
                RuntimeError("db error on refresh"),
            ]
        )

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = [{"repo": "r", "number": 10, "assignees": []}]
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 20, "author": "dave"}
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            False,
        )
        github_reader.pr_listing_incomplete = False
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                issue_assignees=["Reviewer"],
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[
                IdentityMapping(discord_user_id="1", github_user="alice"),
            ],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Issue assignment preserves initial verified mapping ("bob"), not config fallback ("alice"),
        # while review planning remains suppressed due to identity refresh failure.
        github_writer.assign_issue.assert_called_once_with("o", "r", 10, "bob")
        github_writer.request_review.assert_not_called()

    def test_orchestrator_defaults_to_legacy_round_robin_when_flag_disabled(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import datetime, timedelta, timezone
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.set_contributor_ooo(
            "1",
            "alice",
            unavailable_until=datetime.now(timezone.utc) + timedelta(days=2),
            reason="away",
        )

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = []
        github_reader.list_open_pull_requests.return_value = [
            {"repo": "r", "number": 30, "author": "dave", "draft": True}
        ]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            True,
        )
        github_reader.pr_listing_incomplete = True
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Reviewer"], "2": ["Reviewer"]}
        discord_writer = MagicMock()

        # Default AssignmentConfig leaves workload_aware_review_routing=False (legacy round-robin)
        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(review_roles=["Reviewer"]),
            identity_mappings=[
                IdentityMapping(discord_user_id="1", github_user="alice"),
                IdentityMapping(discord_user_id="2", github_user="bob"),
            ],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Legacy round-robin picks "alice" (first alphabetically) without OOO/draft/incomplete guards
        github_writer.request_review.assert_called_once_with("r", 30, "alice")

        # Verify audit report output in DRY_RUN mode
        cfg.runtime.mode = RunMode.DRY_RUN
        orch.run_once()

        import json

        audit_data = json.loads((tmp_path / "reports" / "audit.json").read_text(encoding="utf-8"))
        assert "review_planning_suppressed_reasons" not in audit_data
        assert audit_data["github_assignment_plans"][0]["source"] == {"origin": "assignment_strategy"}

    def test_skips_prs_with_team_review_requests_without_affecting_individual_loads(self) -> None:
        from ghdcbot.engine.assignment import RoleBasedAssignmentStrategy
        from ghdcbot.engine.planning import _plan_review_requests

        prs = [
            {"repo": "r", "number": 1, "author": "dave", "requested_reviewers": [], "requested_teams": ["core-reviewers"], "has_requested_teams": True},
            {"repo": "r", "number": 2, "author": "dave", "requested_reviewers": ["alice"], "requested_teams": []},
            {"repo": "r", "number": 3, "author": "dave", "requested_reviewers": [], "requested_teams": []},
        ]
        # _plan_review_requests: PR #1 skipped due to team request, PR #2 skipped due to alice, PR #3 goes to bob (load 0 < alice's 1)
        plans = _plan_review_requests(prs, ["alice", "bob"], workload_aware=True)
        assert len(plans) == 1
        assert plans[0].target_number == 3
        assert plans[0].assignee == "bob"
        assert plans[0].source["active_review_load"] == 0

        # RoleBasedAssignmentStrategy: same behavior
        strategy = RoleBasedAssignmentStrategy({"Reviewer": ["alice", "bob"]}, [], ["Reviewer"], workload_aware=True)
        strat_plans = strategy.plan_review_requests(prs, [])
        assert len(strat_plans) == 1
        assert strat_plans[0].pr_number == 3
        assert strat_plans[0].reviewer == "bob"
        assert strat_plans[0].active_review_load == 0

    def test_orchestrator_continues_sync_when_suppression_audit_append_fails(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from ghdcbot.adapters.storage.sqlite import SqliteStorage
        from ghdcbot.config.models import (
            AssignmentConfig,
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.orchestrator import Orchestrator

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.append_audit_event = MagicMock(side_effect=OSError("audit_events.jsonl read-only"))

        github_reader = MagicMock()
        github_reader.list_contributions.return_value = []
        github_reader.list_open_issues.return_value = [{"repo": "r", "number": 10}]
        github_reader.list_open_pull_requests.return_value = [{"repo": "r", "number": 20, "author": "dave"}]
        github_reader.list_open_pull_requests_with_status.return_value = (
            github_reader.list_open_pull_requests.return_value,
            True,
        )
        github_reader.pr_listing_incomplete = True
        github_reader.sync_incomplete_repos = ()
        github_reader.sync_repo_listing_incomplete = False

        github_writer = MagicMock()
        discord_reader = MagicMock()
        discord_reader.list_member_roles.return_value = {"1": ["Contributor", "Reviewer"]}
        discord_writer = MagicMock()

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t", permissions={"read": True, "write": True}),
            discord=DiscordConfig(guild_id="g", token="d"),
            assignments=AssignmentConfig(
                issue_assignees=["Contributor"],
                review_roles=["Reviewer"],
                workload_aware_review_routing=True,
            ),
            identity_mappings=[IdentityMapping(discord_user_id="1", github_user="alice")],
        )

        orch = Orchestrator(
            github_reader=github_reader,
            github_writer=github_writer,
            discord_reader=discord_reader,
            discord_writer=discord_writer,
            storage=storage,
            config=cfg,
        )
        orch.run_once()

        # Review plans stayed suppressed, while issue assignment still ran
        github_writer.request_review.assert_not_called()
        github_writer.assign_issue.assert_called_once_with("o", "r", 10, "alice")

    @pytest.mark.asyncio
    async def test_ooo_clear_command_authorization_self_denied_and_moderator(
        self, tmp_path
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch

        import discord

        from ghdcbot.bot import run_bot
        from ghdcbot.config.models import (
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t"),
            discord=DiscordConfig(guild_id="12345", token="d"),
        )
        storage = MagicMock()
        storage.clear_contributor_ooo.return_value = True
        github = MagicMock()
        captured: list = []
        orig_tree_init = discord.app_commands.CommandTree.__init__

        def mock_tree_init(tree_self, client) -> None:
            captured.append(tree_self)
            orig_tree_init(tree_self, client)

        def fake_build_adapter(name: str, **kwargs):
            return storage if "data_dir" in kwargs else github

        with (
            patch("ghdcbot.bot.load_config", return_value=cfg),
            patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
            patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
            patch("ghdcbot.bot.GitHubIdentityReader"),
            patch("ghdcbot.bot.IdentityLinkService"),
            patch("ghdcbot.bot.SocialProfileService"),
            patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
            patch("discord.Client.run", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                run_bot("dummy.yaml")

        ooo_group = next(
            c
            for c in captured[0].get_commands(guild=discord.Object(id=12345))
            if c.name == "ooo"
        )
        clear_cmd = {c.name: c for c in ooo_group.commands}["clear"]

        def _make_interaction(user_id: int, *, admin: bool = False, manage_guild: bool = False):
            inter = MagicMock()
            inter.user = SimpleNamespace(
                id=user_id,
                roles=[],
                guild_permissions=SimpleNamespace(
                    administrator=admin, manage_guild=manage_guild
                ),
            )
            inter.guild = SimpleNamespace(id=12345)
            inter.guild_id = 12345
            inter.channel_id = 999
            inter.response.defer = AsyncMock()
            inter.response.send_message = AsyncMock()
            inter.followup.send = AsyncMock()
            return inter

        # 1. Self-clear succeeds without admin/manage_guild
        self_inter = _make_interaction(100)
        await clear_cmd.callback(self_inter, user=None)
        storage.clear_contributor_ooo.assert_called_once_with("100")

        # 2. Non-moderator cross-user clear is denied and never touches storage
        storage.clear_contributor_ooo.reset_mock()
        denied_inter = _make_interaction(100)
        await clear_cmd.callback(denied_inter, user=SimpleNamespace(id=200))
        storage.clear_contributor_ooo.assert_not_called()
        denied_inter.response.send_message.assert_awaited_once()
        assert "Only maintainers/admins" in denied_inter.response.send_message.call_args.args[0]

        # 3. Moderator (manage_guild) cross-user clear succeeds
        mod_inter = _make_interaction(100, manage_guild=True)
        await clear_cmd.callback(mod_inter, user=SimpleNamespace(id=200))
        storage.clear_contributor_ooo.assert_called_once_with("200")

        # 4. Administrator cross-user clear succeeds
        storage.clear_contributor_ooo.reset_mock()
        admin_inter = _make_interaction(100, admin=True)
        await clear_cmd.callback(admin_inter, user=SimpleNamespace(id=300))
        storage.clear_contributor_ooo.assert_called_once_with("300")

        storage.clear_contributor_ooo.return_value = False
        storage.append_audit_event.reset_mock()
        inactive_inter = _make_interaction(100)
        await clear_cmd.callback(inactive_inter, user=None)
        inactive_inter.followup.send.assert_awaited_once_with(
            "No active out-of-office window found.", ephemeral=True
        )
        storage.append_audit_event.assert_not_called()

    def test_excluded_ooo_count_deduplicates_case_variants(self) -> None:
        from ghdcbot.engine.planning import _plan_review_requests

        prs = [{"repo": "r", "number": 1, "author": "dave", "requested_reviewers": []}]
        plans = _plan_review_requests(
            prs,
            ["Alice", "alice", "bob"],
            workload_aware=True,
            ooo_github_users=["alice"],
        )
        assert len(plans) == 1
        assert plans[0].assignee == "bob"
        assert plans[0].source["excluded_ooo_count"] == 1

    @pytest.mark.asyncio
    async def test_ooo_set_rejects_unverified_user_with_only_config_mapping(
        self, tmp_path
    ) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch

        import discord

        from ghdcbot.bot import run_bot
        from ghdcbot.config.models import (
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            IdentityMapping,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="o", token="t"),
            discord=DiscordConfig(guild_id="12345", token="d"),
            identity_mappings=[IdentityMapping(discord_user_id="100", github_user="alice")],
        )
        storage = MagicMock()
        storage.list_verified_identity_mappings.return_value = []
        github = MagicMock()
        captured: list = []
        orig_tree_init = discord.app_commands.CommandTree.__init__

        def mock_tree_init(tree_self, client) -> None:
            captured.append(tree_self)
            orig_tree_init(tree_self, client)

        def fake_build_adapter(name: str, **kwargs):
            return storage if "data_dir" in kwargs else github

        with (
            patch("ghdcbot.bot.load_config", return_value=cfg),
            patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
            patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
            patch("ghdcbot.bot.GitHubIdentityReader"),
            patch("ghdcbot.bot.IdentityLinkService"),
            patch("ghdcbot.bot.SocialProfileService"),
            patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
            patch("discord.Client.run", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                run_bot("dummy.yaml")

        ooo_group = next(
            c
            for c in captured[0].get_commands(guild=discord.Object(id=12345))
            if c.name == "ooo"
        )
        set_cmd = {c.name: c for c in ooo_group.commands}["set"]

        inter = MagicMock()
        inter.user = SimpleNamespace(
            id=100,
            roles=[],
            guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        )
        inter.guild = SimpleNamespace(id=12345)
        inter.guild_id = 12345
        inter.channel_id = 999
        inter.response.defer = AsyncMock()
        inter.followup.send = AsyncMock()

        await set_cmd.callback(inter, days=3, reason="vacation")
        storage.set_contributor_ooo.assert_not_called()
        assert "Link and verify your GitHub account" in inter.followup.send.call_args.args[0]

    def test_pr_status_completeness_is_call_local_and_isolated_from_shared_flags(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import MagicMock, patch

        from ghdcbot.adapters.github.rest import GitHubRestAdapter
        from ghdcbot.engine.pr_status import fetch_all_open_pr_health

        monkeypatch.setattr("ghdcbot.config.loader._ACTIVE_CONFIG", None)
        adapter = GitHubRestAdapter(
            org="AOSSIE-Org",
            token="fake-token",
            api_base="https://api.github.com",
        )
        # Simulate stale/concurrent shared flags on the adapter
        adapter._pr_listing_incomplete = True
        adapter._repo_listing_incomplete = True

        class _Resp:
            def __init__(self, status_code, data, headers=None):
                self.status_code = status_code
                self._data = data
                self.headers = headers or {}

            def json(self):
                return self._data

        def _fake_request(method, path, params=None, **kwargs):
            page = (params or {}).get("page", 1)
            if path == "/orgs/AOSSIE-Org/repos":
                if page == 1:
                    return _Resp(
                        200,
                        [{"name": "RepoA", "owner": {"login": "AOSSIE-Org"}}],
                        headers={"Link": '<https://api.github.com/orgs/AOSSIE-Org/repos?page=2>; rel="next"'},
                    )
                # Page 2 of org discovery fails
                return _Resp(500, {"message": "boom"})
            if path == "/repos/AOSSIE-Org/RepoA/pulls":
                return _Resp(
                    200,
                    [
                        {
                            "number": 10,
                            "title": "Healthy PR",
                            "html_url": "https://github.com/AOSSIE-Org/RepoA/pull/10",
                            "user": {"login": "alice"},
                            "draft": False,
                            "created_at": "2026-06-01T00:00:00Z",
                            "updated_at": "2026-06-01T00:00:00Z",
                            "requested_reviewers": [],
                            "requested_teams": [],
                            "head": {"sha": "abc123"},
                        }
                    ],
                )
            return _Resp(200, [])

        adapter._request = _fake_request
        adapter._request_with_status = _fake_request

        # Unscoped call sees page 2 discovery failure
        _, unscoped_inc, unscoped_repos = adapter.list_open_pull_requests_with_status()
        assert unscoped_inc is True
        assert "*" in unscoped_repos

        # Repo-scoped call for RepoA (found on page 1) succeeds cleanly and leaves shared flags untouched
        prs, scoped_inc, scoped_repos = adapter.list_open_pull_requests_with_status(repo="RepoA")
        assert scoped_inc is False
        assert scoped_repos == frozenset()
        assert len(prs) == 1
        assert adapter._pr_listing_incomplete is True
        assert adapter._repo_listing_incomplete is True

        # fetch_all_open_pr_health(repo="RepoA") succeeds despite page 2 discovery error and shared flags
        with patch("ghdcbot.engine.pr_status.fetch_pr_health", return_value=MagicMock(repo="RepoA", number=10)):
            items, total = fetch_all_open_pr_health(adapter, "AOSSIE-Org", repo="RepoA")
        assert total == 1
        assert len(items) == 1
