"""Security and cycle-safety tests for YAML !include in config.loader."""

from __future__ import annotations

from pathlib import Path

import pytest

from ghdcbot.config.loader import _load_yaml
from ghdcbot.core.errors import ConfigError


def test_include_allows_nested_relative_paths_within_root(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    sub_dir = cfg_dir / "sub"
    sub_dir.mkdir(parents=True)

    (cfg_dir / "shared.yaml").write_text("value: 42\n", encoding="utf-8")
    (sub_dir / "nested.yaml").write_text("shared: !include ../shared.yaml\n", encoding="utf-8")
    main = cfg_dir / "config.yaml"
    main.write_text("nested: !include sub/nested.yaml\n", encoding="utf-8")

    data = _load_yaml(main)
    assert data == {"nested": {"shared": {"value": 42}}}


def test_include_rejects_parent_directory_traversal(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    outside = tmp_path / "secret.yaml"
    outside.write_text("token: secret\n", encoding="utf-8")

    main = cfg_dir / "config.yaml"
    main.write_text("leak: !include ../secret.yaml\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="escapes config directory"):
        _load_yaml(main)


def test_include_rejects_absolute_paths(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    target = cfg_dir / "other.yaml"
    target.write_text("x: 1\n", encoding="utf-8")

    main = cfg_dir / "config.yaml"
    main.write_text(f"abs: !include '{target.resolve().as_posix()}'\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="must be relative"):
        _load_yaml(main)


@pytest.mark.parametrize(
    "yaml_body",
    [
        'empty: !include ""\n',
        'spaces: !include "   "\n',
        "mapping: !include {a: 1}\n",
    ],
)
def test_include_rejects_empty_or_non_scalar_values(tmp_path: Path, yaml_body: str) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    main = cfg_dir / "config.yaml"
    main.write_text(yaml_body, encoding="utf-8")

    with pytest.raises(ConfigError):
        _load_yaml(main)


def test_include_rejects_self_cycle(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    main = cfg_dir / "config.yaml"
    main.write_text("self: !include config.yaml\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="Circular !include"):
        _load_yaml(main)


def test_include_rejects_mutual_cycle(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    a = cfg_dir / "a.yaml"
    b = cfg_dir / "b.yaml"
    a.write_text("b: !include b.yaml\n", encoding="utf-8")
    b.write_text("a: !include a.yaml\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="Circular !include"):
        _load_yaml(a)


def test_include_rejects_symlink_escape(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("secret: yes\n", encoding="utf-8")
    link = cfg_dir / "escape.yaml"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation not permitted in this environment: {exc}")

    main = cfg_dir / "config.yaml"
    main.write_text("leak: !include escape.yaml\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="escapes config directory"):
        _load_yaml(main)
