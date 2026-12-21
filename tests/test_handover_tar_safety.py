"""Regression tests for scripts/gitcord-handover tar safety validation (#279)."""

from __future__ import annotations

import io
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
