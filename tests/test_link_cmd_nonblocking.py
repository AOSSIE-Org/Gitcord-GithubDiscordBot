from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot import bot as bot_mod
from ghdcbot.adapters.storage.sqlite import SqliteStorage


def _capture_link_cmd(tmp_path: Path):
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
  data_dir: {tmp_path}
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

    return captured_commands["link"]


@pytest.mark.asyncio
async def test_link_cmd_offloads_create_claim_to_worker_thread(tmp_path: Path) -> None:
    link_cmd = _capture_link_cmd(tmp_path)
    observed_threads: list[int] = []
    main_thread_id = threading.get_ident()

    from ghdcbot.engine.identity_linking import IdentityLinkService

    orig_create_claim = IdentityLinkService.create_claim

    def wrapped_create_claim(self, *args, **kwargs):
        observed_threads.append(threading.get_ident())
        return orig_create_claim(self, *args, **kwargs)

    interaction = MagicMock()
    interaction.user.id = 1001
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    with patch.object(IdentityLinkService, "create_claim", wrapped_create_claim):
        await link_cmd(interaction, "octocat")

    assert len(observed_threads) == 1
    assert observed_threads[0] != main_thread_id
    interaction.response.defer.assert_awaited_once_with(ephemeral=True)
    interaction.followup.send.assert_awaited_once()
    assert "embed" in interaction.followup.send.call_args.kwargs
    assert "view" in interaction.followup.send.call_args.kwargs


@pytest.mark.asyncio
async def test_link_cmd_surfaces_value_error_ephemerally(tmp_path: Path) -> None:
    link_cmd = _capture_link_cmd(tmp_path)

    interaction = MagicMock()
    interaction.user.id = 1001
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    await link_cmd(interaction, "https://github.com/octocat")

    interaction.followup.send.assert_awaited_once()
    msg = interaction.followup.send.call_args.args[0]
    assert msg.startswith("Cannot create link:")
    assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
