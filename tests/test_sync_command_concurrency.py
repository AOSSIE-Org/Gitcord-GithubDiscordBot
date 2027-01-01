"""Regression tests for /sync concurrency guard and expired interaction token handling."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot import bot as bot_mod
from ghdcbot.adapters.storage.sqlite import SqliteStorage


def _capture_sync_cmd(tmp_path: Path):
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

    return captured_commands["sync"]


def _make_sync_interaction() -> tuple[MagicMock, MagicMock]:
    status_msg = MagicMock()
    status_msg.edit = AsyncMock()
    interaction = MagicMock()
    interaction.user = MagicMock(id=1001)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock(return_value=status_msg)
    return interaction, status_msg


def _expired_token_error() -> discord.NotFound:
    resp = MagicMock()
    resp.status = 404
    resp.reason = "Not Found"
    return discord.NotFound(resp, {"message": "Invalid Webhook Token", "code": 50027})


@pytest.mark.asyncio
async def test_sync_cmd_rejects_concurrent_run_and_releases_after_completion(
    tmp_path: Path,
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    started = threading.Event()
    release = threading.Event()
    run_calls = 0
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            nonlocal run_calls
            run_calls += 1
            started.set()
            assert release.wait(timeout=5)

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    inter1, status1 = _make_sync_interaction()
    inter2, _status2 = _make_sync_interaction()
    inter3, status3 = _make_sync_interaction()

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        task1 = asyncio.create_task(sync_cmd(inter1))
        await asyncio.to_thread(started.wait, 5)

        # Second invocation while first is still running must be refused immediately.
        await sync_cmd(inter2)
        assert run_calls == 1
        inter2.followup.send.assert_awaited_once()
        assert "already in progress" in inter2.followup.send.call_args.args[0].lower()
        assert inter2.followup.send.call_args.kwargs["ephemeral"] is True

        release.set()
        await task1
        status1.edit.assert_awaited_once()
        assert "Sync complete" in status1.edit.call_args.kwargs["content"]

        # Lock must be released so a subsequent /sync runs normally.
        await sync_cmd(inter3)
        assert run_calls == 2
        assert close_calls == 2
        status3.edit.assert_awaited_once()


@pytest.mark.asyncio
async def test_sync_cmd_releases_lock_when_run_once_fails(tmp_path: Path) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    should_fail = True
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            if should_fail:
                raise RuntimeError("boom")

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    inter1, status1 = _make_sync_interaction()
    inter2, status2 = _make_sync_interaction()

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        await sync_cmd(inter1)
        assert close_calls == 1
        assert "Sync failed: boom" in status1.edit.call_args.kwargs["content"]

        should_fail = False
        await sync_cmd(inter2)
        assert close_calls == 2
        assert "Sync complete" in status2.edit.call_args.kwargs["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_run", [False, True])
async def test_sync_cmd_survives_expired_interaction_token(
    tmp_path: Path,
    fail_run: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            if fail_run:
                raise RuntimeError("sync error")

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    status_msg = MagicMock()
    status_msg.edit = AsyncMock(side_effect=_expired_token_error())
    interaction = MagicMock()
    interaction.user = MagicMock(id=1001)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock(
        side_effect=[status_msg, _expired_token_error()]
    )

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        await sync_cmd(interaction)

    assert close_calls == 1
    status_msg.edit.assert_awaited_once()
    assert interaction.followup.send.await_count == 2
    assert "interaction token may have expired" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_sync_cmd_closes_orchestrator_when_progress_send_fails(
    tmp_path: Path,
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    run_calls = 0
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            nonlocal run_calls
            run_calls += 1

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    interaction = MagicMock()
    interaction.user = MagicMock(id=1001)
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock(
        side_effect=[_expired_token_error(), _expired_token_error()]
    )

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        await sync_cmd(interaction)

    assert run_calls == 0
    assert close_calls == 1


@pytest.mark.asyncio
async def test_sync_cmd_handles_http_error_on_concurrent_refusal(
    tmp_path: Path,
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    started = threading.Event()
    release = threading.Event()

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            started.set()
            assert release.wait(timeout=5)

        def close(self) -> None:
            pass

    inter1, _status1 = _make_sync_interaction()
    inter2 = MagicMock()
    inter2.user = MagicMock(id=1002)
    inter2.response.defer = AsyncMock()
    inter2.followup.send = AsyncMock(side_effect=_expired_token_error())

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        task1 = asyncio.create_task(sync_cmd(inter1))
        await asyncio.to_thread(started.wait, 5)

        await sync_cmd(inter2)
        inter2.followup.send.assert_awaited_once()

        release.set()
        await task1


@pytest.mark.asyncio
async def test_sync_cmd_holds_lock_and_orchestrator_on_cancellation_until_worker_exits(
    tmp_path: Path,
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    run_calls = 0
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            nonlocal run_calls
            run_calls += 1
            if run_calls == 1:
                started.set()
                assert release.wait(timeout=5)

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                finished.set()

    inter1, _status1 = _make_sync_interaction()
    inter2, _status2 = _make_sync_interaction()
    inter3, status3 = _make_sync_interaction()

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        task1 = asyncio.create_task(sync_cmd(inter1))
        await asyncio.to_thread(started.wait, 5)

        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1

        # The worker thread is still running, so it must not be closed early
        # and a second /sync must still be refused.
        assert close_calls == 0
        await sync_cmd(inter2)
        assert run_calls == 1
        inter2.followup.send.assert_awaited_once()
        assert "already in progress" in inter2.followup.send.call_args.args[0].lower()

        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        for _ in range(100):
            await asyncio.sleep(0.01)
            await sync_cmd(inter3)
            if run_calls == 2:
                break
        assert run_calls == 2
        assert close_calls == 2
        status3.edit.assert_awaited_once()
        assert "Sync complete" in status3.edit.call_args.kwargs["content"]


@pytest.mark.asyncio
async def test_sync_cmd_logs_and_releases_lock_when_cancelled_worker_raises(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    run_calls = 0
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            nonlocal run_calls
            run_calls += 1
            if run_calls == 1:
                started.set()
                assert release.wait(timeout=5)
                raise RuntimeError("boom after cancel")

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                finished.set()

    inter1, _status1 = _make_sync_interaction()
    inter2, status2 = _make_sync_interaction()

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        task1 = asyncio.create_task(sync_cmd(inter1))
        await asyncio.to_thread(started.wait, 5)

        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1

        release.set()
        assert await asyncio.to_thread(finished.wait, 5)
        captured_err = ""
        for _ in range(100):
            await asyncio.sleep(0.01)
            captured_err += capsys.readouterr().err
            if "Background sync failed after command cancellation" in captured_err:
                break
        assert close_calls == 1
        assert "Background sync failed after command cancellation" in captured_err

        for _ in range(100):
            await sync_cmd(inter2)
            if run_calls == 2:
                break
            await asyncio.sleep(0.01)
        assert run_calls == 2
        assert close_calls == 2
        status2.edit.assert_awaited_once()
        assert "Sync complete" in status2.edit.call_args.kwargs["content"]


@pytest.mark.asyncio
async def test_sync_cmd_recovers_and_disables_queued_worker_on_thread_start_failure(
    tmp_path: Path,
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    queued_callables: list = []
    real_to_thread = asyncio.to_thread
    failed_once = False
    started = threading.Event()
    release = threading.Event()
    run_calls = 0
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            nonlocal run_calls
            run_calls += 1
            started.set()
            assert release.wait(timeout=5)

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    async def _flaky_to_thread(func, /, *args, **kwargs):
        nonlocal failed_once
        if not failed_once and getattr(func, "__name__", "") == "_run_sync_and_close":
            failed_once = True
            queued_callables.append(lambda: func(*args, **kwargs))
            raise RuntimeError("can't start new thread")
        return await real_to_thread(func, *args, **kwargs)

    inter1, status1 = _make_sync_interaction()
    inter2, status2 = _make_sync_interaction()
    inter3, _status3 = _make_sync_interaction()

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
        patch.object(bot_mod.asyncio, "to_thread", side_effect=_flaky_to_thread),
    ):
        await sync_cmd(inter1)
        assert len(queued_callables) == 1
        assert run_calls == 0
        assert close_calls == 1
        assert "can't start new thread" in status1.edit.call_args.kwargs["content"]

        # Once thread creation recovers, a subsequent /sync must acquire sync_lock and run.
        task2 = asyncio.create_task(sync_cmd(inter2))
        await real_to_thread(started.wait, 5)
        assert run_calls == 1

        # Simulate an unrelated worker later picking up the orphaned queued callable:
        # it must not invoke run_once(), double-close, or release task2's sync_lock.
        await real_to_thread(queued_callables[0])
        assert run_calls == 1
        assert close_calls == 1

        await sync_cmd(inter3)
        assert run_calls == 1
        inter3.followup.send.assert_awaited_once()
        assert "already in progress" in inter3.followup.send.call_args.args[0].lower()

        release.set()
        await task2
        assert close_calls == 2
        assert "Sync complete" in status2.edit.call_args.kwargs["content"]


@pytest.mark.asyncio
async def test_sync_cmd_logs_worker_failure_once_when_cancel_races_completion(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sync_cmd = _capture_sync_cmd(tmp_path)
    run_calls = 0
    close_calls = 0

    class FakeOrchestrator:
        def __init__(self, **kwargs) -> None:
            pass

        def run_once(self) -> None:
            nonlocal run_calls
            run_calls += 1
            if run_calls == 1:
                raise RuntimeError("boom racing cancel")

        def close(self) -> None:
            nonlocal close_calls
            close_calls += 1

    async def _shield_cancels_after_worker_done(fut):
        # Let worker_task finish and run _on_worker_done while
        # worker_waiter_cancelled is still False, then cancel sync_cmd.
        try:
            await fut
        except RuntimeError:
            pass
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    inter1, _status1 = _make_sync_interaction()
    inter2, status2 = _make_sync_interaction()

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
        patch.object(bot_mod.asyncio, "shield", side_effect=_shield_cancels_after_worker_done),
    ):
        with pytest.raises(asyncio.CancelledError):
            await sync_cmd(inter1)

    captured_err = capsys.readouterr().err
    assert captured_err.count("Background sync failed after command cancellation") == 1
    assert "boom racing cancel" in captured_err
    assert close_calls == 1

    with (
        patch.object(bot_mod, "build_adapter", return_value=MagicMock()),
        patch("ghdcbot.engine.orchestrator.Orchestrator", FakeOrchestrator),
    ):
        await sync_cmd(inter2)
    assert run_calls == 2
    assert close_calls == 2
    status2.edit.assert_awaited_once()
    assert "Sync complete" in status2.edit.call_args.kwargs["content"]
