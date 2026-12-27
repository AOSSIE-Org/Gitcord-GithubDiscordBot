"""Regression tests for GitHub repository/path segment validation across commands and adapters."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot import bot as bot_mod
from ghdcbot.adapters.github.rest import GitHubRestAdapter, _repo_name_from_search_issue
from ghdcbot.adapters.github.writer import GitHubPlanWriter
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import (
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    PermissionConfig,
    RepoFilterConfig,
    RuntimeConfig,
)
from ghdcbot.core.models import GitHubAssignmentPlan
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.core.validation import is_valid_github_repo_name, normalize_github_path_segment
from ghdcbot.engine.issue_list import resolve_repo_for_issue
from ghdcbot.engine.pr_status import is_repo_allowed, resolve_repo_for_pr, validate_repo_access

_INVALID_REPO_PAYLOADS = [
    "",
    "   ",
    ".",
    "..",
    "../other-org/secret",
    "../../user/repos#",
    "org/repo",
    "repo\\evil",
    "repo?state=all",
    "repo#fragment",
    "repo%2fother",
    "x org:other-org",
]

_VALID_REPO_NAMES = [
    ".github",
    "Gitcord-GithubDiscordBot",
    "Devr.AI",
    "PictoPy",
    "my_repo_1",
]


def _make_config(tmp_path: Path, repos: RepoFilterConfig | None = None) -> BotConfig:
    return BotConfig(
        runtime=RuntimeConfig(
            mode=RunMode.DRY_RUN,
            data_dir=str(tmp_path),
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(
            org="AOSSIE-Org",
            token="ghp_test",
            permissions=PermissionConfig(read=True, write=True),
            repos=repos,
        ),
        discord=DiscordConfig(
            guild_id="1234567890",
            token="discord_test",
            unrestricted_slash_commands=True,
        ),
    )


@pytest.mark.parametrize("payload", _INVALID_REPO_PAYLOADS)
def test_invalid_repo_segments_rejected(payload: str) -> None:
    assert normalize_github_path_segment(payload) is None
    assert is_valid_github_repo_name(payload) is False
    assert is_repo_allowed(None, payload) is False
    assert is_repo_allowed(RepoFilterConfig(mode="deny", names=["other"]), payload) is False
    assert validate_repo_access(None, payload) == "❌ Invalid repository name format."


@pytest.mark.parametrize("repo_name", _VALID_REPO_NAMES)
def test_valid_repo_segments_accepted(repo_name: str) -> None:
    assert normalize_github_path_segment(f" {repo_name} ") == repo_name
    assert is_valid_github_repo_name(repo_name) is True
    assert is_repo_allowed(None, repo_name) is True
    assert validate_repo_access(None, repo_name) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["../other-org/secret", "../../user/repos#", "x org:other-org"])
async def test_engine_resolvers_reject_traversal_when_unfiltered_or_denylist(
    tmp_path: Path, payload: str
) -> None:
    for repos_cfg in (None, RepoFilterConfig(mode="deny", names=["ignored"])):
        cfg = _make_config(tmp_path, repos=repos_cfg)

        resolved_issue, issue_err = resolve_repo_for_issue(cfg, repo=payload)
        assert resolved_issue is None
        assert issue_err == "❌ Invalid repository name format."

        mock_adapter = MagicMock()
        resolved_pr, pr_err = await resolve_repo_for_pr(cfg, mock_adapter, 42, repo=payload)
        assert resolved_pr is None
        assert pr_err == "❌ Invalid repository name format."
        mock_adapter.get_pull_request.assert_not_called()


def test_github_rest_adapter_rejects_traversal_and_injection(monkeypatch) -> None:
    adapter = GitHubRestAdapter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    mock_client = MagicMock()
    adapter._client = mock_client
    monkeypatch.setattr("ghdcbot.adapters.github.rest._load_repo_filter", lambda: None)

    for payload in ("../other-org/secret", "../../user/repos#", "x org:other-org", ".."):
        assert adapter.list_repo_open_issues("AOSSIE-Org", payload) is None
        assert adapter.get_pull_request("AOSSIE-Org", payload, 1) is None
        assert adapter.get_pull_request_reviews("AOSSIE-Org", payload, 1) is None
        assert adapter.get_pull_request_review_comments("AOSSIE-Org", payload, 1) is None
        assert adapter.get_issue_comments("AOSSIE-Org", payload, 1) is None
        assert adapter.get_pull_request_check_runs("AOSSIE-Org", payload, "abc123") is None
        assert adapter.get_pr_timeline_snapshot(payload, 1) is None
        assert adapter.get_issue("AOSSIE-Org", payload, 1) is None
        assert adapter.create_issue("AOSSIE-Org", payload, "title") is None
        assert adapter.assign_issue("AOSSIE-Org", payload, 1, "alice") is False
        assert adapter.unassign_issue("AOSSIE-Org", payload, 1, "alice") is False
        assert adapter.create_issue_comment("AOSSIE-Org", payload, 1, "hi") is False
        adapter.request_review(payload, 1, "alice")
        assert adapter.list_pull_requests_for_author("alice", repo=payload) == []
        assert adapter.get_author_prs_for_inactivity("alice", repo=payload) == []
        assert adapter.check_user_permission("AOSSIE-Org", payload, "alice") is None

    # Also guard owner and head_sha segments
    assert adapter.get_pull_request("../other", "Gitcord", 1) is None
    assert adapter.get_pull_request_check_runs("AOSSIE-Org", "Gitcord", "../../evil") is None
    assert adapter.check_user_permission("AOSSIE-Org", "Gitcord", "../../evil") is None

    mock_client.request.assert_not_called()
    mock_client.post.assert_not_called()


def test_repo_name_from_search_issue_rejects_cross_org_results() -> None:
    assert (
        _repo_name_from_search_issue(
            {"repository_url": "https://api.github.com/repos/aossie-org/Gitcord"},
            "AOSSIE-Org",
        )
        == "Gitcord"
    )
    assert (
        _repo_name_from_search_issue(
            {"repository_url": "https://api.github.com/repos/other-org/PrivateRepo"},
            "AOSSIE-Org",
        )
        is None
    )
    assert (
        _repo_name_from_search_issue(
            {"html_url": "https://github.com/other-org/PrivateRepo/pull/5"},
            "AOSSIE-Org",
        )
        is None
    )
    assert (
        _repo_name_from_search_issue(
            {"repository_url": "https://api.github.com/repos/AOSSIE-Org/.."},
            "AOSSIE-Org",
        )
        is None
    )


def test_github_plan_writer_rejects_invalid_repo() -> None:
    writer = GitHubPlanWriter(token="t", org="AOSSIE-Org", api_base="https://api.github.com")
    writer._client = MagicMock()
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=False)
    plan = GitHubAssignmentPlan(
        repo="../other-org/secret",
        target_number=1,
        target_type="issue",
        assignee="alice",
        action="assign",
        reason="test",
        source={},
    )
    writer.apply_plans([plan], policy)
    writer._client.post.assert_not_called()


@pytest.mark.asyncio
async def test_slash_commands_block_traversal_before_hitting_github(tmp_path: Path) -> None:
    captured_commands: dict = {}

    class FakeTree:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def command(self, *args, **kwargs):
            name = kwargs.get("name")

            def _dec(fn):
                captured_commands[name] = fn
                fn.autocomplete = lambda *a, **kw: (lambda f: f)
                return fn

            return _dec

        def add_command(self, *args, **kwargs) -> None:
            pass

        def get_command(self, *args, **kwargs):
            return None

        def error(self, fn):
            return fn

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            self.user = MagicMock()

        def event(self, fn):
            return fn

        def run(self, *args, **kwargs) -> None:
            return None

    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    storage.create_identity_claim(
        "1001", "alice", "gc-code", datetime(2099, 1, 1, tzinfo=UTC)
    )
    storage.mark_identity_verified("1001", "alice")

    github_mock = MagicMock()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
runtime:
  mode: active
  data_dir: "{tmp_path.as_posix()}"
  github_adapter: github_rest
  discord_adapter: discord_rest
  storage_adapter: sqlite
github:
  org: AOSSIE-Org
  token: CANARY_GH_TOKEN
  permissions:
    read: true
    write: true
discord:
  guild_id: "1234567890"
  token: CANARY_DISCORD_TOKEN
  unrestricted_slash_commands: true
""",
        encoding="utf-8",
    )

    def _fake_build(name: str, **kwargs):
        if name == "sqlite":
            return storage
        if name == "github_rest":
            return github_mock
        return MagicMock()

    with (
        patch.object(discord, "Client", FakeClient),
        patch.object(discord.app_commands, "CommandTree", FakeTree),
        patch.object(bot_mod, "build_adapter", side_effect=_fake_build),
    ):
        bot_mod.run_bot(str(cfg_path))

    def _interaction() -> MagicMock:
        inter = MagicMock()
        inter.user = MagicMock(id=1001, mention="<@1001>", roles=[])
        inter.user.guild_permissions = MagicMock(administrator=True)
        inter.guild = None
        inter.channel = MagicMock(id=999, name="general")
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    bad_repo = "../other-org/private-repo"

    inter_issue = _interaction()
    await captured_commands["issue"](inter_issue, repo=bad_repo)
    assert "Invalid repository name format" in inter_issue.followup.send.call_args.args[0]

    inter_pr_status = _interaction()
    await captured_commands["pr-status"](inter_pr_status, repo=bad_repo, pr_number=1)
    assert "Invalid repository name format" in inter_pr_status.response.send_message.call_args.args[0]

    inter_pr = _interaction()
    await captured_commands["pr"](inter_pr, repo="x org:other-org")
    assert "Invalid repository name format" in inter_pr.followup.send.call_args.args[0]

    inter_health = _interaction()
    await captured_commands["repo-health"](inter_health, repo=bad_repo)
    assert "Invalid repository name format" in inter_health.response.send_message.call_args.args[0]

    inter_assign = _interaction()
    assignee = MagicMock(id=1001, mention="<@1001>")
    await captured_commands["assign-issue"](inter_assign, repo=bad_repo, issue_number=1, assignee_1=assignee)
    assert "Invalid repository name format" in inter_assign.followup.send.call_args.args[0]

    github_mock.list_repo_open_issues.assert_not_called()
    github_mock.get_pull_request.assert_not_called()
    github_mock.list_pull_requests_for_author.assert_not_called()
    github_mock.get_issue.assert_not_called()
