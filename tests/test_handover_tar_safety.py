"""Regression tests for scripts/gitcord-handover tar safety validation (#279)."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HANDOVER_SCRIPT = REPO_ROOT / "scripts" / "gitcord-handover"


def _find_bash() -> str | None:
    if os.name == "nt":
        git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
        if git_bash.is_file():
            return str(git_bash)
        return None
    return shutil.which("bash")


BASH_BIN = _find_bash()


def _run_verify_tar_safe(archive: Path) -> subprocess.CompletedProcess[str]:
    assert BASH_BIN is not None
    script_posix = HANDOVER_SCRIPT.as_posix()
    archive_str = archive.as_posix()
    cmd = (
        f'source "{script_posix}" && '
        f'target="$(cygpath -u "{archive_str}" 2>/dev/null || printf "%s" "{archive_str}")" && '
        f'verify_tar_safe "$target"'
    )
    return subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _add_file(tf: tarfile.TarFile, name: str, data: bytes = b"ok\n") -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_verify_tar_safe_accepts_valid_archive(tmp_path: Path) -> None:
    archive = tmp_path / "valid.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        dir_info = tarfile.TarInfo(name="./volumes")
        dir_info.type = tarfile.DIRTYPE
        tf.addfile(dir_info)
        _add_file(tf, "./aossie.env")
        _add_file(tf, "./volumes/aossie-data.tgz")

    res = _run_verify_tar_safe(archive)
    assert res.returncode == 0, res.stderr


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
@pytest.mark.parametrize(
    "bad_name",
    [
        "../outside.txt",
        "sub/../../outside.txt",
        "./..",
        "dir/..",
        "..",
        "/etc/passwd",
    ],
)
def test_verify_tar_safe_rejects_path_traversal_and_absolute_paths(
    tmp_path: Path, bad_name: str
) -> None:
    archive = tmp_path / "traversal.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        _add_file(tf, bad_name)

    res = _run_verify_tar_safe(archive)
    assert res.returncode != 0
    assert "Unsafe path traversal" in res.stderr


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
@pytest.mark.parametrize(
    ("entry_name", "entry_type"),
    [
        ("bad_symlink", tarfile.SYMTYPE),
        ("bad_hardlink", tarfile.LNKTYPE),
        ("../bad_symlink", tarfile.SYMTYPE),
        ("bad_chr", tarfile.CHRTYPE),
        ("bad_blk", tarfile.BLKTYPE),
        ("bad_fifo", tarfile.FIFOTYPE),
    ],
)
def test_verify_tar_safe_rejects_non_regular_entries(
    tmp_path: Path, entry_name: str, entry_type: bytes
) -> None:
    archive = tmp_path / "special.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        _add_file(tf, "target.txt")
        info = tarfile.TarInfo(name=entry_name)
        info.type = entry_type
        if entry_type in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            info.linkname = "target.txt"
        elif entry_type in (tarfile.CHRTYPE, tarfile.BLKTYPE):
            info.devmajor = 1
            info.devminor = 3
        tf.addfile(info)

    res = _run_verify_tar_safe(archive)
    assert res.returncode != 0
    assert "Unsafe non-regular entry" in res.stderr


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_cmd_restore_rejects_unsafe_nested_volume_archive(tmp_path: Path) -> None:
    # Build a malicious inner volume archive containing a symlink.
    inner_bad = tmp_path / "aossie-data.tgz"
    with tarfile.open(inner_bad, "w:gz") as tf:
        _add_file(tf, "state.db")
        sym = tarfile.TarInfo(name="evil_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)

    inner_ok = tmp_path / "stability-data.tgz"
    with tarfile.open(inner_ok, "w:gz") as tf:
        _add_file(tf, "state.db")

    # Wrap in a valid outer handover archive.
    outer = tmp_path / "handover.tar.gz"
    with tarfile.open(outer, "w:gz") as tf:
        for fname in (
            "aossie.env",
            "stability-nexus.env",
            "config.yaml",
            "stability-nexus.yaml",
            "gitcordapp.pem",
        ):
            _add_file(tf, fname)
        tf.add(inner_bad, arcname="volumes/aossie-data.tgz")
        tf.add(inner_ok, arcname="volumes/stability-data.tgz")

    # Stub docker so cmd_restore passes need_docker() without a daemon.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_stub = bin_dir / "docker"
    docker_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    docker_stub.chmod(0o755)

    script_posix = HANDOVER_SCRIPT.as_posix()
    outer_str = outer.as_posix()
    bin_str = bin_dir.as_posix()
    cmd = (
        f'export PATH="$(cygpath -u "{bin_str}" 2>/dev/null || printf "%s" "{bin_str}"):$PATH" && '
        f'target="$(cygpath -u "{outer_str}" 2>/dev/null || printf "%s" "{outer_str}")" && '
        f'bash "{script_posix}" restore --force "$target"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode != 0
    assert "Unsafe non-regular entry" in res.stderr


def _build_valid_handover_archive(
    tmp_path: Path,
    *,
    aossie_env: str = "GITHUB_TOKEN=ghp_dummy\nDISCORD_TOKEN=discord_dummy\n",
) -> Path:
    inner_aossie = tmp_path / "aossie-data.tgz"
    with tarfile.open(inner_aossie, "w:gz") as tf:
        _add_file(tf, "state.db", b"aossie-db\n")

    inner_sn = tmp_path / "stability-data.tgz"
    with tarfile.open(inner_sn, "w:gz") as tf:
        _add_file(tf, "state.db", b"sn-db\n")

    outer = tmp_path / "handover.tar.gz"
    with tarfile.open(outer, "w:gz") as tf:
        _add_file(tf, "aossie.env", aossie_env.encode("utf-8"))
        _add_file(tf, "stability-nexus.env", b"GITHUB_TOKEN=ghp_sn\n")
        _add_file(tf, "config.yaml", b"org: AOSSIE-Org\n")
        _add_file(tf, "stability-nexus.yaml", b"org: StabilityNexus\n")
        _add_file(tf, "gitcordapp.pem", b"dummy-pem-key\n")
        _add_file(tf, "docker-compose.stability-nexus.yml", b"services: {}\n")
        tf.add(inner_aossie, arcname="volumes/aossie-data.tgz")
        tf.add(inner_sn, arcname="volumes/stability-data.tgz")
    return outer


def _setup_clean_clone_repo(
    tmp_path: Path,
    *,
    include_github_app_compose: bool = True,
) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(HANDOVER_SCRIPT, repo / "scripts" / "gitcord-handover")
    shutil.copy2(REPO_ROOT / "docker-compose.yml", repo / "docker-compose.yml")
    if include_github_app_compose:
        shutil.copy2(
            REPO_ROOT / "docker-compose.github-app.yml",
            repo / "docker-compose.github-app.yml",
        )
    return repo


def _write_handover_docker_stub(
    bin_dir: Path,
    event_log: Path,
    *,
    omit_pem_mount: bool = False,
    compose_json: str | None = None,
    compose_rc: int = 0,
) -> None:
    bin_dir.mkdir(exist_ok=True)
    docker_stub = bin_dir / "docker"
    if compose_json is not None:
        config_body = (
            f"      cat <<'JSON'\n{compose_json}\nJSON\n"
            f"      exit {compose_rc}\n"
        )
    elif omit_pem_mount:
        env_only = json.dumps(
            {
                "services": {
                    "bot": {
                        "environment": {
                            "GITHUB_APP_PRIVATE_KEY_PATH": "/secrets/gitcordapp.pem",
                        },
                        "volumes": [],
                    }
                }
            }
        )
        config_body = (
            f"      cat <<'JSON'\n{env_only}\nJSON\n"
            f"      exit {compose_rc}\n"
        )
    else:
        config_body = (
            '      PEM_JSON="${GITCORD_PEM_HOST}"\n'
            '      if command -v cygpath >/dev/null 2>&1; then\n'
            '        PEM_JSON="$(cygpath -m "$PEM_JSON" 2>/dev/null || printf "%s" "$PEM_JSON")"\n'
            '      fi\n'
            '      cat <<JSON\n'
            '{"services":{"bot":{"volumes":[{"type":"bind","source":"${PEM_JSON}","target":"/secrets/gitcordapp.pem","read_only":true}]}}}\n'
            'JSON\n'
            f"      exit {compose_rc}\n"
        )
    docker_stub.write_text(
        "#!/usr/bin/env bash\n"
        f'LOG="{event_log.as_posix()}"\n'
        'if [[ "${1:-}" == "info" ]]; then exit 0; fi\n'
        'if [[ "${1:-}" == "volume" && "${2:-}" == "inspect" ]]; then exit 1; fi\n'
        'if [[ "${1:-}" == "volume" && "${2:-}" == "create" ]]; then\n'
        '  echo "volume-create:$3" >>"$LOG"\n'
        '  exit 0\n'
        'fi\n'
        'if [[ "${1:-}" == "run" ]]; then\n'
        '  echo "volume-restore" >>"$LOG"\n'
        '  exit 0\n'
        'fi\n'
        'if [[ "${1:-}" == "ps" ]]; then\n'
        '  printf "a\\nb\\nc\\nd\\n"\n'
        '  exit 0\n'
        'fi\n'
        'if [[ "${1:-}" == "compose" ]]; then\n'
        '  case " $* " in\n'
        '    *" config "*)\n'
        '      if [[ ! -f .env ]]; then\n'
        '        echo "compose-config:missing-env" >>"$LOG"\n'
        '        echo "env file .env not found" >&2\n'
        '        exit 1\n'
        '      fi\n'
        '      echo "compose-config:has-env" >>"$LOG"\n'
        f"{config_body}"
        '      ;;\n'
        '    *" down "*)\n'
        '      echo "compose-down" >>"$LOG"\n'
        '      exit 0\n'
        '      ;;\n'
        '    *" up "*)\n'
        '      echo "compose-up" >>"$LOG"\n'
        '      exit 0\n'
        '      ;;\n'
        '  esac\n'
        'fi\n'
        'echo "unexpected:$*" >>"$LOG"\n'
        'exit 0\n',
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_cmd_restore_clean_clone_installs_env_before_compose_validation(tmp_path: Path) -> None:
    repo = _setup_clean_clone_repo(tmp_path)
    assert not (repo / ".env").exists()
    archive = _build_valid_handover_archive(tmp_path)
    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    _write_handover_docker_stub(bin_dir, event_log)
    pem_dest = tmp_path / "keys" / "gitcordapp.pem"

    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'export GITCORD_PEM_HOST="$(cygpath -u "{pem_dest.as_posix()}" 2>/dev/null || printf "%s" "{pem_dest.as_posix()}")" && '
        f'archive="$(cygpath -u "{archive.as_posix()}" 2>/dev/null || printf "%s" "{archive.as_posix()}")" && '
        f'bash "{(repo / "scripts" / "gitcord-handover").as_posix()}" restore --force "$archive"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert (repo / ".env").is_file()
    assert "GITHUB_TOKEN=ghp_dummy" in (repo / ".env").read_text(encoding="utf-8")
    assert "GITCORD_PEM_HOST=" in (repo / ".env").read_text(encoding="utf-8")
    assert pem_dest.is_file()

    events = event_log.read_text(encoding="utf-8").splitlines()
    assert "compose-config:missing-env" not in events
    first_config_idx = events.index("compose-config:has-env")
    first_restore_idx = events.index("volume-restore")
    assert first_config_idx < first_restore_idx, events


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_cmd_restore_pem_validation_fails_before_db_replacement(tmp_path: Path) -> None:
    repo = _setup_clean_clone_repo(tmp_path)
    archive = _build_valid_handover_archive(tmp_path)
    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    _write_handover_docker_stub(bin_dir, event_log, omit_pem_mount=True)
    pem_dest = tmp_path / "keys" / "gitcordapp.pem"

    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'export GITCORD_PEM_HOST="$(cygpath -u "{pem_dest.as_posix()}" 2>/dev/null || printf "%s" "{pem_dest.as_posix()}")" && '
        f'archive="$(cygpath -u "{archive.as_posix()}" 2>/dev/null || printf "%s" "{archive.as_posix()}")" && '
        f'bash "{(repo / "scripts" / "gitcord-handover").as_posix()}" restore --force "$archive"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode != 0
    assert "does not mount" in res.stderr
    assert "/secrets/gitcordapp.pem" in res.stderr

    events = event_log.read_text(encoding="utf-8").splitlines()
    assert "compose-config:has-env" in events
    assert "volume-restore" not in events
    assert "compose-down" not in events
    assert "compose-up" not in events


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_cmd_restore_missing_github_app_compose_fails_without_writing_env(tmp_path: Path) -> None:
    repo = _setup_clean_clone_repo(tmp_path, include_github_app_compose=False)
    archive = _build_valid_handover_archive(tmp_path)
    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    _write_handover_docker_stub(bin_dir, event_log)
    pem_dest = tmp_path / "keys" / "gitcordapp.pem"

    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'export GITCORD_PEM_HOST="$(cygpath -u "{pem_dest.as_posix()}" 2>/dev/null || printf "%s" "{pem_dest.as_posix()}")" && '
        f'archive="$(cygpath -u "{archive.as_posix()}" 2>/dev/null || printf "%s" "{archive.as_posix()}")" && '
        f'bash "{(repo / "scripts" / "gitcord-handover").as_posix()}" restore --force "$archive"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode != 0
    assert "Missing docker-compose.github-app.yml" in res.stderr
    assert not (repo / ".env").exists()
    assert not pem_dest.exists()
    events = event_log.read_text(encoding="utf-8").splitlines() if event_log.exists() else []
    assert "volume-restore" not in events


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
@pytest.mark.parametrize("pem_value", ["", "   "])
def test_start_stacks_rejects_empty_or_whitespace_pem_host(
    tmp_path: Path, pem_value: str
) -> None:
    repo = _setup_clean_clone_repo(tmp_path)
    assert (repo / "docker-compose.github-app.yml").is_file()
    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    _write_handover_docker_stub(bin_dir, event_log)

    proc_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"GITCORD_PEM_HOST", "GITHUB_APP_PRIVATE_KEY_PATH"}
    }
    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'source "{(repo / "scripts" / "gitcord-handover").as_posix()}" && '
        f'cd "{repo.as_posix()}" && '
        f'start_stacks "{pem_value}"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        env=proc_env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode != 0
    assert "GITCORD_PEM_HOST is not set" in res.stderr
    events = event_log.read_text(encoding="utf-8").splitlines() if event_log.exists() else []
    assert "compose-up" not in events


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
@pytest.mark.parametrize(
    ("case_name", "payload", "compose_rc", "expect_ok"),
    [
        (
            "valid_ro_bind_mount",
            json.dumps(
                {
                    "services": {
                        "bot": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/tmp/expected.pem",
                                    "target": "/secrets/gitcordapp.pem",
                                    "read_only": True,
                                }
                            ]
                        }
                    }
                }
            ),
            0,
            True,
        ),
        (
            "env_only_empty_volumes",
            json.dumps(
                {
                    "services": {
                        "bot": {
                            "environment": {
                                "GITHUB_APP_PRIVATE_KEY_PATH": "/secrets/gitcordapp.pem"
                            },
                            "volumes": [],
                        }
                    }
                }
            ),
            0,
            False,
        ),
        (
            "missing_bot_service",
            json.dumps({"services": {}}),
            0,
            False,
        ),
        (
            "missing_volumes",
            json.dumps({"services": {"bot": {}}}),
            0,
            False,
        ),
        (
            "wrong_target",
            json.dumps(
                {
                    "services": {
                        "bot": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/tmp/expected.pem",
                                    "target": "/secrets/other.pem",
                                    "read_only": True,
                                }
                            ]
                        }
                    }
                }
            ),
            0,
            False,
        ),
        (
            "wrong_source",
            json.dumps(
                {
                    "services": {
                        "bot": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/tmp/other.pem",
                                    "target": "/secrets/gitcordapp.pem",
                                    "read_only": True,
                                }
                            ]
                        }
                    }
                }
            ),
            0,
            False,
        ),
        (
            "writable_mount",
            json.dumps(
                {
                    "services": {
                        "bot": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/tmp/expected.pem",
                                    "target": "/secrets/gitcordapp.pem",
                                    "read_only": False,
                                }
                            ]
                        }
                    }
                }
            ),
            0,
            False,
        ),
        (
            "non_bind_mount",
            json.dumps(
                {
                    "services": {
                        "bot": {
                            "volumes": [
                                {
                                    "type": "volume",
                                    "source": "/tmp/expected.pem",
                                    "target": "/secrets/gitcordapp.pem",
                                    "read_only": True,
                                }
                            ]
                        }
                    }
                }
            ),
            0,
            False,
        ),
        (
            "mount_only_on_other_service",
            json.dumps(
                {
                    "services": {
                        "bot": {"volumes": []},
                        "sync-scheduler": {
                            "volumes": [
                                {
                                    "type": "bind",
                                    "source": "/tmp/expected.pem",
                                    "target": "/secrets/gitcordapp.pem",
                                    "read_only": True,
                                }
                            ]
                        },
                    }
                }
            ),
            0,
            False,
        ),
        ("invalid_json", "{not-json", 0, False),
        ("compose_failure", "{}", 1, False),
    ],
)
def test_require_aossie_pem_mount_validates_structured_json(
    tmp_path: Path,
    case_name: str,
    payload: str,
    compose_rc: int,
    expect_ok: bool,
) -> None:
    repo = _setup_clean_clone_repo(tmp_path)
    (repo / ".env").write_text("GITHUB_TOKEN=ghp_dummy\n", encoding="utf-8")
    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    if case_name == "valid_ro_bind_mount":
        expected_arg = (tmp_path / "expected.pem").as_posix()
        payload = json.dumps(
            {
                "services": {
                    "bot": {
                        "volumes": [
                            {
                                "type": "bind",
                                "source": expected_arg,
                                "target": "/secrets/gitcordapp.pem",
                                "read_only": True,
                            }
                        ]
                    }
                }
            }
        )
    else:
        expected_arg = "/tmp/expected.pem"
    _write_handover_docker_stub(
        bin_dir,
        event_log,
        compose_json=payload,
        compose_rc=compose_rc,
    )
    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'source "{(repo / "scripts" / "gitcord-handover").as_posix()}" && '
        f'cd "{repo.as_posix()}" && '
        f'require_aossie_pem_mount "{expected_arg}"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if expect_ok:
        assert res.returncode == 0, f"{case_name} failed: {res.stderr}"
    else:
        assert res.returncode != 0, f"{case_name} unexpectedly passed"


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_cmd_restore_rejects_pat_only_bundle_missing_pem(tmp_path: Path) -> None:
    repo = _setup_clean_clone_repo(tmp_path)
    inner_aossie = tmp_path / "aossie-data.tgz"
    with tarfile.open(inner_aossie, "w:gz") as tf:
        _add_file(tf, "state.db", b"aossie-db\n")
    inner_sn = tmp_path / "stability-data.tgz"
    with tarfile.open(inner_sn, "w:gz") as tf:
        _add_file(tf, "state.db", b"sn-db\n")

    archive = tmp_path / "pat-only-handover.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        _add_file(tf, "aossie.env", b"GITHUB_TOKEN=ghp_dummy\nDISCORD_TOKEN=discord_dummy\n")
        _add_file(tf, "stability-nexus.env", b"GITHUB_TOKEN=ghp_sn\n")
        _add_file(tf, "config.yaml", b"org: AOSSIE-Org\n")
        _add_file(tf, "stability-nexus.yaml", b"org: StabilityNexus\n")
        _add_file(tf, "docker-compose.stability-nexus.yml", b"services: {}\n")
        tf.add(inner_aossie, arcname="volumes/aossie-data.tgz")
        tf.add(inner_sn, arcname="volumes/stability-data.tgz")

    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    _write_handover_docker_stub(bin_dir, event_log)

    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'archive="$(cygpath -u "{archive.as_posix()}" 2>/dev/null || printf "%s" "{archive.as_posix()}")" && '
        f'bash "{(repo / "scripts" / "gitcord-handover").as_posix()}" restore --force "$archive"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode != 0
    assert "missing gitcordapp.pem" in res.stderr
    assert not (repo / ".env").exists()
    events = event_log.read_text(encoding="utf-8").splitlines() if event_log.exists() else []
    assert "volume-restore" not in events
    assert "compose-up" not in events


@pytest.mark.skipif(BASH_BIN is None or shutil.which("tar") is None, reason="requires bash and tar")
def test_cmd_restore_rejects_whitespace_pem_host(tmp_path: Path) -> None:
    repo = _setup_clean_clone_repo(tmp_path)
    archive = _build_valid_handover_archive(tmp_path)
    event_log = tmp_path / "events.log"
    bin_dir = tmp_path / "bin"
    _write_handover_docker_stub(bin_dir, event_log)

    cmd = (
        f'export PATH="$(cygpath -u "{bin_dir.as_posix()}" 2>/dev/null || printf "%s" "{bin_dir.as_posix()}"):$PATH" && '
        f'export GITCORD_PEM_HOST="   " && '
        f'archive="$(cygpath -u "{archive.as_posix()}" 2>/dev/null || printf "%s" "{archive.as_posix()}")" && '
        f'bash "{(repo / "scripts" / "gitcord-handover").as_posix()}" restore --force "$archive"'
    )
    res = subprocess.run(
        [BASH_BIN, "-c", cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res.returncode != 0
    assert "AOSSIE handover requires GitHub App auth" in res.stderr
    assert not (repo / ".env").exists()
    events = event_log.read_text(encoding="utf-8").splitlines() if event_log.exists() else []
    assert "volume-restore" not in events
    assert "compose-up" not in events
