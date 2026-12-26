"""Regression tests for Docker Compose authentication modes (issue #378)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ghdcbot.adapters.github.app_auth import github_app_provider_from_env, resolve_github_token

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_COMPOSE = REPO_ROOT / "docker-compose.yml"
GITHUB_APP_COMPOSE = REPO_ROOT / "docker-compose.github-app.yml"
PEM_TARGET = "/secrets/gitcordapp.pem"


def _docker_compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return result.returncode == 0


def _run_compose_config(
    *,
    tmp_path: Path,
    env_vars: dict[str, str],
    use_github_app_override: bool = False,
    scheduler_profile: bool = False,
) -> subprocess.CompletedProcess[str]:
    # Isolate the compose project in tmp_path so tests never depend on a
    # developer's local repository-root .env file.
    base_copy = tmp_path / BASE_COMPOSE.name
    shutil.copy2(BASE_COMPOSE, base_copy)
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "scripts").mkdir(exist_ok=True)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(f"{k}={v}" for k, v in env_vars.items()) + "\n",
        encoding="utf-8",
    )

    cmd = ["docker", "compose", "-f", str(base_copy)]
    if use_github_app_override:
        override_copy = tmp_path / GITHUB_APP_COMPOSE.name
        shutil.copy2(GITHUB_APP_COMPOSE, override_copy)
        cmd.extend(["-f", str(override_copy)])
    cmd.extend(["--env-file", str(env_file)])
    if scheduler_profile:
        cmd.extend(["--profile", "scheduler"])
    cmd.extend(["config", "--format", "json"])

    proc_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {
            "GITCORD_PEM_HOST",
            "GITHUB_TOKEN",
            "DISCORD_TOKEN",
            "GITHUB_APP_ID",
            "GITHUB_APP_INSTALLATION_ID",
            "GITHUB_APP_PRIVATE_KEY",
            "GITHUB_APP_PRIVATE_KEY_PATH",
        }
    }
    return subprocess.run(
        cmd,
        cwd=str(tmp_path),
        env=proc_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _service_volume_targets(config: dict, service_name: str) -> dict[str, dict]:
    vols = config["services"][service_name].get("volumes", [])
    return {v["target"]: v for v in vols}


def _assert_base_volumes_preserved(config: dict, *, include_scheduler: bool) -> None:
    bot_vols = _service_volume_targets(config, "bot")
    assert "/app/config" in bot_vols
    assert bot_vols["/app/config"].get("read_only") is True
    assert "/data" in bot_vols
    assert bot_vols["/data"]["type"] == "volume"
    assert bot_vols["/data"]["source"] == "gitcord_data"
    assert "gitcord_data" in config.get("volumes", {})

    if include_scheduler:
        sched_vols = _service_volume_targets(config, "sync-scheduler")
        assert "/app/config" in sched_vols
        assert sched_vols["/app/config"].get("read_only") is True
        assert "/app/scripts" in sched_vols
        assert sched_vols["/app/scripts"].get("read_only") is True
        assert "/data" in sched_vols
        assert sched_vols["/data"]["type"] == "volume"
        assert sched_vols["/data"]["source"] == "gitcord_data"


requires_docker_compose = pytest.mark.skipif(
    not _docker_compose_available(),
    reason="Docker Compose v2 is not available in this environment",
)


@requires_docker_compose
def test_pat_only_unset_pem_succeeds(tmp_path: Path) -> None:
    res = _run_compose_config(
        tmp_path=tmp_path,
        env_vars={"GITHUB_TOKEN": "ghp_dummy", "DISCORD_TOKEN": "discord_dummy"},
    )
    assert res.returncode == 0, res.stderr
    config = json.loads(res.stdout)
    assert PEM_TARGET not in _service_volume_targets(config, "bot")
    assert "sync-scheduler" not in config["services"]
    _assert_base_volumes_preserved(config, include_scheduler=False)


@requires_docker_compose
def test_pat_only_empty_pem_succeeds(tmp_path: Path) -> None:
    res = _run_compose_config(
        tmp_path=tmp_path,
        env_vars={
            "GITHUB_TOKEN": "ghp_dummy",
            "DISCORD_TOKEN": "discord_dummy",
            "GITCORD_PEM_HOST": "",
        },
    )
    assert res.returncode == 0, res.stderr
    config = json.loads(res.stdout)
    assert PEM_TARGET not in _service_volume_targets(config, "bot")
    _assert_base_volumes_preserved(config, include_scheduler=False)


@requires_docker_compose
def test_github_app_override_mounts_pem_readonly(tmp_path: Path) -> None:
    pem_file = tmp_path / "dummy.pem"
    pem_file.write_text("dummy-not-a-real-key\n", encoding="utf-8")

    res = _run_compose_config(
        tmp_path=tmp_path,
        env_vars={
            "DISCORD_TOKEN": "discord_dummy",
            "GITHUB_APP_ID": "12345",
            "GITHUB_APP_INSTALLATION_ID": "67890",
            "GITHUB_APP_PRIVATE_KEY_PATH": PEM_TARGET,
            "GITCORD_PEM_HOST": str(pem_file),
        },
        use_github_app_override=True,
    )
    assert res.returncode == 0, res.stderr
    config = json.loads(res.stdout)
    bot_vols = _service_volume_targets(config, "bot")
    assert PEM_TARGET in bot_vols
    assert bot_vols[PEM_TARGET]["type"] == "bind"
    assert bot_vols[PEM_TARGET].get("read_only") is True
    assert Path(bot_vols[PEM_TARGET]["source"]) == pem_file
    _assert_base_volumes_preserved(config, include_scheduler=False)


@requires_docker_compose
def test_github_app_override_requires_pem_host(tmp_path: Path) -> None:
    res = _run_compose_config(
        tmp_path=tmp_path,
        env_vars={
            "DISCORD_TOKEN": "discord_dummy",
            "GITHUB_APP_ID": "12345",
            "GITHUB_APP_INSTALLATION_ID": "67890",
            "GITHUB_APP_PRIVATE_KEY_PATH": PEM_TARGET,
        },
        use_github_app_override=True,
    )
    assert res.returncode != 0
    assert "GITCORD_PEM_HOST" in res.stderr


@requires_docker_compose
def test_scheduler_profile_pat_only_succeeds(tmp_path: Path) -> None:
    res = _run_compose_config(
        tmp_path=tmp_path,
        env_vars={"GITHUB_TOKEN": "ghp_dummy", "DISCORD_TOKEN": "discord_dummy"},
        scheduler_profile=True,
    )
    assert res.returncode == 0, res.stderr
    config = json.loads(res.stdout)
    assert "sync-scheduler" in config["services"]
    assert PEM_TARGET not in _service_volume_targets(config, "bot")
    assert PEM_TARGET not in _service_volume_targets(config, "sync-scheduler")
    _assert_base_volumes_preserved(config, include_scheduler=True)


@requires_docker_compose
def test_scheduler_profile_github_app_mounts_pem_readonly(tmp_path: Path) -> None:
    pem_file = tmp_path / "dummy.pem"
    pem_file.write_text("dummy-not-a-real-key\n", encoding="utf-8")

    res = _run_compose_config(
        tmp_path=tmp_path,
        env_vars={
            "DISCORD_TOKEN": "discord_dummy",
            "GITHUB_APP_ID": "12345",
            "GITHUB_APP_INSTALLATION_ID": "67890",
            "GITHUB_APP_PRIVATE_KEY_PATH": PEM_TARGET,
            "GITCORD_PEM_HOST": str(pem_file),
        },
        use_github_app_override=True,
        scheduler_profile=True,
    )
    assert res.returncode == 0, res.stderr
    config = json.loads(res.stdout)
    for service in ("bot", "sync-scheduler"):
        vols = _service_volume_targets(config, service)
        assert PEM_TARGET in vols
        assert vols[PEM_TARGET]["type"] == "bind"
        assert vols[PEM_TARGET].get("read_only") is True
        assert Path(vols[PEM_TARGET]["source"]) == pem_file
    _assert_base_volumes_preserved(config, include_scheduler=True)


def test_github_app_missing_key_raises_without_pat_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing_pem = tmp_path / "does-not-exist.pem"
    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", "67890")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(missing_pem))
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)

    with pytest.raises(RuntimeError, match="GITHUB_APP_PRIVATE_KEY_PATH not found"):
        github_app_provider_from_env()

    with pytest.raises(RuntimeError, match="GITHUB_APP_PRIVATE_KEY_PATH not found"):
        resolve_github_token(pat="ghp_should_not_be_used")
