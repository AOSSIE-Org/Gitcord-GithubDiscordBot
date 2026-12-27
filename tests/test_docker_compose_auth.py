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


def _assert_common_service_volumes(vols: dict[str, dict]) -> None:
    assert "/app/config" in vols
    assert vols["/app/config"].get("read_only") is True
    assert "/data" in vols
    assert vols["/data"]["type"] == "volume"
    assert vols["/data"]["source"] == "gitcord_data"


def _assert_base_volumes_preserved(config: dict, *, include_scheduler: bool) -> None:
    bot_vols = _service_volume_targets(config, "bot")
    _assert_common_service_volumes(bot_vols)
    assert "gitcord_data" in config.get("volumes", {})

    if include_scheduler:
        sched_vols = _service_volume_targets(config, "sync-scheduler")
        _assert_common_service_volumes(sched_vols)
        assert "/app/scripts" in sched_vols
        assert sched_vols["/app/scripts"].get("read_only") is True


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


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        return str(git_bash) if git_bash.is_file() else None
    return shutil.which("bash")


BASH_BIN = _find_bash()


def _run_compose_script(
    *,
    tmp_path: Path,
    script_name: str,
    env_content: str,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    assert BASH_BIN is not None
    real_docker = shutil.which("docker")
    assert real_docker is not None

    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "config.yaml").write_text("org: AOSSIE-Org\n", encoding="utf-8")
    (repo / ".env").write_text(env_content, encoding="utf-8")
    shutil.copy2(BASE_COMPOSE, repo / "docker-compose.yml")
    shutil.copy2(GITHUB_APP_COMPOSE, repo / "docker-compose.github-app.yml")
    for fname in ("compose-args.sh", "preflight-sync.sh", "scheduled-run-once.sh"):
        shutil.copy2(REPO_ROOT / "scripts" / fname, repo / "scripts" / fname)

    run_log = tmp_path / "docker-runs.log"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_docker_posix = Path(real_docker).as_posix()
    docker_wrapper = bin_dir / "docker"
    docker_wrapper.write_text(
        "#!/usr/bin/env bash\n"
        f'LOG="{run_log.as_posix()}"\n'
        f'REAL_DOCKER="$(cygpath -u "{real_docker_posix}" 2>/dev/null || printf "%s" "{real_docker_posix}")"\n'
        'if [[ "${1:-}" == "compose" ]]; then\n'
        '  case " $* " in\n'
        '    *" run "*)\n'
        '      printf "%s\\n" "$*" >>"$LOG"\n'
        '      exit 0\n'
        '      ;;\n'
        '  esac\n'
        'fi\n'
        'exec "$REAL_DOCKER" "$@"\n',
        encoding="utf-8",
    )
    docker_wrapper.chmod(0o755)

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
            "GITCORD_CONFIG",
        }
    }
    if extra_env:
        proc_env.update(extra_env)

    script_posix = (repo / "scripts" / script_name).as_posix()
    bin_posix = bin_dir.as_posix()
    cmd = (
        f'export PATH="$(cygpath -u "{bin_posix}" 2>/dev/null || printf "%s" "{bin_posix}"):$PATH" && '
        f'bash "{script_posix}"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        env=proc_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    runs = run_log.read_text(encoding="utf-8").splitlines() if run_log.exists() else []
    return res, runs


@requires_docker_compose
@pytest.mark.skipif(BASH_BIN is None, reason="requires bash")
@pytest.mark.parametrize("script_name", ["preflight-sync.sh", "scheduled-run-once.sh"])
@pytest.mark.parametrize(
    ("case_name", "env_template", "expect_overlay"),
    [
        ("pat_only", "GITHUB_TOKEN=ghp_dummy\n", False),
        ("empty_pem_double_quotes", 'GITHUB_TOKEN=ghp_dummy\nGITCORD_PEM_HOST=""\n', False),
        ("empty_pem_single_quotes", "GITHUB_TOKEN=ghp_dummy\nGITCORD_PEM_HOST=''\n", False),
        ("empty_pem_unquoted", "GITHUB_TOKEN=ghp_dummy\nGITCORD_PEM_HOST=\n", False),
        ("empty_key_path", 'GITHUB_TOKEN=ghp_dummy\nGITHUB_APP_PRIVATE_KEY_PATH=""\n', False),
        ("commented_pem", "GITHUB_TOKEN=ghp_dummy\n# GITCORD_PEM_HOST=/path/to/key.pem\n", False),
        ("spaced_pem_host", "GITCORD_PEM_HOST = {pem}\n", True),
        ("nonempty_key_path", "GITHUB_APP_PRIVATE_KEY_PATH=/secrets/gitcordapp.pem\n", True),
        ("spaced_key_path", "GITHUB_APP_PRIVATE_KEY_PATH = /secrets/gitcordapp.pem\n", True),
    ],
)
def test_scripts_overlay_detection_matches_compose_parsing(
    tmp_path: Path,
    script_name: str,
    case_name: str,
    env_template: str,
    expect_overlay: bool,
) -> None:
    pem_file = tmp_path / "key.pem"
    pem_file.write_text("dummy\n", encoding="utf-8")
    env_content = env_template.format(pem=pem_file.as_posix())

    res, runs = _run_compose_script(
        tmp_path=tmp_path,
        script_name=script_name,
        env_content=env_content,
    )
    assert res.returncode == 0, f"{case_name} ({script_name}) failed:\n{res.stdout}\n{res.stderr}"
    expected_runs = 2 if script_name == "scheduled-run-once.sh" else 1
    assert len(runs) == expected_runs, runs
    for run_cmd in runs:
        has_overlay = "docker-compose.github-app.yml" in run_cmd
        assert has_overlay is expect_overlay, f"{case_name} ({script_name}): {run_cmd}"


@requires_docker_compose
@pytest.mark.skipif(BASH_BIN is None, reason="requires bash")
@pytest.mark.parametrize("script_name", ["preflight-sync.sh", "scheduled-run-once.sh"])
def test_scripts_process_env_pem_triggers_overlay(tmp_path: Path, script_name: str) -> None:
    pem_file = tmp_path / "key.pem"
    pem_file.write_text("dummy\n", encoding="utf-8")

    res, runs = _run_compose_script(
        tmp_path=tmp_path,
        script_name=script_name,
        env_content="GITHUB_TOKEN=ghp_dummy\n",
        extra_env={"GITCORD_PEM_HOST": pem_file.as_posix()},
    )
    assert res.returncode == 0, f"{script_name} failed:\n{res.stdout}\n{res.stderr}"
    assert runs
    for run_cmd in runs:
        assert "docker-compose.github-app.yml" in run_cmd
