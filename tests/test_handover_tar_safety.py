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
    "link_type",
    [tarfile.SYMTYPE, tarfile.LNKTYPE],
)
def test_verify_tar_safe_rejects_symlinks_and_hardlinks(
    tmp_path: Path, link_type: bytes
) -> None:
    archive = tmp_path / "link.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        _add_file(tf, "target.txt")
        info = tarfile.TarInfo(name="bad_link")
        info.type = link_type
        info.linkname = "target.txt"
        tf.addfile(info)

    res = _run_verify_tar_safe(archive)
    assert res.returncode != 0
    assert "Unsafe symlink/hardlink" in res.stderr
