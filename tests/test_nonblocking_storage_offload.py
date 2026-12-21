"""Regression tests verifying Discord handlers and services offload storage I/O."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot import bot as bot_mod
from ghdcbot.adapters.discord import social_commands
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import IdentityMapping
from ghdcbot.engine.identity_linking import IdentityLinkService
from ghdcbot.engine.issue_list import format_issue_list_messages
from ghdcbot.engine.social_profiles import SocialProfileService


def _capture_bot_commands(tmp_path: Path):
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

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"""
runtime:
  mode: dry-run
  data_dir: "{tmp_path.as_posix()}"
  github_adapter: github_rest
  discord_adapter: discord_rest
  storage_adapter: sqlite
github:
  org: testorg
  token: CANARY_GH_TOKEN
discord:
  guild_id: "1234567890"
  token: CANARY_DISCORD_TOKEN
""",
        encoding="utf-8",
    )

    def _fake_build(name: str, **kwargs):
        if name == "sqlite":
            return storage
        return MagicMock()

    with (
        patch.object(discord, "Client", FakeClient),
        patch.object(discord.app_commands, "CommandTree", FakeTree),
        patch.object(bot_mod, "build_adapter", side_effect=_fake_build),
    ):
        bot_mod.run_bot(str(cfg_path))

    return captured_commands, storage


@pytest.mark.asyncio
async def test_social_profile_service_offloads_storage_calls(tmp_path: Path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    service = SocialProfileService(storage)
    main_tid = threading.get_ident()
    threads: list[tuple[str, int]] = []

    for method_name in (
        "set_social_profile",
        "get_social_profile",
        "get_all_social_profiles",
        "remove_social_profile",
    ):
        orig = getattr(storage, method_name)

        def _wrap(orig_fn=orig, name=method_name):
            def _wrapped(*args, **kwargs):
                threads.append((name, threading.get_ident()))
                return orig_fn(*args, **kwargs)

            return _wrapped

        setattr(storage, method_name, _wrap())

    await service.set_profile("123", "x", "@alice")
    assert await service.get_profile("123", "x") is not None
    assert "x" in await service.get_profiles("123")
    assert await service.remove_profile("123", "x") is True

    assert [name for name, _ in threads] == [
        "set_social_profile",
        "get_social_profile",
        "get_all_social_profiles",
        "remove_social_profile",
    ]
    assert all(tid != main_tid for _, tid in threads)


@pytest.mark.asyncio
async def test_connect_social_catches_get_profile_errors() -> None:
    service = AsyncMock()
    service.get_profile.side_effect = RuntimeError("database is locked")
    interaction = MagicMock()
    interaction.user = MagicMock(id=123)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await social_commands.handle_connect_social(interaction, service, "x", "@alice")

    interaction.followup.send.assert_awaited_once_with(
        "❌ Could not save your profile. Please try again later.",
        ephemeral=True,
    )


def test_format_issue_list_messages_queries_verified_mappings_once() -> None:
    storage = MagicMock()
    storage.list_verified_identity_mappings.return_value = [
        IdentityMapping(github_user="alice", discord_user_id="111"),
        IdentityMapping(github_user="bob", discord_user_id="222"),
    ]
    issues = [
        {
            "number": idx,
            "title": f"Issue {idx}",
            "html_url": f"https://github.com/org/repo/issues/{idx}",
            "state": "open",
            "user": {"login": "alice" if idx % 2 else "bob"},
            "comments": 0,
            "labels": [],
        }
        for idx in range(1, 11)
    ]

    messages = format_issue_list_messages(issues, org="org", repo="repo", storage=storage)

    storage.list_verified_identity_mappings.assert_called_once()
    joined = "\n".join(messages)
    assert "<@111> (alice)" in joined
    assert "<@222> (bob)" in joined


@pytest.mark.asyncio
async def test_bot_commands_offload_identity_lookups_and_unlink(tmp_path: Path) -> None:
    commands, storage = _capture_bot_commands(tmp_path)
    main_tid = threading.get_ident()
    observed: list[tuple[str, int]] = []

    orig_status = storage.get_identity_status
    orig_mappings = storage.list_verified_identity_mappings
    orig_unlink = IdentityLinkService.unlink

    def wrapped_status(*args, **kwargs):
        observed.append(("get_identity_status", threading.get_ident()))
        return orig_status(*args, **kwargs)

    def wrapped_mappings(*args, **kwargs):
        observed.append(("list_verified_identity_mappings", threading.get_ident()))
        return orig_mappings(*args, **kwargs)

    def wrapped_unlink(self, *args, **kwargs):
        observed.append(("unlink", threading.get_ident()))
        return orig_unlink(self, *args, **kwargs)

    def _interaction(user_id: int = 1001) -> MagicMock:
        inter = MagicMock()
        inter.user = MagicMock(id=user_id, display_name="Tester", mention="<@1001>")
        inter.user.display_avatar = None
        inter.response.defer = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    with (
        patch.object(storage, "get_identity_status", wrapped_status),
        patch.object(storage, "list_verified_identity_mappings", wrapped_mappings),
        patch.object(IdentityLinkService, "unlink", wrapped_unlink),
    ):
        await commands["profile"](_interaction())
        await commands["open-prs"](_interaction())
        await commands["pr"](_interaction())
        await commands["who-is"](_interaction(), "octocat")
        await commands["unlink"](_interaction())

    assert [name for name, _ in observed] == [
        "get_identity_status",
        "list_verified_identity_mappings",
        "list_verified_identity_mappings",
        "list_verified_identity_mappings",
        "unlink",
    ]
    assert all(tid != main_tid for _, tid in observed)
