"""Tests for system diagnostics (ghdcbot doctor) and SQLite retention pruning."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.cli import main as cli_main
from ghdcbot.config.models import (
    AssignmentConfig,
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    RepoFilterConfig,
    RuntimeConfig,
)
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import RunMode
from ghdcbot.engine.diagnostics import format_doctor_report, run_diagnostics


def _make_config(data_dir: str, *, mode: RunMode = RunMode.DRY_RUN) -> BotConfig:
    return BotConfig(
        runtime=RuntimeConfig(
            mode=mode,
            data_dir=data_dir,
            github_adapter="github_rest",
            discord_adapter="discord_api",
            storage_adapter="sqlite",
        ),
        github=GitHubConfig(org="AOSSIE-Org", token="test-token"),
        discord=DiscordConfig(guild_id="12345", token="test-discord-token"),
    )


class TestSqliteDiagnosticsAndPruning:
    def test_diagnostics_on_missing_and_initialized_db(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        before = storage.get_storage_diagnostics()
        assert before["db_exists"] is False
        assert before["integrity_ok"] is False

        storage.init_schema()
        after = storage.get_storage_diagnostics()
        assert after["db_exists"] is True
        assert after["integrity_ok"] is True
        assert after["journal_mode"] in {"delete", "wal"}
        assert "contributions" in after["table_counts"]

    def test_prune_stale_records_preserves_recent_and_verified(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        # Old contribution (400 days ago) vs recent (10 days ago)
        storage.record_contributions([
            ContributionEvent("alice", "pr_opened", "Gitcord", now - timedelta(days=400), {"pr_number": 1}),
            ContributionEvent("bob", "pr_opened", "Gitcord", now - timedelta(days=10), {"pr_number": 2}),
        ])
        # Old notification vs recent notification
        old_event = ContributionEvent("alice", "pr_opened", "Gitcord", now - timedelta(days=200), {"pr_number": 1})
        storage.mark_notification_sent("old_key", old_event, "111", None)
        with storage._connect() as conn:
            conn.execute(
                "UPDATE notifications_sent SET sent_at = ? WHERE dedupe_key = ?",
                ((now - timedelta(days=200)).isoformat(), "old_key"),
            )
        storage.mark_notification_sent("new_key", old_event, "111", None)

        # Expired pending claim vs verified claim
        storage.create_identity_claim("111", "alice", "CODE1", now - timedelta(days=10))
        storage.create_identity_claim("222", "bob", "CODE2", now - timedelta(days=10))
        storage.mark_identity_verified("222", "bob")

        res = storage.prune_stale_records(
            contribution_retention_days=365,
            notification_retention_days=180,
            expired_claim_grace_days=7,
            prune_contributions=True,
            now=now,
        )
        assert res == {
            "deleted_contributions": 1,
            "deleted_notifications": 1,
            "deleted_expired_claims": 1,
        }
        assert len(storage.list_contributions(datetime(2020, 1, 1, tzinfo=timezone.utc))) == 1
        assert storage.was_notification_sent("new_key") is True
        assert storage.was_notification_sent("old_key") is False
        assert len(storage.list_verified_identity_mappings()) == 1

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"contribution_retention_days": 0},
            {"notification_retention_days": -1},
            {"expired_claim_grace_days": True},
        ],
    )
    def test_prune_rejects_invalid_retention_days(self, tmp_path, kwargs: dict) -> None:
        storage = SqliteStorage(str(tmp_path))
        with pytest.raises(ValueError):
            storage.prune_stale_records(**kwargs)


class TestDoctorEngineAndCli:
    def test_run_diagnostics_flags_unsafe_bulk_config_and_blocked_route(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.set_repo_channel_route(repo="secret-repo", channel_id="999")

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="github_rest",
                discord_adapter="discord_api",
                storage_adapter="sqlite",
            ),
            github=GitHubConfig(
                org="AOSSIE-Org",
                token="t",
                repos=RepoFilterConfig(mode="deny", names=["secret-repo"]),
                permissions={"read": True, "write": True},
            ),
            discord=DiscordConfig(guild_id="1", token="d"),
            assignments=AssignmentConfig(issue_assignees=["Maintainer"]),
        )
        report = run_diagnostics(cfg, storage)
        assert report.has_failures is False
        by_name = {c.name: c for c in report.checks}
        assert by_name["sqlite_db"].status == "ok"
        assert by_name["sync_safety"].status == "warn"
        assert by_name["channel_routes"].status == "warn"

        rendered = format_doctor_report(report, as_json=True)
        parsed = json.loads(rendered)
        assert parsed["has_failures"] is False
        assert len(parsed["checks"]) == 4

    def test_cli_doctor_json_and_prune(self, tmp_path, monkeypatch, capsys) -> None:
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        storage = SqliteStorage(str(data_dir))
        storage.init_schema()

        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            f"""
runtime:
  mode: dry-run
  data_dir: "{str(data_dir).replace(chr(92), "/")}"
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
github:
  org: AOSSIE-Org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--prune", "--json"],
        )
        cli_main()
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert payload["has_failures"] is False
        assert payload["prune_result"] == {
            "deleted_contributions": 0,
            "deleted_notifications": 0,
            "deleted_expired_claims": 0,
        }

    def test_prune_preserves_pr_merged_and_coderabbit_reminders(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        old_contrib_ts = now - timedelta(days=400)
        old_notif_ts = (now - timedelta(days=200)).isoformat()

        storage.record_contributions(
            [
                ContributionEvent("alice", "pr_merged", "Gitcord", old_contrib_ts, {"pr_number": 1}),
                ContributionEvent("alice", "pr_opened", "Gitcord", old_contrib_ts, {"pr_number": 1}),
            ]
        )
        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("coderabbit_reminder:Gitcord:1:111", "coderabbit_reminder", "alice", "111", "Gitcord", "dm", old_notif_ts),
            )
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("pr_reviewed:Gitcord:1:alice:bob:APPROVED", "pr_reviewed", "alice", "111", "Gitcord", "dm", old_notif_ts),
            )
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("issue_comment:Gitcord:1:111", "issue_comment", "alice", "111", "Gitcord", "dm", old_notif_ts),
            )

        # Default prune leaves contributions untouched (opt-in via prune_contributions=True)
        dry_res = storage.prune_stale_records(now=now, dry_run=True, prune_contributions=True)
        assert dry_res["deleted_contributions"] == 1
        assert dry_res["deleted_notifications"] == 1
        assert len(storage.list_contributions(datetime(2000, 1, 1, tzinfo=timezone.utc))) == 2
        assert storage.was_notification_sent("issue_comment:Gitcord:1:111") is True

        default_res = storage.prune_stale_records(now=now)
        assert default_res["deleted_contributions"] == 0
        assert default_res["deleted_notifications"] == 1
        assert len(storage.list_contributions(datetime(2000, 1, 1, tzinfo=timezone.utc))) == 2

        res = storage.prune_stale_records(now=now, prune_contributions=True, batch_size=1)
        assert res["deleted_contributions"] == 1
        assert res["deleted_notifications"] == 0
        remaining_events = storage.list_contributions(datetime(2000, 1, 1, tzinfo=timezone.utc))
        assert [e.event_type for e in remaining_events] == ["pr_merged"]
        assert storage.was_notification_sent("coderabbit_reminder:Gitcord:1:111") is True
        assert storage.was_notification_sent("pr_reviewed:Gitcord:1:alice:bob:APPROVED") is True
        assert storage.was_notification_sent("issue_comment:Gitcord:1:111") is False

        with storage._connect() as conn:
            indexes = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index'"
                ).fetchall()
            }
        assert {
            "idx_contributions_created_at",
            "idx_notifications_sent_sent_at",
            "idx_identity_links_verified_expires_at",
        }.issubset(indexes)

    def test_doctor_handles_corrupt_sqlite_db_and_formats_expired_claims(self, tmp_path) -> None:
        from ghdcbot.config.models import BotConfig, DiscordConfig, GitHubConfig, RuntimeConfig
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.diagnostics import format_doctor_report, run_diagnostics

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "state.db").write_bytes(b"not a database")
        storage = SqliteStorage(str(data_dir))
        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(data_dir),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="AOSSIE-Org", token="t"),
            discord=DiscordConfig(guild_id="12345", token="d"),
        )

        report = run_diagnostics(cfg, storage=storage, prune=True)
        assert report.has_failures is True
        assert report.prune_result is None
        by_name = {c.name: c for c in report.checks}
        assert by_name["sqlite_db"].status == "fail"
        assert by_name["storage_prune"].status == "fail"

        # Valid DB terminal output includes Expired pending claims even when 0
        valid_dir = tmp_path / "valid"
        valid_storage = SqliteStorage(str(valid_dir))
        valid_storage.init_schema()
        valid_cfg = cfg.model_copy(
            update={"runtime": cfg.runtime.model_copy(update={"data_dir": str(valid_dir)})}
        )
        valid_report = run_diagnostics(valid_cfg, storage=valid_storage)
        text = format_doctor_report(valid_report)
        assert "Expired pending claims: 0" in text

    def test_doctor_reports_override_warning_effective_routes_and_prune_failure(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ghdcbot.config.models import (
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            RepoFilterConfig,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode
        from ghdcbot.engine.diagnostics import run_diagnostics

        monkeypatch.setenv("GITCORD_SYNC_SAFETY_OVERRIDE", "1")
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.set_repo_channel_route("RepoB", "999", set_by_discord_id="1")

        # Allow mode: stored route RepoB expands effective allowlist -> channel_routes is ok
        allow_cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.ACTIVE,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(
                org="AOSSIE-Org",
                token="t",
                repos=RepoFilterConfig(mode="allow", names=["RepoA"]),
            ),
            discord=DiscordConfig(guild_id="12345", token="d"),
        )
        allow_report = run_diagnostics(
            allow_cfg, storage=storage, prune=True, contribution_retention_days=0
        )
        by_name = {c.name: c for c in allow_report.checks}
        assert by_name["sync_safety"].status == "warn"
        assert "GITCORD_SYNC_SAFETY_OVERRIDE" in by_name["sync_safety"].detail
        assert by_name["channel_routes"].status == "ok"
        assert by_name["storage_prune"].status == "fail"
        assert allow_report.has_failures is True
        assert allow_report.prune_result is None

        # Deny mode: stored route RepoB in deny list still produces warn
        deny_cfg = allow_cfg.model_copy(
            update={
                "github": allow_cfg.github.model_copy(
                    update={"repos": RepoFilterConfig(mode="deny", names=["RepoB"])}
                )
            }
        )
        deny_report = run_diagnostics(deny_cfg, storage=storage)
        deny_checks = {c.name: c for c in deny_report.checks}
        assert deny_checks["channel_routes"].status == "warn"

        # YAML pr_open_channels blocked by deny filter even with empty stored routes -> warn
        yaml_storage = SqliteStorage(str(tmp_path / "yaml_routes"))
        yaml_storage.init_schema()
        yaml_deny_cfg = allow_cfg.model_copy(
            update={
                "runtime": allow_cfg.runtime.model_copy(update={"data_dir": str(tmp_path / "yaml_routes")}),
                "github": allow_cfg.github.model_copy(
                    update={"repos": RepoFilterConfig(mode="deny", names=["Secret"])}
                ),
                "discord": allow_cfg.discord.model_copy(
                    update={"pr_open_channels": {"Secret": "123456"}}
                ),
            }
        )
        yaml_deny_report = run_diagnostics(yaml_deny_cfg, storage=yaml_storage)
        yaml_checks = {c.name: c for c in yaml_deny_report.checks}
        assert yaml_checks["channel_routes"].status == "warn"
        assert "Secret" in yaml_checks["channel_routes"].detail

    def test_prune_preserves_notifications_replayable_by_persisted_cursor(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        storage.set_cursor("github", now - timedelta(days=200))

        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("replayable_key", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=190)).isoformat()),
            )
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("ancient_key", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=250)).isoformat()),
            )

        res = storage.prune_stale_records(now=now)
        assert res["deleted_notifications"] == 1
        assert storage.was_notification_sent("replayable_key") is True
        assert storage.was_notification_sent("ancient_key") is False

    def test_doctor_cli_reports_regular_file_data_dir_as_json(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ghdcbot.cli import main as cli_main

        file_data_dir = tmp_path / "not_a_dir"
        file_data_dir.write_text("file", encoding="utf-8")
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {file_data_dir}
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
github:
  org: AOSSIE-Org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--json"],
        )
        with pytest.raises(SystemExit) as exc_info:
            cli_main()
        assert exc_info.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["has_failures"] is True
        assert payload["checks"][0]["name"] == "data_dir"
        assert payload["checks"][0]["status"] == "fail"

    def test_doctor_remote_config_stays_offline_without_check_network(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import ghdcbot.config.loader as loader_mod
        from ghdcbot.cli import main as cli_main

        def _forbid_network(*_args, **_kwargs):
            raise AssertionError("fetch_remote_config_yaml must not be called without --check-network")

        monkeypatch.setattr(loader_mod, "fetch_remote_config_yaml", _forbid_network)

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {data_dir}
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
github:
  org: AOSSIE-Org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
remote_config:
  enabled: true
  owner: AOSSIE-Org
  repo: .github
  path: gitcord.yaml
""",
            encoding="utf-8",
        )

        # 1. Without cache: fails with remote_config check in JSON report, no network call
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--json"],
        )
        with pytest.raises(SystemExit) as exc_info:
            cli_main()
        assert exc_info.value.code == 1
        no_cache_payload = json.loads(capsys.readouterr().out)
        assert no_cache_payload["has_failures"] is True
        assert no_cache_payload["checks"][0]["name"] == "remote_config"
        assert no_cache_payload["checks"][0]["status"] == "fail"

        # 2. With cache: loads cached remote config offline, no network call
        (data_dir / "remote_config_cache.yaml").write_text(
            "github:\n  org: AOSSIE-Org\n",
            encoding="utf-8",
        )
        cli_main()
        cached_payload = json.loads(capsys.readouterr().out)
        assert cached_payload["has_failures"] is False

        # 3. With --check-network and no cache when fetch fails: still emits JSON report
        (data_dir / "remote_config_cache.yaml").unlink()
        from ghdcbot.core.errors import ConfigError

        def _failing_fetch(*_args, **_kwargs):
            raise ConfigError("GitHub unreachable")

        monkeypatch.setattr(loader_mod, "fetch_remote_config_yaml", _failing_fetch)
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--check-network", "--json"],
        )
        with pytest.raises(SystemExit) as exc_info:
            cli_main()
        assert exc_info.value.code == 1
        net_fail_payload = json.loads(capsys.readouterr().out)
        assert net_fail_payload["has_failures"] is True
        assert net_fail_payload["checks"][0]["name"] == "config"
        assert net_fail_payload["checks"][0]["status"] == "fail"

    def test_doctor_cli_prune_dry_run_does_not_delete(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ghdcbot.cli import main as cli_main

        data_dir = tmp_path / "data"
        storage = SqliteStorage(str(data_dir))
        storage.init_schema()
        old_ts = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("old_notif", "issue_comment", "alice", "111", "Gitcord", "dm", old_ts),
            )

        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {data_dir}
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
github:
  org: AOSSIE-Org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--prune", "--dry-run", "--json"],
        )
        cli_main()
        payload = json.loads(capsys.readouterr().out)
        assert payload["has_failures"] is False
        assert payload["prune_result"] == {
            "deleted_contributions": 0,
            "deleted_notifications": 1,
            "deleted_expired_claims": 0,
        }
        assert storage.was_notification_sent("old_notif") is True

    def test_prune_dry_run_does_not_delete_null_dedupe_key_duplicates_or_init_missing_db(
        self, tmp_path
    ) -> None:
        # Missing DB returns zero counts without creating tables
        missing_storage = SqliteStorage(str(tmp_path / "missing"))
        assert missing_storage.prune_stale_records(dry_run=True) == {
            "deleted_contributions": 0,
            "deleted_notifications": 0,
            "deleted_expired_claims": 0,
        }
        assert not (tmp_path / "missing" / "state.db").exists()

        # Legacy DB with NULL dedupe_key duplicates must not be mutated during dry_run
        import sqlite3

        legacy_dir = tmp_path / "legacy"
        legacy_dir.mkdir()
        db_path = legacy_dir / "state.db"
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """
                CREATE TABLE contributions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    github_user TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            for _ in range(2):
                conn.execute(
                    """
                    INSERT INTO contributions
                        (github_user, event_type, repo, created_at, payload_json)
                    VALUES ('alice', 'pr_opened', 'Gitcord', '2025-01-01T00:00:00+00:00', '{}')
                    """
                )
        legacy_storage = SqliteStorage(str(legacy_dir))
        res = legacy_storage.prune_stale_records(dry_run=True, prune_contributions=True)
        assert res["deleted_contributions"] == 2
        with sqlite3.connect(db_path) as conn:
            row_count = conn.execute("SELECT COUNT(*) FROM contributions").fetchone()[0]
        assert row_count == 2

    def test_cli_doctor_json_reports_runtime_credential_error(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        import json
        import sys
        from unittest.mock import patch

        from ghdcbot.cli import main as cli_main

        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text("runtime: {}\n", encoding="utf-8")
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--check-network", "--json"],
        )
        with patch("ghdcbot.cli.load_config", side_effect=RuntimeError("No GitHub credentials configured")):
            with pytest.raises(SystemExit) as exc_info:
                cli_main()
        assert exc_info.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["has_failures"] is True
        assert payload["checks"][0]["name"] == "config"
        assert "No GitHub credentials configured" in payload["checks"][0]["detail"]

    def test_build_github_httpx_client_and_probe_reject_plain_http(self, tmp_path) -> None:
        from unittest.mock import patch

        from ghdcbot.adapters.github.app_auth import build_github_httpx_client
        from ghdcbot.engine.diagnostics import _probe_github_rate_limit

        with pytest.raises(ValueError, match="non-HTTPS"):
            build_github_httpx_client("secret-token", api_base="http://api.github.com")

        cfg = _make_config(str(tmp_path))
        cfg = cfg.model_copy(
            update={"github": cfg.github.model_copy(update={"api_base": "http://api.github.com"})}
        )
        with patch("httpx.Client") as mock_client:
            check = _probe_github_rate_limit(cfg)
        assert check.status == "fail"
        assert "non-HTTPS" in check.detail
        mock_client.assert_not_called()

    def test_prune_preserves_30d_fallback_notifications_when_global_cursor_missing(
        self, tmp_path
    ) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("recent_no_cursor", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=2)).isoformat()),
            )
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("old_no_cursor", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=45)).isoformat()),
            )

        res = storage.prune_stale_records(notification_retention_days=1, now=now)
        assert res["deleted_notifications"] == 1
        assert storage.was_notification_sent("recent_no_cursor") is True
        assert storage.was_notification_sent("old_no_cursor") is False

    def test_cli_doctor_json_reports_value_error_from_insecure_api_base(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from unittest.mock import patch

        cfg_path = tmp_path / "config.yaml"
        cfg_path.write_text("runtime: {}\n", encoding="utf-8")
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--check-network", "--json"],
        )
        with patch(
            "ghdcbot.cli.load_config",
            side_effect=ValueError("Refusing to send GitHub credentials over non-HTTPS api_base"),
        ):
            with pytest.raises(SystemExit) as exc_info:
                cli_main()
        assert exc_info.value.code == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["has_failures"] is True
        assert payload["checks"][0]["name"] == "config"
        assert "non-HTTPS" in payload["checks"][0]["detail"]

    def test_load_config_offline_remote_expands_env_var_in_data_dir(
        self, tmp_path, monkeypatch
    ) -> None:
        from unittest.mock import patch

        from ghdcbot.config.loader import load_config

        cache_dir = tmp_path / "cached_data"
        cache_dir.mkdir()
        (cache_dir / "remote_config_cache.yaml").write_text(
            "github:\n  org: AOSSIE-Org\n  repos:\n    mode: allow\n    names:\n      - CacheOnlyRepo\n",
            encoding="utf-8",
        )
        (cache_dir / "remote_config_cache.meta.yaml").write_text(
            "source: AOSSIE-Org/.github/gitcord.yaml\nsha: abc123\n", encoding="utf-8"
        )
        monkeypatch.setenv("GITCORD_TEST_DATA_DIR", str(cache_dir))

        cfg_path = tmp_path / "bootstrap.yaml"
        cfg_path.write_text(
            """runtime:
  mode: dry-run
  data_dir: ${GITCORD_TEST_DATA_DIR}
  github_adapter: github_rest
  discord_adapter: discord_api
  storage_adapter: sqlite
remote_config:
  enabled: true
  owner: AOSSIE-Org
github:
  org: AOSSIE-Org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        with patch("ghdcbot.config.loader.fetch_remote_config_yaml") as mock_fetch:
            cfg = load_config(str(cfg_path), offline_remote_only=True)
        mock_fetch.assert_not_called()
        assert cfg.runtime.data_dir == str(cache_dir)
        assert cfg.github.repos is not None
        assert cfg.github.repos.names == ["CacheOnlyRepo"]

    def test_diagnostics_passes_activity_period_days_for_no_cursor_fallback(
        self, tmp_path
    ) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("k45", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=45)).isoformat()),
            )
        cfg = _make_config(str(tmp_path))
        cfg = cfg.model_copy(
            update={"runtime": cfg.runtime.model_copy(update={"activity_period_days": 90})}
        )
        report = run_diagnostics(
            cfg, storage, prune=True, notification_retention_days=1, now=now
        )
        assert report.prune_result is not None
        assert report.prune_result["deleted_notifications"] == 0
        assert storage.was_notification_sent("k45") is True

    def test_load_config_offline_remote_rejects_mismatched_cache_source(self, tmp_path) -> None:
        from ghdcbot.config.loader import OfflineRemoteConfigUnavailableError, load_config

        cache_dir = tmp_path / "cached_data"
        cache_dir.mkdir()
        (cache_dir / "remote_config_cache.yaml").write_text(
            "github:\n  org: OrgA\n", encoding="utf-8"
        )
        (cache_dir / "remote_config_cache.meta.yaml").write_text(
            "source: OrgA/.github/gitcord.yaml\nsha: abc123\n", encoding="utf-8"
        )
        cfg_path = tmp_path / "bootstrap.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {cache_dir.as_posix()}
  github_adapter: github_rest
  discord_adapter: discord_api
  storage_adapter: sqlite
remote_config:
  enabled: true
  owner: OrgB
github:
  org: OrgB
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        with pytest.raises(OfflineRemoteConfigUnavailableError, match="does not match"):
            load_config(str(cfg_path), offline_remote_only=True)

    def test_cli_doctor_check_network_warns_when_remote_fetch_falls_back_to_cache(
        self, tmp_path, monkeypatch, capsys
    ) -> None:
        from unittest.mock import patch

        from ghdcbot.core.errors import ConfigError

        cache_dir = tmp_path / "cached_data"
        cache_dir.mkdir()
        (cache_dir / "remote_config_cache.yaml").write_text(
            "github:\n  org: AOSSIE-Org\n", encoding="utf-8"
        )
        (cache_dir / "remote_config_cache.meta.yaml").write_text(
            "source: AOSSIE-Org/.github/gitcord.yaml\nsha: abc123\n", encoding="utf-8"
        )
        cfg_path = tmp_path / "bootstrap.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {cache_dir.as_posix()}
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
remote_config:
  enabled: true
  owner: AOSSIE-Org
github:
  org: AOSSIE-Org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        monkeypatch.setattr(
            sys,
            "argv",
            ["ghdcbot", "--config", str(cfg_path), "doctor", "--check-network", "--json"],
        )
        with (
            patch(
                "ghdcbot.config.loader.fetch_remote_config_yaml",
                side_effect=ConfigError("HTTP 404"),
            ),
            patch(
                "ghdcbot.engine.diagnostics._probe_github_rate_limit",
                return_value=__import__("ghdcbot.engine.diagnostics", fromlist=["DiagnosticCheck"]).DiagnosticCheck(
                    name="github_api", status="ok", detail="authenticated"
                ),
            ),
        ):
            cli_main()
        payload = json.loads(capsys.readouterr().out)
        by_name = {c["name"]: c for c in payload["checks"]}
        assert by_name["remote_config"]["status"] == "warn"
        assert "HTTP 404" in by_name["remote_config"]["detail"]

    def test_load_config_offline_remote_accepts_owner_repo_case_differences(
        self, tmp_path
    ) -> None:
        from ghdcbot.config.loader import load_config

        cache_dir = tmp_path / "cached_data"
        cache_dir.mkdir()
        (cache_dir / "remote_config_cache.yaml").write_text(
            "github:\n  org: AOSSIE-Org\n", encoding="utf-8"
        )
        (cache_dir / "remote_config_cache.meta.yaml").write_text(
            "source: AOSSIE-Org/.github/gitcord.yaml\nsha: abc123\n", encoding="utf-8"
        )
        cfg_path = tmp_path / "bootstrap.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {cache_dir.as_posix()}
  github_adapter: github_rest
  discord_adapter: discord_api
  storage_adapter: sqlite
remote_config:
  enabled: true
  owner: aossie-org
github:
  org: aossie-org
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        cfg = load_config(str(cfg_path), offline_remote_only=True)
        assert cfg.remote_config is not None
        assert cfg.remote_config.owner == "aossie-org"
        assert cfg.github.org == "AOSSIE-Org"

    def test_prune_respects_active_inflight_sync_watermark(self, tmp_path) -> None:
        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
        # Global cursor moved to now, but an in-flight sync still holds a 3-day-old watermark
        storage.set_cursor("github", now)
        storage.set_cursor("github:inflight:sync-a", now - timedelta(days=3))

        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("inflight_key", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=2)).isoformat()),
            )

        res = storage.prune_stale_records(notification_retention_days=1, now=now)
        assert res["deleted_notifications"] == 0
        assert storage.was_notification_sent("inflight_key") is True

        # Active (recent-epoch) watermark protects keys, while abandoned (>6h) watermark is reclaimed
        active_epoch = int(now.timestamp()) - 60
        abandoned_epoch = int(now.timestamp()) - (7 * 3600)
        storage.delete_cursor("github:inflight:sync-a")
        storage.set_cursor(f"github:inflight:{abandoned_epoch}:dead", now - timedelta(days=5))
        res_reclaimed = storage.prune_stale_records(notification_retention_days=1, now=now)
        assert res_reclaimed["deleted_notifications"] == 1
        assert storage.was_notification_sent("inflight_key") is False
        assert f"github:inflight:{abandoned_epoch}:dead" not in storage.list_cursors("github:inflight:")

        # Re-insert and verify a live watermark within the 6h lease still protects
        with storage._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications_sent
                    (dedupe_key, event_type, github_user, discord_user_id, repo, target, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                ("inflight_live", "pr_merged", "alice", "111", "Gitcord", "dm", (now - timedelta(days=2)).isoformat()),
            )
        storage.set_cursor(f"github:inflight:{active_epoch}:live", now - timedelta(days=3))
        res_live = storage.prune_stale_records(notification_retention_days=1, now=now)
        assert res_live["deleted_notifications"] == 0
        assert storage.was_notification_sent("inflight_live") is True

    def test_load_config_online_fallback_rejects_mismatched_cache_source(self, tmp_path) -> None:
        from unittest.mock import patch

        from ghdcbot.config.loader import load_config
        from ghdcbot.core.errors import ConfigError

        cache_dir = tmp_path / "cached_data"
        cache_dir.mkdir()
        (cache_dir / "remote_config_cache.yaml").write_text(
            "github:\n  org: OrgA\n", encoding="utf-8"
        )
        (cache_dir / "remote_config_cache.meta.yaml").write_text(
            "source: OrgA/.github/gitcord.yaml\nsha: abc123\n", encoding="utf-8"
        )
        cfg_path = tmp_path / "bootstrap.yaml"
        cfg_path.write_text(
            f"""runtime:
  mode: dry-run
  data_dir: {cache_dir.as_posix()}
  github_adapter: github_rest
  discord_adapter: discord_api
  storage_adapter: sqlite
remote_config:
  enabled: true
  owner: OrgB
github:
  org: OrgB
  token: test-token
discord:
  guild_id: "12345"
  token: test-discord-token
""",
            encoding="utf-8",
        )
        with patch(
            "ghdcbot.config.loader.fetch_remote_config_yaml",
            side_effect=ConfigError("HTTP 503"),
        ):
            with pytest.raises(ConfigError, match="does not match"):
                load_config(str(cfg_path), offline_remote_only=False)
