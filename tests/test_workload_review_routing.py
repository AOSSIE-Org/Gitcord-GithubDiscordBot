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

        assert storage.clear_contributor_ooo("111") is True
        assert storage.clear_contributor_ooo("111") is False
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
            ooo_github_users={"bob"},
        )
        assert plans == []

    def test_assignment_strategy_respects_ooo_draft_and_loads(self) -> None:
        strategy = RoleBasedAssignmentStrategy(
            role_to_github_users={"Reviewer": ["alice", "bob", "carol"]},
            issue_roles=[],
            review_roles=["Reviewer"],
            ooo_github_users={"bob"},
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
        )
        plans = strategy.plan_review_requests(projected, [])
        # PR 1 is draft (skipped), PR 2 already has alice (load=1, skipped), PR 3 goes to bob (load=0)
        assert [(p.pr_number, p.reviewer) for p in plans] == [(3, "bob")]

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
            assignments=AssignmentConfig(issue_assignees=["Reviewer"], review_roles=["Reviewer"]),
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
            assignments=AssignmentConfig(review_roles=["Reviewer"]),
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
            assignments=AssignmentConfig(review_roles=["Reviewer"]),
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
            assignments=AssignmentConfig(review_roles=["Reviewer"]),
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
            assignments=AssignmentConfig(issue_assignees=["Reviewer"], review_roles=["Reviewer"]),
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
            assignments=AssignmentConfig(issue_assignees=["Reviewer"], review_roles=["Reviewer"]),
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
