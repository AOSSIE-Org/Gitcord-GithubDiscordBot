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


@pytest.mark.parametrize(
    "example_rel",
    [
        "config/examples/aussie.yaml",
        "config/examples/aussie-first-sync.yaml",
    ],
)
def test_shipped_example_configs_with_parent_include_load(example_rel: str) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    data = _load_yaml(repo_root / example_rel)
    assert isinstance(data, dict)
    assert "github" in data
    assert "repos" in data["github"]


def test_include_preserves_whitespace_in_filename(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / " repos.yaml").write_text("source: spaced\n", encoding="utf-8")
    (cfg_dir / "repos.yaml").write_text("source: trimmed\n", encoding="utf-8")

    main = cfg_dir / "config.yaml"
    main.write_text("inc: !include ' repos.yaml'\n", encoding="utf-8")

    data = _load_yaml(main)
    assert data == {"inc": {"source": "spaced"}}


def test_symlinked_entry_config_resolves_includes_relative_to_entry_dir(tmp_path: Path) -> None:
    live_dir = tmp_path / "live"
    shared_dir = tmp_path / "shared"
    live_dir.mkdir()
    shared_dir.mkdir()
    (shared_dir / "base.yaml").write_text("repos: !include repos.yaml\n", encoding="utf-8")
    (live_dir / "repos.yaml").write_text("items: [a]\n", encoding="utf-8")
    entry = live_dir / "main.yaml"
    try:
        entry.symlink_to(shared_dir / "base.yaml")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlink creation not permitted in this environment: {exc}")

    data = _load_yaml(entry)
    assert data == {"repos": {"items": ["a"]}}


def test_load_yaml_rechecks_containment_when_included_file_swapped_for_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ghdcbot.config import loader as loader_mod

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    outside = tmp_path / "secret.yaml"
    outside.write_text("secret: yes\n", encoding="utf-8")
    target = cfg_dir / "inc.yaml"
    target.write_text("ok: true\n", encoding="utf-8")
    main = cfg_dir / "config.yaml"
    main.write_text("inc: !include inc.yaml\n", encoding="utf-8")

    orig_read = loader_mod._read_yaml_text_confined

    def _swap_before_read(config_path: Path, *, resolved_root: Path, enforce_containment: bool) -> str:
        if enforce_containment and config_path == target.resolve():
            target.unlink()
            try:
                target.symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                pytest.skip(f"Symlink creation not permitted in this environment: {exc}")
        return orig_read(config_path, resolved_root=resolved_root, enforce_containment=enforce_containment)

    monkeypatch.setattr(loader_mod, "_read_yaml_text_confined", _swap_before_read)
    with pytest.raises(ConfigError):
        _load_yaml(main)


@pytest.mark.parametrize("bad_include", ["\\cfg\\other.yaml", "C:other.yaml", "C:\\cfg\\other.yaml"])
def test_include_rejects_windows_rooted_and_drive_paths(tmp_path: Path, bad_include: str) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "other.yaml").write_text("x: 1\n", encoding="utf-8")
    main = cfg_dir / "config.yaml"
    main.write_text(f"inc: !include '{bad_include}'\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="must be relative"):
        _load_yaml(main)


def test_include_long_cycle_raises_config_error_not_recursion_error(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    ring_size = 130
    for i in range(ring_size):
        nxt = (i + 1) % ring_size
        (cfg_dir / f"f{i}.yaml").write_text(f"next: !include f{nxt}.yaml\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="depth exceeds|Circular !include"):
        _load_yaml(cfg_dir / "f0.yaml")


def test_load_yaml_translates_resolve_runtime_error_to_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ghdcbot.config import loader as loader_mod

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    main = cfg_dir / "config.yaml"
    main.write_text("x: 1\n", encoding="utf-8")

    monkeypatch.setattr(
        loader_mod.Path,
        "resolve",
        lambda self, *a, **kw: (_ for _ in ()).throw(RuntimeError("Symlink loop")),
    )
    with pytest.raises(ConfigError, match="Failed to resolve config path"):
        _load_yaml(main)


def test_include_embedded_nul_and_invalid_utf8_raise_config_error(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()

    nul_main = cfg_dir / "nul.yaml"
    nul_main.write_text('inc: !include "bad\\0file.yaml"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="Failed to resolve included config path"):
        _load_yaml(nul_main)

    bad_utf8 = cfg_dir / "bad_utf8.yaml"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(ConfigError, match="Failed to read config file"):
        _load_yaml(bad_utf8)
