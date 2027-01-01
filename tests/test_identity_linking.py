from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghdcbot.adapters.github.identity import GitHubIdentityReader, VerificationMatch
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.bot import (
    IdentityVerificationView,
    VERIFICATION_CODE_REMOVAL_NOTE,
    _identity_status_lines,
    build_identity_verification_embed,
    github_profile_settings_url,
)
from ghdcbot.config.models import (
    AssignmentConfig,
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    IdentityMapping,
    RoleMappingConfig,
    RuntimeConfig,
)
from ghdcbot.engine.identity_linking import IdentityLinkService, LinkClaim
from ghdcbot.engine.orchestrator import Orchestrator


class _GitHubIdentityAlways:
    def __init__(self, found: bool, location: str | None = None) -> None:
        self._found = found
        self._location = location

    def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:  # noqa: ARG002
        return VerificationMatch(found=self._found, location=self._location)


def test_get_identity_link_works_on_read_only_storage(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")

    ro_storage = SqliteStorage(data_dir=str(tmp_path), read_only=True)
    row = ro_storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["github_user"] == "octocat"
    assert row["verified"] == 1
    assert ro_storage.get_identity_link("d1", "missing") is None


def test_verification_code_generated_and_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("secrets.choice", lambda alphabet: "Z")
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))
    claim = svc.create_claim("d1", "octocat")

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["verification_code"] == "Z" * 10
    assert claim.verification_code == "Z" * 10
    assert row["expires_at"].endswith("+00:00")


def test_impersonation_attempt_fails_when_github_user_already_verified(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))

    claim = svc.create_claim("d1", "octocat")
    assert claim.verification_code
    storage.mark_identity_verified("d1", "octocat")

    with pytest.raises(ValueError):
        svc.create_claim("d2", "octocat")


def test_concurrent_pending_claims_for_same_github_user_are_allowed(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))

    attacker_claim = svc.create_claim("attacker", "shubham5080")
    owner_claim = svc.create_claim("owner", "shubham5080")

    assert attacker_claim.verification_code != owner_claim.verification_code
    attacker_row = storage.get_identity_link("attacker", "shubham5080")
    owner_row = storage.get_identity_link("owner", "shubham5080")
    assert attacker_row is not None
    assert owner_row is not None
    assert attacker_row["verification_code"] == attacker_claim.verification_code
    assert owner_row["verification_code"] == owner_claim.verification_code


def test_attacker_cannot_lock_out_owner_by_relinking(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))

    svc.create_claim("attacker", "shubham5080")
    svc.create_claim("attacker", "shubham5080")
    owner_claim = svc.create_claim("owner", "shubham5080")

    assert owner_claim.verification_code


def test_verifying_a_claim_removes_competing_pending_claims(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))

    svc.create_claim("attacker", "shubham5080")
    svc.create_claim("owner", "shubham5080")
    svc.create_claim("bystander", "someone-else")

    ok, _ = svc.verify_claim("owner", "shubham5080")

    assert ok is True
    owner_row = storage.get_identity_link("owner", "shubham5080")
    assert owner_row is not None
    assert owner_row["verified"] == 1
    assert storage.get_identity_link("attacker", "shubham5080") is None
    assert storage.get_identity_link("bystander", "someone-else") is not None
    with pytest.raises(ValueError, match="already verified"):
        svc.create_claim("attacker", "shubham5080")


def test_mark_identity_verified_rejects_github_user_verified_by_another(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))

    svc.create_claim("owner", "shubham5080")
    storage.mark_identity_verified("owner", "shubham5080")

    with pytest.raises(ValueError, match="already verified"):
        storage.mark_identity_verified("attacker", "shubham5080")


def test_mark_identity_verified_rejects_second_github_user_for_same_discord_user(tmp_path: Path) -> None:
    """Two pending claims by one Discord user must not both become verified."""
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))

    svc.create_claim("d1", "alice")
    svc.create_claim("d1", "alice-alt")
    svc.verify_claim("d1", "alice")

    with pytest.raises(ValueError, match="already verified for another GitHub user"):
        svc.verify_claim("d1", "alice-alt")

    assert storage.list_verified_identity_mappings() == [
        IdentityMapping(github_user="alice", discord_user_id="d1")
    ]


def test_create_claim_rejects_already_verified_same_pair(tmp_path: Path) -> None:
    """Verified (discord_user_id, github_user) must not be overwritten by create_claim."""
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))

    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")

    with pytest.raises(ValueError, match="already verified"):
        svc.create_claim("d1", "octocat")

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 1


def test_verify_marks_mapping_verified_and_clears_code(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    ok, location = svc.verify_claim("d1", "octocat")
    assert ok is True
    assert location == "bio"

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 1
    assert row["verification_code"] is None
    assert row["expires_at"] is None
    assert row["verified_at"] is not None


def test_verified_mappings_used_unverified_ignored_in_planning(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    # Unverified mapping should not be used
    storage.create_identity_claim(
        discord_user_id="d1",
        github_user="alice",
        verification_code="A" * 10,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    # Verified mapping should be used
    storage.create_identity_claim(
        discord_user_id="d2",
        github_user="bob",
        verification_code="B" * 10,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    storage.mark_identity_verified("d2", "bob")

    class _GitHubStub:
        def list_contributions(self, since):  # noqa: ANN001, ARG002
            return []

        def list_open_issues(self):
            return [{"repo": "r", "number": 1}]

        def list_open_pull_requests(self):
            return []

        def assign_issue(self, repo: str, issue_number: int, assignee: str) -> None:  # noqa: ARG002
            raise AssertionError("should not write in dry-run")

        def request_review(self, repo: str, pr_number: int, reviewer: str) -> None:  # noqa: ARG002
            raise AssertionError("should not write in dry-run")

        def close(self) -> None:
            return None

    class _DiscordStub:
        def list_member_roles(self):
            return {"d1": ["Contributor"], "d2": ["Contributor"]}

        def add_role(self, discord_user_id: str, role_name: str) -> None:  # noqa: ARG002
            raise AssertionError("should not write in dry-run")

        def remove_role(self, discord_user_id: str, role_name: str) -> None:  # noqa: ARG002
            raise AssertionError("should not write in dry-run")

        def close(self) -> None:
            return None

    config = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            log_level="INFO",
            data_dir=str(tmp_path),
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="x",
            token="t",
            api_base="https://api.github.com",
            user_fallback=False,
        ),
        discord=DiscordConfig(guild_id="1", token="t"),
        assignments=AssignmentConfig(issue_assignees=["Contributor"], review_roles=[]),
        # Config mappings should be ignored when storage has verified mappings.
        identity_mappings=[
            IdentityMapping(github_user="alice", discord_user_id="d1"),
        ],
    )

    orch = Orchestrator(
        github_reader=_GitHubStub(),
        github_writer=_GitHubStub(),
        discord_reader=_DiscordStub(),
        discord_writer=_DiscordStub(),
        storage=storage,
        config=config,
    )

    orch.run_once()

    audit_path = Path(config.runtime.data_dir) / "reports" / "audit.json"
    payload = audit_path.read_text(encoding="utf-8")
    assert "\"github_assignment_plans\"" in payload
    # Only bob (verified) should be used for assignment eligibility.
    assert "\"assignee\": \"bob\"" in payload
    assert "\"assignee\": \"alice\"" not in payload


def test_unlink_succeeds_after_cooldown(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")
    # cooldown_hours=0 so unlink is allowed immediately
    svc.unlink("d1", cooldown_hours=0)
    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["unlinked_at"] is not None

    assert len(storage.list_verified_identity_mappings()) == 0


def test_unlink_fails_if_no_verified_identity(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))
    with pytest.raises(ValueError, match="No verified identity link found"):
        svc.unlink("d1", cooldown_hours=0)


def test_unlink_fails_inside_cooldown_window(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")
    with pytest.raises(ValueError, match="Identity was verified recently"):
        svc.unlink("d1", cooldown_hours=24)
    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 1


def test_unlinked_identity_not_used_in_planning(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim("d1", "alice", "A" * 10, datetime.now(timezone.utc) + timedelta(minutes=10))
    storage.create_identity_claim("d2", "bob", "B" * 10, datetime.now(timezone.utc) + timedelta(minutes=10))
    storage.mark_identity_verified("d2", "bob")
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.unlink("d2", cooldown_hours=0)
    # After unlink, no verified mappings; engine falls back to config
    class _GitHubStub:
        def list_contributions(self, since):  # noqa: ANN001, ARG002
            return []

        def list_open_issues(self):
            return [{"repo": "r", "number": 1}]

        def list_open_pull_requests(self):
            return []

        def assign_issue(self, repo: str, issue_number: int, assignee: str) -> None:  # noqa: ARG002
            pass

        def request_review(self, repo: str, pr_number: int, reviewer: str) -> None:  # noqa: ARG002
            pass

        def close(self) -> None:
            pass

    class _DiscordStub:
        def list_member_roles(self):
            return {"d1": [], "d2": []}

        def add_role(self, discord_user_id: str, role_name: str) -> None:  # noqa: ARG002
            pass

        def remove_role(self, discord_user_id: str, role_name: str) -> None:  # noqa: ARG002
            pass

        def close(self) -> None:
            pass

    config = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            log_level="INFO",
            data_dir=str(tmp_path),
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(org="x", token="t", api_base="https://api.github.com", user_fallback=False),
        discord=DiscordConfig(guild_id="1", token="t"),
        assignments=AssignmentConfig(issue_assignees=["Contributor"], review_roles=[]),
        identity_mappings=[IdentityMapping(github_user="alice", discord_user_id="d1")],
    )
    orch = Orchestrator(
        github_reader=_GitHubStub(),
        github_writer=_GitHubStub(),
        discord_reader=_DiscordStub(),
        discord_writer=_DiscordStub(),
        storage=storage,
        config=config,
    )
    orch.run_once()
    audit_path = Path(config.runtime.data_dir) / "reports" / "audit.json"
    payload = audit_path.read_text(encoding="utf-8")
    # Bob was unlinked; only config (alice) can be used
    assert "\"assignee\": \"bob\"" not in payload


def test_audit_event_identity_unlinked_written(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")
    svc.unlink("d1", cooldown_hours=0)
    audit_path = Path(tmp_path) / "audit_events.jsonl"
    assert audit_path.exists()
    lines = [line.strip() for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    unlink_events = [line for line in lines if '"event_type":"identity_unlinked"' in line or '"event_type": "identity_unlinked"' in line]
    assert len(unlink_events) == 1
    import json
    ev = json.loads(unlink_events[0])
    assert ev.get("event_type") == "identity_unlinked"
    assert ev.get("context", {}).get("github_user") == "octocat"
    assert "unlinked_at" in ev.get("context", {})


def test_relink_works_after_unlink(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")
    svc.unlink("d1", cooldown_hours=0)
    assert len(storage.list_verified_identity_mappings()) == 0
    # Relink: create new claim and verify
    claim = svc.create_claim("d1", "octocat")
    assert claim.verification_code
    ok, location = svc.verify_claim("d1", "octocat")
    assert ok is True
    assert location == "bio"
    mappings = storage.list_verified_identity_mappings()
    assert len(mappings) == 1
    assert mappings[0].github_user == "octocat" and mappings[0].discord_user_id == "d1"
    status = storage.get_identity_status("d1")
    assert status["status"] == "verified"
    assert status["github_user"] == "octocat"


# --- Identity status (read-only) ---


def test_identity_status_not_linked_when_no_row(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    status = storage.get_identity_status("d1")
    assert status["status"] == "not_linked"
    assert status["github_user"] is None
    assert status["verified_at"] is None


def test_identity_status_verified_when_verified_row_exists(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "d1", "alice", "A" * 10, datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("d1", "alice")
    status = storage.get_identity_status("d1")
    assert status["status"] == "verified"
    assert status["github_user"] == "alice"
    assert status["verified_at"] is not None


def test_identity_status_pending_when_unverified_not_expired(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "d1", "bob", "B" * 10, datetime.now(timezone.utc) + timedelta(hours=1)
    )
    status = storage.get_identity_status("d1")
    assert status["status"] == "pending"
    assert status["github_user"] == "bob"
    assert status["verified_at"] is None


def test_identity_status_pending_when_unverified_expired(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "d1", "bob", "B" * 10, datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    status = storage.get_identity_status("d1")
    assert status["status"] == "pending"
    assert status["github_user"] == "bob"
    assert status["verified_at"] is None


def test_identity_status_not_linked_after_unlink(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")
    svc.unlink("d1", cooldown_hours=0)
    status = storage.get_identity_status("d1")
    assert status["status"] == "not_linked"
    assert status["github_user"] is None


def test_unlinked_identity_hidden_from_active_link_list(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "octocat")
    svc.verify_claim("d1", "octocat")
    svc.unlink("d1", cooldown_hours=0)

    links = storage.get_identity_links_for_discord_user("d1")

    assert links == []


def test_cli_identity_status_output_contains_correct_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
runtime:
  mode: dry-run
  log_level: INFO
  data_dir: "{tmp_path.as_posix()}"
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
github:
  org: x
  token: t
  api_base: https://api.github.com
  user_fallback: false
discord:
  guild_id: "1"
  token: t
scoring:
  period_days: 30
  weights: {{}}
role_mappings:
  - discord_role: Contributor
    min_score: 1
assignments:
  issue_assignees: []
  review_roles: []
"""
    )
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "123456", "alice", "A" * 10, datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("123456", "alice")

    from ghdcbot.cli import main
    import sys
    original_argv = sys.argv
    try:
        sys.argv = ["ghdcbot", "--config", str(config_path), "identity", "status", "--discord-user-id", "123456"]
        main()
    finally:
        sys.argv = original_argv

    out, _ = capsys.readouterr()
    assert "Discord user: 123456" in out
    assert "GitHub user: alice" in out
    assert "Status: Verified" in out
    assert "Verified at:" in out


def test_cli_identity_status_not_linked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        f"""
runtime:
  mode: dry-run
  log_level: INFO
  data_dir: "{tmp_path.as_posix()}"
  github_adapter: ghdcbot.adapters.github.rest:GitHubRestAdapter
  discord_adapter: ghdcbot.adapters.discord.api:DiscordApiAdapter
  storage_adapter: ghdcbot.adapters.storage.sqlite:SqliteStorage
github:
  org: x
  token: t
  api_base: https://api.github.com
  user_fallback: false
discord:
  guild_id: "1"
  token: t
scoring:
  period_days: 30
  weights: {{}}
role_mappings:
  - discord_role: Contributor
    min_score: 1
assignments:
  issue_assignees: []
  review_roles: []
"""
    )
    from ghdcbot.cli import main
    import sys
    original_argv = sys.argv
    try:
        sys.argv = ["ghdcbot", "--config", str(config_path), "identity", "status", "--discord-user-id", "999"]
        main()
    finally:
        sys.argv = original_argv

    out, _ = capsys.readouterr()
    assert "Discord user: 999" in out
    assert "Status: Not linked" in out
    assert "Verified at: -" in out


def test_discord_profile_supports_optional_member_lookup() -> None:
    """Discord /profile may show another member via optional contributor param."""
    import inspect
    import ghdcbot.bot as bot_mod
    from ghdcbot.bot import run_bot as run_bot_fn
    source = inspect.getsource(run_bot_fn)
    module_source = inspect.getsource(bot_mod)
    assert 'name="profile"' in source
    assert "contributor: discord.Member | None = None" in source
    assert "Social Profiles" in module_source
    assert "_format_social_profiles_line" in source


def test_discord_profile_shows_verification_status() -> None:
    """/profile folds in verification status (identity group command removed)."""
    import inspect
    import ghdcbot.bot as bot_mod
    from ghdcbot.bot import run_bot as run_bot_fn
    source = inspect.getsource(run_bot_fn)
    helper_source = inspect.getsource(bot_mod._identity_status_lines)
    assert "_identity_status_lines" in source
    assert "get_identity_status" in helper_source
    assert "**Verification:**" in helper_source
    assert 'name="identity"' not in source


# --- Stale identity expiry (soft) ---


def test_identity_status_not_stale_when_fresh(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "d1", "alice", "A" * 10, datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("d1", "alice")
    status = storage.get_identity_status("d1", max_age_days=30)
    assert status["status"] == "verified"
    assert status["is_stale"] is False


def test_identity_status_stale_when_old(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    # Create verified identity 31 days ago
    old_time = datetime.now(timezone.utc) - timedelta(days=31)
    storage.create_identity_claim(
        "d1", "alice", "A" * 10, datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("d1", "alice")
    # Manually update verified_at to be old
    with storage._connect() as conn:
        conn.execute(
            "UPDATE identity_links SET verified_at = ? WHERE discord_user_id = ? AND github_user = ?",
            (old_time.isoformat(), "d1", "alice"),
        )
    status = storage.get_identity_status("d1", max_age_days=30)
    assert status["status"] == "verified_stale"
    assert status["is_stale"] is True


def test_identity_status_not_stale_when_max_age_not_set(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    old_time = datetime.now(timezone.utc) - timedelta(days=100)
    storage.create_identity_claim(
        "d1", "alice", "A" * 10, datetime.now(timezone.utc) + timedelta(minutes=10)
    )
    storage.mark_identity_verified("d1", "alice")
    with storage._connect() as conn:
        conn.execute(
            "UPDATE identity_links SET verified_at = ? WHERE discord_user_id = ? AND github_user = ?",
            (old_time.isoformat(), "d1", "alice"),
        )
    status = storage.get_identity_status("d1", max_age_days=None)
    assert status["status"] == "verified"
    assert status["is_stale"] is False


def test_create_claim_allows_refresh_when_stale(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "alice")
    svc.verify_claim("d1", "alice")
    # Make it stale
    old_time = datetime.now(timezone.utc) - timedelta(days=31)
    with storage._connect() as conn:
        conn.execute(
            "UPDATE identity_links SET verified_at = ? WHERE discord_user_id = ? AND github_user = ?",
            (old_time.isoformat(), "d1", "alice"),
        )
    # Should allow creating new claim when stale
    claim = svc.create_claim("d1", "alice", max_age_days=30)
    assert claim.verification_code
    # Verify the new claim refreshes verified_at
    ok, location = svc.verify_claim("d1", "alice")
    assert ok is True
    row = storage.get_identity_link("d1", "alice")
    assert row is not None
    assert row["verified"] == 1
    verified_at = _parse_utc(row["verified_at"])
    # Should be recent (within last minute)
    age = (datetime.now(timezone.utc) - verified_at).total_seconds()
    assert age < 60


def _stale_link_with_refresh_claim(tmp_path: Path) -> tuple[SqliteStorage, str]:
    """Link d1 to alice, age the link by 31 days, then start a refresh with /link."""
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "alice")
    svc.verify_claim("d1", "alice")
    old_time = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    with storage._connect() as conn:
        conn.execute("UPDATE identity_links SET verified_at = ?", (old_time,))
    svc.create_claim("d1", "alice", max_age_days=30)
    return storage, old_time


def _assert_still_linked_and_stale(storage: SqliteStorage, old_time: str) -> None:
    mappings = storage.list_verified_identity_mappings()
    assert [(m.discord_user_id, m.github_user) for m in mappings] == [("d1", "alice")]
    status = storage.get_identity_status("d1", max_age_days=30)
    assert status["status"] == "verified_stale"
    assert status["verified_at"] == old_time


def test_stale_link_stays_verified_until_refresh_is_confirmed(tmp_path: Path) -> None:
    storage, old_time = _stale_link_with_refresh_claim(tmp_path)
    _assert_still_linked_and_stale(storage, old_time)

    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    assert svc.verify_claim("d1", "alice") == (True, "bio")
    assert storage.get_identity_status("d1", max_age_days=30)["status"] == "verified"
    assert svc.verify_claim("d1", "alice") == (True, "already-verified")


def test_unfinished_refresh_keeps_the_stale_link(tmp_path: Path) -> None:
    storage, old_time = _stale_link_with_refresh_claim(tmp_path)

    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))
    assert svc.verify_claim("d1", "alice") == (False, None)
    _assert_still_linked_and_stale(storage, old_time)

    expired = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with storage._connect() as conn:
        conn.execute("UPDATE identity_links SET expires_at = ?", (expired,))
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    assert svc.verify_claim("d1", "alice") == (False, "expired")
    _assert_still_linked_and_stale(storage, old_time)


def test_unlink_discards_a_pending_refresh_code(tmp_path: Path) -> None:
    storage, _ = _stale_link_with_refresh_claim(tmp_path)
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))

    svc.unlink("d1")

    with pytest.raises(ValueError, match="missing verification_code"):
        svc.verify_claim("d1", "alice")
    assert storage.list_verified_identity_mappings() == []


def test_link_cannot_change_the_row_while_unlink_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from contextlib import contextmanager

    storage, _ = _stale_link_with_refresh_claim(tmp_path)
    original_connect = storage._connect
    attempts: list[str] = []

    class _LinkAfterLookup:
        """Act like a /link with other username casing, right after /unlink reads the row."""

        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def execute(self, sql: str, *args):
            result = self._conn.execute(sql, *args)
            if "SELECT discord_user_id, github_user, verified_at" in sql:
                other = sqlite3.connect(storage._db_path, timeout=0)
                try:
                    with other:
                        other.execute("UPDATE identity_links SET github_user = 'Alice'")
                    attempts.append("changed")
                except sqlite3.OperationalError:
                    attempts.append("blocked")
                finally:
                    other.close()
            return result

    @contextmanager
    def _connect():
        with original_connect() as conn:
            yield _LinkAfterLookup(conn)

    with monkeypatch.context() as patched:
        patched.setattr(storage, "_connect", _connect)
        patched.setattr(storage, "init_schema", lambda: None)
        assert storage.unlink_identity("d1", cooldown_hours=0) is not None

    assert attempts == ["blocked"]
    assert storage.list_verified_identity_mappings() == []


@pytest.mark.parametrize("command", ["unlink", "link"])
def test_refresh_does_not_override_a_command_run_during_the_lookup(tmp_path: Path, command: str) -> None:
    storage, old_time = _stale_link_with_refresh_claim(tmp_path)

    class _CommandDuringLookup:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:  # noqa: ARG002
            if command == "unlink":
                svc.unlink("d1")
            else:
                svc.create_claim("d1", "alice", max_age_days=30)
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_CommandDuringLookup())

    with pytest.raises(ValueError, match="changed or was replaced"):
        svc.verify_claim("d1", "alice")

    if command == "unlink":
        assert storage.list_verified_identity_mappings() == []
    else:
        _assert_still_linked_and_stale(storage, old_time)


def test_refresh_code_that_expires_during_the_lookup_keeps_the_stale_link(tmp_path: Path) -> None:
    storage, old_time = _stale_link_with_refresh_claim(tmp_path)

    class _ExpiresDuringLookup:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:  # noqa: ARG002
            expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            with storage._connect() as conn:
                conn.execute("UPDATE identity_links SET expires_at = ?", (expired,))
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_ExpiresDuringLookup())

    assert svc.verify_claim("d1", "alice") == (False, "expired")
    _assert_still_linked_and_stale(storage, old_time)


def test_second_verify_during_the_same_refresh_also_succeeds(tmp_path: Path) -> None:
    storage, _ = _stale_link_with_refresh_claim(tmp_path)
    other = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))

    class _VerifiedDuringLookup:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:  # noqa: ARG002
            assert other.verify_claim("d1", "alice") == (True, "bio")
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_VerifiedDuringLookup())

    assert svc.verify_claim("d1", "alice") == (True, "bio")
    assert storage.get_identity_status("d1", max_age_days=30)["status"] == "verified"


def test_stale_warning_points_to_link(tmp_path: Path) -> None:
    storage, _ = _stale_link_with_refresh_claim(tmp_path)
    config = SimpleNamespace(identity=SimpleNamespace(verified_max_age_days=30))

    warning = _identity_status_lines(storage, config, "d1", viewing_self=True)[-1]

    assert "Use `/link` to refresh" in warning


def test_create_claim_rejects_refresh_when_not_stale(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    svc.create_claim("d1", "alice")
    svc.verify_claim("d1", "alice")
    # Should reject creating new claim when not stale
    with pytest.raises(ValueError, match="already verified"):
        svc.create_claim("d1", "alice", max_age_days=30)


class _FakeInteractionResponse:
    def __init__(self) -> None:
        self.edits: list[dict] = []
        self.messages: list[dict] = []
        self.deferred = False
        self._done = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self) -> None:
        self.deferred = True
        self._done = True

    async def edit_message(self, **kwargs) -> None:  # noqa: ANN003
        self.edits.append(kwargs)
        self._done = True

    async def send_message(self, content: str, *, ephemeral: bool = False) -> None:
        self.messages.append({"content": content, "ephemeral": ephemeral})
        self._done = True


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send(self, content: str, *, ephemeral: bool = False) -> None:
        self.messages.append({"content": content, "ephemeral": ephemeral})


class _FakeButtonInteraction:
    def __init__(self, discord_user_id: str) -> None:
        self.user = SimpleNamespace(id=discord_user_id)
        self.response = _FakeInteractionResponse()
        self.followup = _FakeFollowup()
        self.original_edits: list[dict] = []

    async def edit_original_response(self, **kwargs) -> None:  # noqa: ANN003
        self.original_edits.append(kwargs)


def _view_children_disabled(view: IdentityVerificationView) -> bool:
    return all(bool(getattr(item, "disabled", False)) for item in view.children)


def test_github_profile_settings_url_from_api_base() -> None:
    assert (
        github_profile_settings_url("https://api.github.com")
        == "https://github.com/settings/profile"
    )
    assert (
        github_profile_settings_url("https://ghes.example.com/api/v3")
        == "https://ghes.example.com/settings/profile"
    )


def test_identity_verification_embed_includes_github_profile_settings_link(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    claim = svc.create_claim("d1", "octocat")
    profile_settings_url = github_profile_settings_url("https://api.github.com")

    embed = build_identity_verification_embed(claim, profile_settings_url=profile_settings_url)
    description = embed.to_dict()["description"]

    assert profile_settings_url in description
    assert "Copy the verification code below" in description
    assert "Paste the code into your GitHub bio" in description


def test_identity_verification_view_includes_github_profile_button() -> None:
    profile_settings_url = github_profile_settings_url("https://api.github.com")
    view = IdentityVerificationView(
        service=SimpleNamespace(),
        storage=SimpleNamespace(),
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=profile_settings_url,
    )
    link_buttons = [
        item
        for item in view.children
        if getattr(item, "label", None) == "Open GitHub Profile"
        and getattr(item, "url", None) == profile_settings_url
    ]
    assert len(link_buttons) == 1


def test_identity_verify_button_marks_claim_verified(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))
    claim = svc.create_claim("d1", "octocat")
    profile_settings_url = github_profile_settings_url("https://api.github.com")
    embed = build_identity_verification_embed(claim, profile_settings_url=profile_settings_url)
    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=profile_settings_url,
    )
    interaction = _FakeButtonInteraction("d1")

    asyncio.run(view.verify_identity(interaction))

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 1
    assert row["verification_code"] is None
    assert interaction.response.deferred is True
    assert _view_children_disabled(view)
    assert interaction.original_edits[-1]["content"] == (
        "✅ Successfully verified GitHub account\n\n"
        "GitHub: octocat\n\n"
        f"Status: Verified\n\n"
        f"{VERIFICATION_CODE_REMOVAL_NOTE}"
    )
    assert interaction.original_edits[-1]["embed"] is None
    assert interaction.original_edits[-1]["view"] is view
    assert embed.to_dict()["fields"][0]["value"] == "octocat"
    assert _view_children_disabled(view)


def test_identity_verify_button_reports_expired_claim(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(
        storage=storage,
        github_identity=_GitHubIdentityAlways(True, "bio"),
        ttl_minutes=-1,
    )
    svc.create_claim("d1", "octocat")
    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=github_profile_settings_url("https://api.github.com"),
    )
    interaction = _FakeButtonInteraction("d1")

    asyncio.run(view.verify_identity(interaction))

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert interaction.response.deferred is True
    assert interaction.original_edits[-1]["content"] == (
        "❌ Verification expired.\n\n"
        "Run /link again to generate a new verification code."
    )
    assert _view_children_disabled(view)


def test_identity_verify_button_reports_code_not_found(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(False))
    svc.create_claim("d1", "octocat")
    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=github_profile_settings_url("https://api.github.com"),
    )
    interaction = _FakeButtonInteraction("d1")

    asyncio.run(view.verify_identity(interaction))

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert interaction.response.deferred is True
    assert interaction.followup.messages[0]["content"] == (
        "❌ Verification code not found.\n\n"
        "Please ensure the code is present in your GitHub bio or public gist and try again."
    )
    assert interaction.followup.messages[0]["ephemeral"] is True
    assert not _view_children_disabled(view)


def test_identity_verify_button_defers_before_slow_github_check(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    class _SlowGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str):  # noqa: ARG002
            import time

            time.sleep(0.05)
            from ghdcbot.adapters.github.identity import VerificationMatch

            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_SlowGitHubIdentity())
    svc.create_claim("d1", "octocat")
    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=github_profile_settings_url("https://api.github.com"),
    )
    interaction = _FakeButtonInteraction("d1")

    asyncio.run(view.verify_identity(interaction))

    assert interaction.response.deferred is True
    assert interaction.original_edits
    assert "Successfully verified" in interaction.original_edits[-1]["content"]


def test_identity_verify_cancel_button_disables_view() -> None:
    svc = SimpleNamespace()
    storage = SimpleNamespace()
    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=github_profile_settings_url("https://api.github.com"),
    )
    interaction = _FakeButtonInteraction("d1")

    asyncio.run(view.cancel_verification(interaction))

    assert interaction.response.edits[0]["content"] == "Verification cancelled."
    assert interaction.response.edits[0]["embed"] is None
    assert interaction.response.edits[0]["view"] is view
    assert _view_children_disabled(view)


def _parse_utc(value: str) -> datetime:
    """Helper to parse UTC timestamp."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class _RecordingGitHubIdentity:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
        self.calls.append(github_user)
        return VerificationMatch(found=True, location="bio")


@pytest.mark.parametrize(
    "github_user",
    [
        "victim/../attacker",
        "../orgs/AOSSIE-Org",
        "victim?x=1",
        "victim#frag",
        "victim.attacker",
        "victim attacker",
        "victim_attacker",
        "",
        "@",
        "a" * 40,
    ],
)
def test_create_claim_rejects_invalid_github_login(tmp_path: Path, github_user: str) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_GitHubIdentityAlways(True, "bio"))

    with pytest.raises(ValueError, match="Invalid GitHub username"):
        svc.create_claim("d1", github_user)
    assert storage.get_identity_status("d1")["status"] == "not_linked"


def test_verify_claim_rejects_path_traversal_before_github_lookup(tmp_path: Path) -> None:
    """A legacy row for victim/../attacker must not be verified via /users/attacker."""
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    github = _RecordingGitHubIdentity()
    svc = IdentityLinkService(storage=storage, github_identity=github)
    storage.create_identity_claim(
        discord_user_id="d1",
        github_user="victim/../attacker",
        verification_code="A" * 10,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )

    with pytest.raises(ValueError, match="Invalid GitHub username"):
        svc.verify_claim("d1", "victim/../attacker")
    assert github.calls == []


@pytest.mark.parametrize(
    "github_user",
    ["octocat", "a", "a" * 39, "my-user-1", "-old-", "old--name", "MixedCase"],
)
def test_valid_github_logins_are_accepted(tmp_path: Path, github_user: str) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_RecordingGitHubIdentity())

    claim = svc.create_claim("d1", github_user)
    assert claim.github_user == github_user
    assert svc.verify_claim("d1", github_user) == (True, "bio")


def test_leading_at_and_whitespace_are_stripped(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    github = _RecordingGitHubIdentity()
    svc = IdentityLinkService(storage=storage, github_identity=github)

    claim = svc.create_claim("d1", "  @octocat ")
    assert claim.github_user == "octocat"
    assert storage.get_identity_link("d1", "octocat") is not None
    assert storage.get_identity_link("d1", "@octocat") is not None
    assert svc.verify_claim("d1", "@octocat") == (True, "bio")
    assert github.calls == ["octocat"]


def test_identity_verification_view_verifies_leading_at_claim(tmp_path: Path) -> None:
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from ghdcbot.bot import IdentityVerificationView

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_RecordingGitHubIdentity())
    claim = svc.create_claim("12345", "@octocat")
    assert claim.github_user == "octocat"

    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="12345",
        github_user=claim.github_user,
        profile_settings_url="https://github.com/settings/profile",
    )

    interaction = MagicMock()
    interaction.user.id = 12345
    interaction.response.defer = AsyncMock()
    interaction.response.is_done.return_value = True
    interaction.edit_original_response = AsyncMock()

    asyncio.run(view.verify_identity(interaction))

    assert storage.get_identity_status("12345")["status"] == "verified"
    last_content = interaction.edit_original_response.call_args_list[-1].kwargs["content"]
    assert "Successfully verified" in last_content


def test_creating_or_verifying_claim_preserves_other_users_unlinked_history(
    tmp_path: Path,
) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    expires = datetime.now(UTC) + timedelta(minutes=10)

    # 1. Discord user 111 links, verifies, and then unlinks octocat.
    storage.create_identity_claim("111", "octocat", "CODE111111", expires)
    storage.mark_identity_verified("111", "octocat")
    unlink_info = storage.unlink_identity("111", cooldown_hours=0)
    assert unlink_info is not None

    original_row = storage.get_identity_link("111", "octocat")
    assert original_row is not None
    assert original_row["verified"] == 0
    assert original_row["unlinked_at"] is not None
    original_unlinked_at = original_row["unlinked_at"]

    def _assert_unlinked_row_preserved() -> None:
        row = storage.get_identity_link("111", "octocat")
        assert row is not None
        assert row["verified"] == 0
        assert row["unlinked_at"] == original_unlinked_at

    # 2. Discord user 222 creates a new claim for octocat; user 111's row must remain.
    storage.create_identity_claim("222", "octocat", "CODE222222", expires)
    _assert_unlinked_row_preserved()

    # 3. Discord user 222 verifies their claim; user 111's unlinked row must still remain.
    storage.mark_identity_verified("222", "octocat")
    _assert_unlinked_row_preserved()


def test_unlinked_row_with_past_expires_at_survives_cleanup(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    past_expires = datetime.now(timezone.utc) - timedelta(hours=1)
    future_expires = datetime.now(timezone.utc) + timedelta(minutes=10)

    # Create and verify user 111, then unlink and ensure row has a past expires_at.
    storage.create_identity_claim("111", "octocat", "CODE111111", future_expires)
    storage.mark_identity_verified("111", "octocat")
    unlink_info = storage.unlink_identity("111", cooldown_hours=0)
    assert unlink_info is not None

    with storage._connect() as conn:
        conn.execute(
            """
            UPDATE identity_links
            SET expires_at = ?
            WHERE discord_user_id = ? AND github_user_normalized = ?
            """,
            (past_expires.isoformat(), "111", "octocat"),
        )

    original_row = storage.get_identity_link("111", "octocat")
    assert original_row is not None
    assert original_row["unlinked_at"] is not None

    # Creating a new claim for octocat triggers expired-pending cleanup;
    # the unlinked row with past expires_at must survive.
    storage.create_identity_claim("222", "octocat", "CODE222222", future_expires)

    surviving_row = storage.get_identity_link("111", "octocat")
    assert surviving_row is not None
    assert surviving_row["verified"] == 0
    assert surviving_row["unlinked_at"] == original_row["unlinked_at"]
    assert surviving_row["expires_at"] == past_expires.isoformat()


def _read_audit_events(data_dir: Path) -> list[dict]:
    import json

    audit_path = data_dir / "audit_events.jsonl"
    if not audit_path.exists():
        return []
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line]


@pytest.mark.parametrize(
    ("status_code", "headers", "body", "expected_reason"),
    [
        (404, {}, {"message": "Not Found"}, "user-not-found"),
        (429, {}, {"message": "Too Many Requests"}, "rate-limited"),
        (403, {"X-RateLimit-Remaining": "0"}, {"message": "API rate limit"}, "rate-limited"),
        (403, {"X-RateLimit-Remaining": "9", "Retry-After": "60"}, {}, "rate-limited"),
        (403, {"X-RateLimit-Remaining": "9"}, {"message": "Forbidden"}, "unavailable"),
        (403, {}, {"message": "Forbidden"}, "unavailable"),
        (503, {}, {"message": "Service Unavailable"}, "unavailable"),
    ],
)
def test_verify_claim_distinguishes_github_http_failures(
    tmp_path: Path, status_code: int, headers: dict[str, str], body: dict, expected_reason: str
) -> None:
    import httpx

    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        return httpx.Response(status_code, headers=headers, json=body)

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        svc.create_claim("d1", "octocat")
        ok, reason = svc.verify_claim("d1", "octocat")

    assert (ok, reason) == (False, expected_reason)
    expected_paths = (
        ["/users/octocat"] if status_code == 404 else ["/users/octocat", "/users/octocat/gists"]
    )
    assert requested_paths == expected_paths
    events = _read_audit_events(tmp_path)
    assert all(e["event_type"] != "identity_verification_not_found" for e in events)
    failed = [e for e in events if e["event_type"] == "identity_verification_failed"]
    assert len(failed) == 1
    assert failed[0]["context"] == {"github_user": "octocat", "reason": expected_reason}


def test_verify_claim_distinguishes_network_error_from_code_not_found(tmp_path: Path) -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        svc.create_claim("d1", "octocat")
        assert svc.verify_claim("d1", "octocat") == (False, "unavailable")

    events = _read_audit_events(tmp_path)
    assert all(e["event_type"] != "identity_verification_not_found" for e in events)
    failed = [e for e in events if e["event_type"] == "identity_verification_failed"]
    assert len(failed) == 1 and failed[0]["context"]["reason"] == "unavailable"


def test_verify_claim_succeeds_from_gist_when_profile_lookup_fails(tmp_path: Path) -> None:
    import httpx

    requested_paths: list[str] = []
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    claim = IdentityLinkService(storage=storage, github_identity=None).create_claim("d1", "octocat")

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/users/octocat":
            return httpx.Response(503, json={"message": "Service Unavailable"})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(
                200, json=[{"id": "g1", "description": f"verify {claim.verification_code}"}]
            )
        raise AssertionError(f"unexpected request {request.url}")

    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        assert svc.verify_claim("d1", "octocat") == (True, "gist:g1:description")

    assert requested_paths == ["/users/octocat", "/users/octocat/gists"]
    assert storage.get_identity_status("d1")["status"] == "verified"


def test_verify_claim_reports_unavailable_when_profile_fails_and_gists_have_no_match(
    tmp_path: Path,
) -> None:
    import httpx

    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/users/octocat":
            return httpx.Response(503, json={"message": "Service Unavailable"})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected request {request.url}")

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        svc.create_claim("d1", "octocat")
        assert svc.verify_claim("d1", "octocat") == (False, "unavailable")

    assert requested_paths == ["/users/octocat", "/users/octocat/gists"]
    events = _read_audit_events(tmp_path)
    assert all(e["event_type"] != "identity_verification_not_found" for e in events)
    failed = [e for e in events if e["event_type"] == "identity_verification_failed"]
    assert len(failed) == 1 and failed[0]["context"]["reason"] == "unavailable"


def test_verify_claim_reports_code_not_found_only_after_200_checks(tmp_path: Path) -> None:
    import httpx

    raw_url = "https://gist.githubusercontent.com/raw/note.txt"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": "hello world"})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": "g1", "description": "notes"}])
        if request.url.path == "/gists/g1":
            return httpx.Response(200, json={"files": {"note.txt": {"raw_url": raw_url}}})
        if request.url.host == "gist.githubusercontent.com":
            return httpx.Response(200, text="nothing to see here")
        raise AssertionError(f"unexpected request {request.url}")

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        svc.create_claim("d1", "octocat")
        assert svc.verify_claim("d1", "octocat") == (False, None)

    events = _read_audit_events(tmp_path)
    assert any(e["event_type"] == "identity_verification_not_found" for e in events)
    assert all(e["event_type"] != "identity_verification_failed" for e in events)


def test_verify_claim_surfaces_gist_api_failure_and_recovers_if_later_gist_matches(
    tmp_path: Path,
) -> None:
    import httpx

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    def failing_gists(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": None})
        return httpx.Response(429, json={"message": "Too Many Requests"})

    with GitHubIdentityReader("t", transport=httpx.MockTransport(failing_gists)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        claim = svc.create_claim("d1", "octocat")
        assert svc.verify_claim("d1", "octocat") == (False, "rate-limited")

    def later_gist_matches(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            gists = [
                {"id": "g1", "description": "other"},
                {"id": "g2", "description": f"verify {claim.verification_code}"},
            ]
            return httpx.Response(200, json=gists)
        return httpx.Response(429, json={"message": "Too Many Requests"})

    with GitHubIdentityReader("t", transport=httpx.MockTransport(later_gist_matches)) as reader:
        svc = IdentityLinkService(storage=storage, github_identity=reader)
        assert svc.verify_claim("d1", "octocat") == (True, "gist:g2:description")

    def gist_detail_rate_limited(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": "g1", "description": "other"}])
        return httpx.Response(429, json={"message": "Too Many Requests"})

    with GitHubIdentityReader("t", transport=httpx.MockTransport(gist_detail_rate_limited)) as rdr:
        assert rdr.search_verification_code("octocat", claim.verification_code) == (
            VerificationMatch(found=False, error="rate-limited")
        )


def test_raw_file_rate_limit_does_not_hide_later_matching_file() -> None:
    import httpx

    first_url = "https://gist.githubusercontent.com/raw/first.txt"
    second_url = "https://gist.githubusercontent.com/raw/second.txt"
    code = "ABCDE12345"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": "g1", "description": "notes"}])
        if request.url.path == "/gists/g1":
            return httpx.Response(
                200,
                json={
                    "files": {
                        "first.txt": {"raw_url": first_url},
                        "second.txt": {"raw_url": second_url},
                    }
                },
            )
        if str(request.url) == first_url:
            return httpx.Response(429, json={"message": "Too Many Requests"})
        if str(request.url) == second_url:
            return httpx.Response(200, text=f"code {code}")
        raise AssertionError(f"unexpected request {request.url}")

    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as rdr:
        assert rdr.search_verification_code("octocat", code) == VerificationMatch(
            found=True, location="gist:g1:second.txt"
        )


def test_gist_detail_rate_limit_does_not_hide_later_matching_gist() -> None:
    import httpx

    second_url = "https://gist.githubusercontent.com/raw/ok.txt"
    code = "ABCDE12345"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(
                200,
                json=[{"id": "g1", "description": "one"}, {"id": "g2", "description": "two"}],
            )
        if request.url.path == "/gists/g1":
            return httpx.Response(429, json={"message": "Too Many Requests"})
        if request.url.path == "/gists/g2":
            return httpx.Response(200, json={"files": {"ok.txt": {"raw_url": second_url}}})
        if str(request.url) == second_url:
            return httpx.Response(200, text=f"code {code}")
        raise AssertionError(f"unexpected request {request.url}")

    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as rdr:
        assert rdr.search_verification_code("octocat", code) == VerificationMatch(
            found=True, location="gist:g2:ok.txt"
        )


@pytest.mark.parametrize(
    ("gist_payload", "expected_error"),
    [
        ({"files": "bad"}, "unavailable"),
        ({"files": None}, "unavailable"),
        ({"files": {"note.txt": "bad"}}, "unavailable"),
        ({"files": {"note.txt": {}}}, "unavailable"),
        ({"files": {}}, None),
    ],
)
def test_malformed_gist_files_report_unavailable(
    gist_payload: dict, expected_error: str | None
) -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/users/octocat":
            return httpx.Response(200, json={"bio": ""})
        if request.url.path == "/users/octocat/gists":
            return httpx.Response(200, json=[{"id": "g1", "description": "notes"}])
        if request.url.path == "/gists/g1":
            return httpx.Response(200, json=gist_payload)
        raise AssertionError(f"unexpected request {request.url}")

    with GitHubIdentityReader("t", transport=httpx.MockTransport(handler)) as rdr:
        assert rdr.search_verification_code("octocat", "ABCDE12345") == VerificationMatch(
            found=False, error=expected_error
        )


@pytest.mark.parametrize(
    ("error", "expected_snippet"),
    [
        ("user-not-found", "was not found"),
        ("rate-limited", "rate-limiting"),
        ("unavailable", "Could not reach GitHub"),
    ],
)
def test_identity_verify_button_reports_github_lookup_errors(
    tmp_path: Path, error: str, expected_snippet: str
) -> None:
    class _FailingIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            return VerificationMatch(found=False, error=error)

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    svc = IdentityLinkService(storage=storage, github_identity=_FailingIdentity())
    svc.create_claim("d1", "octocat")
    view = IdentityVerificationView(
        service=svc,
        storage=storage,
        discord_user_id="d1",
        github_user="octocat",
        profile_settings_url=github_profile_settings_url("https://api.github.com"),
    )
    interaction = _FakeButtonInteraction("d1")
    asyncio.run(view.verify_identity(interaction))

    assert interaction.followup.messages[0]["ephemeral"] is True
    assert expected_snippet in interaction.followup.messages[0]["content"]
    assert "Verification code not found" not in interaction.followup.messages[0]["content"]
    assert not _view_children_disabled(view)


@pytest.mark.parametrize(
    ("verify_result", "expected_snippet"),
    [
        ((False, "user-not-found"), "GitHub user **octocat** was not found"),
        ((False, "rate-limited"), "rate-limiting verification requests"),
        ((False, "unavailable"), "Could not reach GitHub"),
        ((False, None), "Code not found yet"),
    ],
)
def test_verify_link_slash_command_messages_for_failure_modes(
    tmp_path: Path, verify_result: tuple[bool, str | None], expected_snippet: str
) -> None:
    from unittest.mock import AsyncMock, MagicMock, patch

    import discord

    from ghdcbot.bot import run_bot

    config = BotConfig.model_validate({
        "runtime": {"mode": "dry-run", "log_level": "INFO", "data_dir": str(tmp_path),
                    "github_adapter": "a:b", "discord_adapter": "a:b", "storage_adapter": "a:b"},
        "github": {"org": "x", "token": "t", "api_base": "https://api.github.com"},
        "discord": {"guild_id": "123", "token": "t"},
        "assignments": {"issue_assignees": [], "review_roles": []},
    })
    trees: list[discord.app_commands.CommandTree] = []
    original_init = discord.app_commands.CommandTree.__init__

    def capture_tree(tree_self, client) -> None:
        trees.append(tree_self)
        original_init(tree_self, client)

    service = MagicMock()
    service.verify_claim.return_value = verify_result
    with (
        patch("ghdcbot.bot.load_config", return_value=config),
        patch("ghdcbot.bot.resolve_github_token", return_value="t"),
        patch("ghdcbot.bot.build_adapter", return_value=MagicMock()),
        patch("ghdcbot.bot.GitHubIdentityReader"),
        patch("ghdcbot.bot.IdentityLinkService", return_value=service),
        patch("ghdcbot.bot.SocialProfileService"),
        patch("discord.app_commands.CommandTree.__init__", capture_tree),
        patch("discord.Client.run", side_effect=SystemExit(0)),
        pytest.raises(SystemExit),
    ):
        run_bot("dummy.yaml")

    cmd = {c.name: c for c in trees[0].get_commands(guild=discord.Object(id=123))}["verify-link"]
    interaction = MagicMock(user=SimpleNamespace(id=42))
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    asyncio.run(cmd.callback(interaction, "@octocat"))

    assert expected_snippet in interaction.followup.send.call_args.args[0]
    assert interaction.followup.send.call_args.kwargs.get("ephemeral") is True


@pytest.mark.parametrize(
    ("verify_result", "expected_snippet"),
    [
        ((False, "expired"), "Verification code expired"),
        ((False, "user-not-found"), "GitHub user 'octocat' not found"),
        ((False, "rate-limited"), "rate-limiting requests"),
        ((False, "unavailable"), "API or network error"),
        ((False, None), "Not verified yet"),
    ],
)
def test_cli_verify_link_messages_for_failure_modes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    verify_result: tuple[bool, str | None], expected_snippet: str,
) -> None:
    import sys
    from unittest.mock import MagicMock, patch

    from ghdcbot import cli as cli_mod

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("runtime: {}\n", encoding="utf-8")
    service = MagicMock(verify_claim=MagicMock(return_value=verify_result))
    monkeypatch.setattr(
        sys, "argv",
        ["ghdcbot", "--config", str(cfg_path), "verify-link", "--discord-user-id", "1", "@octocat"],
    )
    fake_cfg = SimpleNamespace(runtime=SimpleNamespace(log_level="INFO"))
    runtime = (service, MagicMock(), MagicMock())
    with (
        patch.object(cli_mod, "load_config", return_value=fake_cfg),
        patch.object(cli_mod, "_build_identity_service", return_value=runtime),
    ):
        with pytest.raises(SystemExit) as exc:
            cli_mod.main()
    assert exc.value.code == 1
    assert expected_snippet in capsys.readouterr().out


def test_cli_verify_link_handles_replaced_pending_claim_gracefully(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from unittest.mock import MagicMock, patch

    from ghdcbot import cli as cli_mod

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("runtime: {}\n", encoding="utf-8")
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()

    class _ReplacingGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            assert github_user == "octocat"
            assert code == initial_claim.verification_code
            svc.create_claim("1", "octocat")
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_ReplacingGitHubIdentity())
    initial_claim = svc.create_claim("1", "octocat")

    monkeypatch.setattr(
        sys,
        "argv",
        ["ghdcbot", "--config", str(cfg_path), "verify-link", "--discord-user-id", "1", "@octocat"],
    )
    fake_cfg = SimpleNamespace(runtime=SimpleNamespace(log_level="INFO"))
    runtime = (svc, MagicMock(), MagicMock())
    with (
        patch.object(cli_mod, "load_config", return_value=fake_cfg),
        patch.object(cli_mod, "configure_logging"),
        patch.object(cli_mod, "_build_identity_service", return_value=runtime),
        pytest.raises(SystemExit) as exc_info,
    ):
        cli_mod.main()

    assert exc_info.value.code == 1
    out = capsys.readouterr().out
    assert "Verification failed:" in out
    assert "replaced" in out
    assert "Unhandled error" not in caplog.text


def test_cli_verify_link_preserves_unhandled_behavior_for_unrelated_value_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys
    from unittest.mock import MagicMock, patch

    from ghdcbot import cli as cli_mod

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("runtime: {}\n", encoding="utf-8")
    service = MagicMock(verify_claim=MagicMock(side_effect=ValueError("unrelated failure")))
    monkeypatch.setattr(
        sys,
        "argv",
        ["ghdcbot", "--config", str(cfg_path), "verify-link", "--discord-user-id", "1", "@octocat"],
    )
    fake_cfg = SimpleNamespace(runtime=SimpleNamespace(log_level="INFO"))
    runtime = (service, MagicMock(), MagicMock())
    with (
        patch.object(cli_mod, "load_config", return_value=fake_cfg),
        patch.object(cli_mod, "configure_logging"),
        patch.object(cli_mod, "_build_identity_service", return_value=runtime),
        pytest.raises(SystemExit) as exc_info,
    ):
        cli_mod.main()

    assert exc_info.value.code == 1
    assert "Verification failed:" not in capsys.readouterr().out
    assert "Unhandled error" in caplog.text


def test_verify_claim_rejects_replaced_pending_claim_during_github_lookup(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    replaced: dict[str, object] = {}
    replaced: dict[str, LinkClaim] = {}

    class _ReplacingGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            assert github_user == "octocat"
            assert code == initial_claim.verification_code
            replaced["claim"] = svc.create_claim("d1", "octocat")
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_ReplacingGitHubIdentity())
    initial_claim = svc.create_claim("d1", "octocat")
    competing_claim = svc.create_claim("d2", "octocat")

    with pytest.raises(ValueError, match="replaced"):
        svc.verify_claim("d1", "octocat")

    replacement_claim = replaced["claim"]
    assert replacement_claim.verification_code != initial_claim.verification_code
    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["verified_at"] is None
    assert row["verification_code"] == replacement_claim.verification_code
    assert row["expires_at"] == replacement_claim.expires_at.isoformat()

    competing_row = storage.get_identity_link("d2", "octocat")
    assert competing_row is not None
    assert competing_row["verification_code"] == competing_claim.verification_code
    assert competing_row["verified"] == 0
    assert storage.list_verified_identity_mappings() == []


def test_verify_claim_concurrent_replacement_race_with_barrier(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    lookup_started = threading.Event()
    replacement_done = threading.Event()
    seen_codes: list[str] = []
    errors: list[BaseException] = []

    class _BlockingGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            assert github_user == "octocat"
            seen_codes.append(code)
            lookup_started.set()
            assert replacement_done.wait(timeout=5.0)
            return VerificationMatch(found=True, location="gist")

    svc = IdentityLinkService(storage=storage, github_identity=_BlockingGitHubIdentity())
    original_claim = svc.create_claim("d1", "octocat")

    def _run_verify() -> None:
        try:
            svc.verify_claim("d1", "octocat")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=_run_verify)
    worker.start()
    assert lookup_started.wait(timeout=5.0)
    replacement_claim = svc.create_claim("d1", "octocat")
    replacement_done.set()
    worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert seen_codes == [original_claim.verification_code]
    assert len(errors) == 1
    assert isinstance(errors[0], ValueError)

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["verification_code"] == replacement_claim.verification_code


def test_mark_identity_verified_with_wrong_expected_code_does_not_approve_claim(
    tmp_path: Path,
) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    expires = datetime.now(UTC) + timedelta(minutes=10)
    storage.create_identity_claim("d1", "octocat", "NEWCODE123", expires)

    with pytest.raises(ValueError, match="replaced"):
        storage.mark_identity_verified(
            "d1",
            "octocat",
            expected_verification_code="OLDCODE999",
        )

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["verification_code"] == "NEWCODE123"


def test_verify_claim_succeeds_for_replacement_claim_with_new_code(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    codes_checked: list[str] = []

    class _DynamicGitHubIdentity:
        def __init__(self) -> None:
            self.active_code: str | None = None

        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            assert github_user == "octocat"
            codes_checked.append(code)
            return VerificationMatch(found=(code == self.active_code), location="bio")

    gh = _DynamicGitHubIdentity()
    svc = IdentityLinkService(storage=storage, github_identity=gh)
    first_claim = svc.create_claim("d1", "octocat")
    gh.active_code = first_claim.verification_code
    replacement_claim = svc.create_claim("d1", "octocat")

    ok, location = svc.verify_claim("d1", "octocat")
    assert (ok, location) == (False, None)
    assert codes_checked == [replacement_claim.verification_code]

    gh.active_code = replacement_claim.verification_code
    ok, location = svc.verify_claim("d1", "octocat")
    assert (ok, location) == (True, "bio")

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 1
    assert row["verification_code"] is None


def test_verify_claim_returns_expired_when_claim_expires_during_github_lookup(
    tmp_path: Path,
) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    past_expires = datetime.now(UTC) - timedelta(seconds=1)

    class _ExpiringGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            assert github_user == "octocat"
            assert code == claim.verification_code
            with storage._connect() as conn:
                conn.execute(
                    """
                    UPDATE identity_links
                    SET expires_at = ?
                    WHERE discord_user_id = ? AND github_user_normalized = ?
                    """,
                    (past_expires.isoformat(), "d1", "octocat"),
                )
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_ExpiringGitHubIdentity())
    claim = svc.create_claim("d1", "octocat")
    competing = svc.create_claim("d2", "octocat")

    ok, location = svc.verify_claim("d1", "octocat")
    assert (ok, location) == (False, "expired")

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["verification_code"] == claim.verification_code
    competing_row = storage.get_identity_link("d2", "octocat")
    assert competing_row is not None
    assert competing_row["verification_code"] == competing.verification_code
    assert competing_row["verified"] == 0


def test_verify_claim_concurrent_duplicate_verification_both_succeed(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    both_in_lookup = threading.Barrier(2, timeout=5.0)
    release_second = threading.Event()
    call_lock = threading.Lock()
    call_count = 0
    thread_is_second: dict[int, bool] = {}
    results: list[tuple[bool, str | None]] = []
    errors: list[BaseException] = []

    class _BarrierGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            nonlocal call_count
            assert github_user == "octocat"
            assert code == claim.verification_code
            with call_lock:
                call_count += 1
                is_second = call_count == 2
                thread_is_second[threading.get_ident()] = is_second
            both_in_lookup.wait()
            if is_second:
                assert release_second.wait(timeout=5.0)
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_BarrierGitHubIdentity())
    claim = svc.create_claim("d1", "octocat")

    def _run() -> None:
        try:
            results.append(svc.verify_claim("d1", "octocat"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            if not thread_is_second.get(threading.get_ident(), False):
                release_second.set()

    t1 = threading.Thread(target=_run)
    t2 = threading.Thread(target=_run)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert not t1.is_alive()
    assert not t2.is_alive()
    assert not errors
    assert results == [(True, "bio"), (True, "bio")]

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 1
    assert row["verification_code"] is None


def test_mark_identity_verified_rejects_unlinked_row_with_expected_code(tmp_path: Path) -> None:
    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    expires = datetime.now(UTC) + timedelta(minutes=10)
    storage.create_identity_claim("d1", "octocat", "OLDCODE123", expires)
    storage.mark_identity_verified("d1", "octocat")
    assert storage.unlink_identity("d1", cooldown_hours=0) is not None

    with pytest.raises(ValueError, match="replaced"):
        storage.mark_identity_verified(
            "d1",
            "octocat",
            expected_verification_code="OLDCODE123",
        )

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["unlinked_at"] is not None


def test_verify_claim_expires_while_waiting_for_write_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3
    from contextlib import contextmanager, suppress

    storage = SqliteStorage(data_dir=str(tmp_path))
    storage.init_schema()
    holder_acquire = threading.Event()
    holder_acquired = threading.Event()
    entering_lock = threading.Event()
    acquired_lock = threading.Event()
    clock_lock = threading.Lock()
    clock_expired = False

    class _SyncGitHubIdentity:
        def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
            assert github_user == "octocat"
            assert code == claim.verification_code
            holder_acquire.set()
            assert holder_acquired.wait(timeout=5.0)
            return VerificationMatch(found=True, location="bio")

    svc = IdentityLinkService(storage=storage, github_identity=_SyncGitHubIdentity())
    claim = svc.create_claim("d1", "octocat")
    competing = svc.create_claim("d2", "octocat")

    before_expiry = claim.expires_at - timedelta(seconds=1)
    after_expiry = claim.expires_at + timedelta(seconds=1)

    class _ControllableDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            with clock_lock:
                return after_expiry if clock_expired else before_expiry

    original_connect = storage._connect

    class _ObservingConnection:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self._conn = conn

        def execute(self, sql: str, *args, **kwargs):
            if sql.strip().upper() == "BEGIN IMMEDIATE":
                entering_lock.set()
                result = self._conn.execute(sql, *args, **kwargs)
                acquired_lock.set()
                return result
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._conn, name)

    @contextmanager
    def _observing_connect():
        with original_connect() as conn:
            yield _ObservingConnection(conn)

    monkeypatch.setattr("ghdcbot.adapters.storage.sqlite.datetime", _ControllableDateTime)
    monkeypatch.setattr(storage, "_connect", _observing_connect)

    results: list[tuple[bool, str | None]] = []
    errors: list[BaseException] = []

    def _run_verify() -> None:
        try:
            results.append(svc.verify_claim("d1", "octocat"))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    holder = sqlite3.connect(storage._db_path, timeout=5.0)
    worker = threading.Thread(target=_run_verify, daemon=True)
    holder_released = False
    try:
        worker.start()
        assert holder_acquire.wait(timeout=5.0)
        holder.execute("BEGIN IMMEDIATE")
        holder_acquired.set()

        assert entering_lock.wait(timeout=5.0)
        assert not acquired_lock.wait(timeout=0.1)
        assert worker.is_alive()

        with clock_lock:
            clock_expired = True
        holder.commit()
        holder_released = True

        assert acquired_lock.wait(timeout=5.0)
        worker.join(timeout=5.0)
    finally:
        holder_acquired.set()
        if not holder_released:
            with suppress(sqlite3.Error):
                holder.rollback()
        holder.close()
        if worker.is_alive():
            worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert not errors
    assert results == [(False, "expired")]

    row = storage.get_identity_link("d1", "octocat")
    assert row is not None
    assert row["verified"] == 0
    assert row["verification_code"] == claim.verification_code
    assert row["expires_at"] == claim.expires_at.isoformat()

    competing_row = storage.get_identity_link("d2", "octocat")
    assert competing_row is not None
    assert competing_row["verified"] == 0
    assert competing_row["verification_code"] == competing.verification_code
