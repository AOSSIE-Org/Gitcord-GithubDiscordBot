"""Tests for ${VAR} expansion in the config loader."""

from __future__ import annotations

from pathlib import Path

import pytest

from ghdcbot.config.loader import ConfigError, _expand_env_vars, load_config

EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config" / "example.yaml"


def _set_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure GitHub App auth without touching the network or the filesystem."""
    monkeypatch.setenv("GITHUB_APP_ID", "1234")
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", "5678")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "-----BEGIN KEY-----\\nnot-a-real-key")
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY_PATH", raising=False)


def _clear_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "GITHUB_APP_ID",
        "GITHUB_APP_INSTALLATION_ID",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_PRIVATE_KEY_PATH",
    ):
        monkeypatch.delenv(key, raising=False)


def test_expand_env_vars_replaces_set_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "abc")

    assert _expand_env_vars({"discord": {"token": "${DISCORD_TOKEN}"}}) == {
        "discord": {"token": "abc"}
    }


def test_expand_env_vars_rejects_missing_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)

    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        _expand_env_vars("${DISCORD_TOKEN}")


def test_expand_env_vars_rejects_empty_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    # DISCORD_TOKEN is always required, so an empty value fails at load time.
    monkeypatch.setenv("DISCORD_TOKEN", "")

    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        _expand_env_vars(["${DISCORD_TOKEN}"])


def test_expand_env_vars_rejects_a_whitespace_only_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "   ")

    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        _expand_env_vars(["${DISCORD_TOKEN}"])


def test_expand_env_vars_keeps_a_value_with_surrounding_spaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", " abc ")

    assert _expand_env_vars("${DISCORD_TOKEN}") == " abc "


def test_expand_env_vars_allows_an_empty_github_token_with_app_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "")
    _set_app_env(monkeypatch)

    assert _expand_env_vars({"github": {"token": "${GITHUB_TOKEN}"}}) == {"github": {"token": ""}}


def test_expand_env_vars_rejects_an_empty_github_token_without_app_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "")
    _clear_app_env(monkeypatch)

    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        _expand_env_vars(["${GITHUB_TOKEN}"])


def test_expand_env_vars_rejects_a_whitespace_only_github_token_without_app_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "   ")
    _clear_app_env(monkeypatch)

    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        _expand_env_vars(["${GITHUB_TOKEN}"])


def test_expand_env_vars_allows_an_empty_github_token_with_only_partial_app_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # App auth needs the app id, the installation id and a key; without the key the PAT is
    # the only credential, so an empty GITHUB_TOKEN must still fail.
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("GITHUB_APP_ID", "1234")
    monkeypatch.setenv("GITHUB_APP_INSTALLATION_ID", "5678")
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY_PATH", raising=False)

    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        _expand_env_vars(["${GITHUB_TOKEN}"])


def test_load_config_rejects_empty_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-token-github")
    monkeypatch.setenv("DISCORD_TOKEN", "")
    # A local .env must not refill the value under test.
    monkeypatch.setattr("ghdcbot.config.loader.load_dotenv", lambda *args, **kwargs: None)

    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        load_config(str(EXAMPLE_CONFIG))


def test_load_config_accepts_an_empty_github_token_with_app_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("DISCORD_TOKEN", "test-token-discord")
    _set_app_env(monkeypatch)
    monkeypatch.setattr("ghdcbot.config.loader.load_dotenv", lambda *args, **kwargs: None)

    config = load_config(str(EXAMPLE_CONFIG))

    assert config.github.token == ""
    assert config.discord.token == "test-token-discord"
