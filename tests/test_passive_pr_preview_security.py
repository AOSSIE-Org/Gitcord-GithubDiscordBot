"""Regression tests for CLD-01: passive PR preview scoping, privacy, cooldown, and mention safety."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import (
    AssignmentConfig,
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    PermissionConfig,
    RepoFilterConfig,
    RuntimeConfig,
)


def _setup_on_message(
    tmp_path: Path,
    *,
    preview_channels: list[str] | None = None,
    repos: list[str] | None = None,
    fake_gh: MagicMock | None = None,
):
    from ghdcbot.bot import run_bot

    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    if fake_gh is None:
        fake_gh = MagicMock()
        fake_gh.get_pull_request.return_value = {
            "number": 7,
            "title": "Public PR @everyone",
            "state": "open",
            "draft": False,
            "mergeable": True,
            "created_at": datetime.now(UTC).isoformat(),
            "user": {"login": "alice"},
            "head": {"sha": "abc123"},
            "base": {"repo": {"private": False}},
            "html_url": "https://github.com/testorg/allowed-repo/pull/7",
        }
        fake_gh.get_pull_request_reviews.return_value = []
        fake_gh.get_pull_request_check_runs.return_value = []
        fake_gh.get_pull_request_commits.return_value = []
        fake_gh.get_repository.return_value = {"private": False}

    cfg = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            data_dir=str(tmp_path),
            github_adapter="x:y",
            discord_adapter="x:y",
            storage_adapter="x:y",
        ),
        github=GitHubConfig(
            org="testorg",
            token="CANARY_ghp_1234",
            repos=RepoFilterConfig(
                mode="allow", names=repos if repos is not None else ["allowed-repo"]
            ),
            permissions=PermissionConfig(read=True, write=False),
        ),
        discord=DiscordConfig(
            guild_id="999",
            token="CANARY_discord_5678",
            pr_preview_channels=preview_channels if preview_channels is not None else ["pr-reviews"],
            permissions=PermissionConfig(read=True, write=False),
        ),
        assignments=AssignmentConfig(),
    )

    events: dict[str, object] = {}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def event(self, fn):
            events[fn.__name__] = fn
            return fn

        def run(self, token: str) -> None:
            pass

    class FakeTree:
        def __init__(self, client) -> None:
            pass

        def command(self, **kwargs):
            def decorator(fn):
                fn.autocomplete = lambda _param: (lambda ac_fn: ac_fn)
                return fn
            return decorator

        def group(self, **kwargs):
            return self

        def error(self, fn):
            return fn

        def add_command(self, cmd, **kwargs):
            return None

        async def sync(self, **kwargs):
            return []

    fake_tree = FakeTree(None)

    def fake_build_adapter(spec: str, **kwargs):
        if "github" in kwargs or "org" in kwargs:
            return fake_gh
        if "data_dir" in kwargs:
            return storage
        return MagicMock()

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
        patch("ghdcbot.bot.discord.Client", FakeClient),
        patch("ghdcbot.bot.app_commands.CommandTree", return_value=fake_tree),
        patch("ghdcbot.bot.register_social_commands"),
        patch("ghdcbot.bot.configure_logging"),
        patch("ghdcbot.bot.resolve_github_token", return_value="CANARY_ghp_1234"),
    ):
        run_bot(str(tmp_path / "config.yaml"))

    return events["on_message"], fake_gh, storage


def _make_message(
    content: str,
    *,
    user_id: int = 1001,
    bot: bool = False,
    guild_id: int | None = 999,
    channel_name: str = "pr-reviews",
    channel_id: int = 555,
) -> MagicMock:
    msg = MagicMock()
    msg.content = content
    msg.author = SimpleNamespace(id=user_id, bot=bot)
    msg.guild = SimpleNamespace(id=guild_id) if guild_id is not None else None
    msg.channel = MagicMock()
    msg.channel.id = channel_id
    msg.channel.name = channel_name
    msg.channel.send = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_passive_preview_sends_with_allowed_mentions_none(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message("Check https://github.com/testorg/allowed-repo/pull/7", user_id=2001)

    await on_message(msg)

    fake_gh.get_pull_request.assert_called_once_with("testorg", "allowed-repo", 7)
    msg.channel.send.assert_awaited_once()
    allowed = msg.channel.send.call_args.kwargs.get("allowed_mentions")
    assert isinstance(allowed, discord.AllowedMentions)
    assert allowed.everyone is False
    assert allowed.users is False
    assert allowed.roles is False


@pytest.mark.asyncio
async def test_passive_preview_ignores_bot_author(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message("https://github.com/testorg/allowed-repo/pull/7", bot=True)

    await on_message(msg)

    fake_gh.get_pull_request.assert_not_called()
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_ignores_dm(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message("https://github.com/testorg/allowed-repo/pull/7", guild_id=None)

    await on_message(msg)

    fake_gh.get_pull_request.assert_not_called()
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_ignores_wrong_guild(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message("https://github.com/testorg/allowed-repo/pull/7", guild_id=888)

    await on_message(msg)

    fake_gh.get_pull_request.assert_not_called()
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_ignores_wrong_channel(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message("https://github.com/testorg/allowed-repo/pull/7", channel_name="general")

    await on_message(msg)

    fake_gh.get_pull_request.assert_not_called()
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_blocks_wrong_org(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message("https://github.com/otherorg/allowed-repo/pull/7")

    await on_message(msg)

    fake_gh.get_pull_request.assert_not_called()
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_blocks_disallowed_repo(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path, repos=["allowed-repo"])
    msg = _make_message("https://github.com/testorg/secret-repo/pull/7")

    await on_message(msg)

    fake_gh.get_pull_request.assert_not_called()
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_skips_private_repo(tmp_path: Path) -> None:
    fake_gh = MagicMock()
    fake_gh.get_repository.return_value = {"private": True}
    fake_gh.get_pull_request.return_value = {
        "number": 1,
        "title": "Top secret PR",
        "state": "open",
        "user": {"login": "alice"},
        "base": {"repo": {"private": True}},
    }
    on_message, fake_gh, _ = _setup_on_message(tmp_path, fake_gh=fake_gh)
    msg = _make_message("https://github.com/testorg/allowed-repo/pull/1")

    await on_message(msg)

    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_enforces_cooldown(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg1 = _make_message("https://github.com/testorg/allowed-repo/pull/7", user_id=3001)
    msg2 = _make_message("https://github.com/testorg/allowed-repo/pull/8", user_id=3001)

    await on_message(msg1)
    await on_message(msg2)

    assert msg1.channel.send.await_count == 1
    assert msg2.channel.send.await_count == 0
    assert fake_gh.get_pull_request.call_count == 1


@pytest.mark.asyncio
async def test_passive_preview_caps_urls_per_message(tmp_path: Path) -> None:
    from ghdcbot.engine.pr_context import MAX_PR_PREVIEW_URLS, parse_pr_urls

    urls = " ".join(
        f"https://github.com/testorg/allowed-repo/pull/{i}" for i in range(1, 15)
    )
    parsed = parse_pr_urls(urls, limit=MAX_PR_PREVIEW_URLS)
    assert len(parsed) == MAX_PR_PREVIEW_URLS
    assert parsed[0] == ("testorg", "allowed-repo", 1)
    assert parsed[-1] == ("testorg", "allowed-repo", MAX_PR_PREVIEW_URLS)

    # Also verify cap is enforced through on_message
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message(urls, user_id=4001)
    await on_message(msg)
    assert fake_gh.get_pull_request.call_count == MAX_PR_PREVIEW_URLS
    assert msg.channel.send.await_count == MAX_PR_PREVIEW_URLS


@pytest.mark.asyncio
async def test_passive_preview_skips_private_pr_without_repo_metadata(tmp_path: Path) -> None:
    fake_gh = MagicMock(
        spec=[
            "get_pull_request",
            "get_pull_request_reviews",
            "get_pull_request_check_runs",
            "get_pull_request_commits",
        ]
    )
    fake_gh.get_pull_request.return_value = {
        "number": 1,
        "user": {"login": "alice"},
        "base": {"repo": {"private": True}},
    }
    fake_gh.get_pull_request_reviews.return_value = []
    fake_gh.get_pull_request_check_runs.return_value = []
    fake_gh.get_pull_request_commits.return_value = []
    on_message, fake_gh, _ = _setup_on_message(tmp_path, fake_gh=fake_gh)
    msg = _make_message("https://github.com/testorg/allowed-repo/pull/1", user_id=5001)

    await on_message(msg)

    fake_gh.get_pull_request.assert_called_once_with("testorg", "allowed-repo", 1)
    msg.channel.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_passive_preview_filter_runs_before_url_cap(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    content = (
        "https://github.com/otherorg/a/pull/1 "
        "https://github.com/otherorg/b/pull/2 "
        "https://github.com/testorg/secret-repo/pull/3 "
        "https://github.com/testorg/allowed-repo/pull/7"
    )
    msg = _make_message(content, user_id=6001)

    await on_message(msg)

    fake_gh.get_pull_request.assert_called_once_with("testorg", "allowed-repo", 7)
    msg.channel.send.assert_awaited_once()


def test_parse_pr_urls_deduplicates_case_insensitively() -> None:
    from ghdcbot.engine.pr_context import parse_pr_urls

    text = (
        "https://github.com/testorg/allowed-repo/pull/7 "
        "https://github.com/TESTORG/Allowed-Repo/pull/7"
    )
    assert parse_pr_urls(text, limit=5) == [("testorg", "allowed-repo", 7)]


@pytest.mark.asyncio
async def test_passive_preview_continues_after_send_error(tmp_path: Path) -> None:
    on_message, fake_gh, _ = _setup_on_message(tmp_path)
    msg = _make_message(
        "https://github.com/testorg/allowed-repo/pull/7 "
        "https://github.com/testorg/allowed-repo/pull/8",
        user_id=7001,
    )
    msg.channel.send.side_effect = [RuntimeError("discord blip"), None]

    await on_message(msg)

    assert fake_gh.get_pull_request.call_count == 2
    assert msg.channel.send.await_count == 2
