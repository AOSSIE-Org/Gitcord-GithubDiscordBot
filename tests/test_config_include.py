from pathlib import Path

import pytest

from ghdcbot.config.loader import _load_yaml
from ghdcbot.core.errors import ConfigError


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_include_resolves_relative_to_the_including_file(tmp_path: Path) -> None:
    _write(tmp_path / "nested" / "inner.yaml", "value: 2\n")
    _write(tmp_path / "nested" / "outer.yaml", "inner: !include inner.yaml\n")
    config = _write(tmp_path / "config.yaml", "nested: !include nested/outer.yaml\n")

    assert _load_yaml(config) == {"nested": {"inner": {"value": 2}}}


def test_include_rejects_parent_traversal(tmp_path: Path) -> None:
    _write(tmp_path / "secret.yaml", "token: nope\n")
    config = _write(tmp_path / "config" / "config.yaml", "x: !include ../secret.yaml\n")

    with pytest.raises(ConfigError, match="outside the config directory"):
        _load_yaml(config)


def test_include_rejects_absolute_path(tmp_path: Path) -> None:
    secret = _write(tmp_path / "secret.yaml", "token: nope\n")
    config = _write(tmp_path / "config" / "config.yaml", f"x: !include {secret}\n")

    with pytest.raises(ConfigError, match="relative path"):
        _load_yaml(config)


def test_include_rejects_symlink_escape(tmp_path: Path) -> None:
    secret = _write(tmp_path / "secret.yaml", "token: nope\n")
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    try:
        (config_dir / "link.yaml").symlink_to(secret)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows requires privileges to create symbolic links")
        raise
    config = _write(config_dir / "config.yaml", "x: !include link.yaml\n")

    with pytest.raises(ConfigError, match="outside the config directory"):
        _load_yaml(config)


def test_include_rejects_empty_value(tmp_path: Path) -> None:
    config = _write(tmp_path / "config.yaml", 'x: !include ""\n')

    with pytest.raises(ConfigError, match="non-empty"):
        _load_yaml(config)


def test_include_rejects_circular_chain(tmp_path: Path) -> None:
    _write(tmp_path / "a.yaml", "b: !include b.yaml\n")
    _write(tmp_path / "b.yaml", "a: !include a.yaml\n")

    with pytest.raises(ConfigError, match="Circular"):
        _load_yaml(tmp_path / "a.yaml")


def test_include_chain_that_exhausts_the_stack_raises_config_error(tmp_path: Path) -> None:
    # A circular chain is caught by the repeated-file check, but a long enough
    # chain of distinct files runs out of interpreter stack before it gets there.
    depth = 2000
    for index in range(depth):
        _write(tmp_path / f"part{index}.yaml", f"next: !include part{index + 1}.yaml\n")
    _write(tmp_path / f"part{depth}.yaml", "value: 1\n")
    config = _write(tmp_path / "config.yaml", "root: !include part0.yaml\n")

    with pytest.raises(ConfigError, match="too deep or circular"):
        _load_yaml(config)
