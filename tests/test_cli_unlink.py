"""CLI unlink command exit status."""

import sys
from pathlib import Path

import pytest
import yaml

from ghdcbot.cli import main


def test_unlink_without_verified_link_exits_nonzero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("DISCORD_TOKEN", "x")
    example = Path(__file__).parents[1] / "config" / "example.yaml"
    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    data["runtime"]["data_dir"] = str(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["ghdcbot", "--config", str(config), "unlink", "--discord-user-id", "1"]
    )

    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code == 1
    assert "No verified identity link found" in capsys.readouterr().out
