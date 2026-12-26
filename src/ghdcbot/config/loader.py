from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import ValidationError

from ghdcbot.config.models import BotConfig, RemoteConfigSettings
from ghdcbot.config.remote import (
    CACHE_FILENAME,
    CACHE_META_FILENAME,
    apply_bootstrap_overlays,
    fetch_remote_config_yaml,
)
from ghdcbot.core.errors import ConfigError

logger = logging.getLogger(__name__)

_ACTIVE_CONFIG: BotConfig | None = None
_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")


class _ConfigLoader(yaml.SafeLoader):
    """YAML loader with !include relative to the config file directory."""

    def __init__(
        self,
        stream,
        *,
        config_dir: Path,
        root_dir: Path,
        include_stack: frozenset[Path],
    ) -> None:
        super().__init__(stream)
        self.config_dir = config_dir
        self.root_dir = root_dir
        self.include_stack = include_stack


def _construct_include(loader: _ConfigLoader, node: yaml.Node) -> Any:
    relative = loader.construct_scalar(node)
    if not isinstance(relative, str) or not relative.strip():
        raise ConfigError("!include requires a non-empty relative file path")
    if Path(relative).is_absolute():
        raise ConfigError(f"!include must be a relative path: {relative}")
    include_path = (loader.config_dir / relative).resolve()
    if not include_path.is_relative_to(loader.root_dir):
        raise ConfigError(f"Included config file is outside the config directory: {relative}")
    if include_path in loader.include_stack:
        raise ConfigError(f"Circular !include detected: {relative}")
    if not include_path.is_file():
        raise ConfigError(f"Included config file does not exist: {relative}")
    return _load_yaml(
        include_path,
        root_dir=loader.root_dir,
        include_stack=loader.include_stack | {include_path},
    )


_ConfigLoader.add_constructor("!include", _construct_include)


def _sanitize_windows_yaml_paths(content: str) -> str:
    """Escape unescaped backslashes in double-quoted Windows paths in YAML content.

    On Windows, absolute paths like "C:\\Users\\..." or relative paths like ".\\data"
    contain backslashes. In YAML double-quoted scalars, unescaped backslashes are
    treated as escape sequences (e.g. \\U, \\t, \\n), which causes YAML ScannerErrors
    (such as expected escape sequence of 8 hexadecimal numbers for \\Users).
    This pre-processes Windows paths inside double quotes so backslashes are preserved.
    """
    def _fix_windows_path(match: re.Match[str]) -> str:
        inner = match.group(1)
        if "\\" in inner:
            fixed = re.sub(
                r"\\+",
                lambda m: m.group(0) + ("\\" if len(m.group(0)) % 2 == 1 else ""),
                inner,
            )
            return f'"{fixed}"'
        return match.group(0)

    pattern = r'"([a-zA-Z]:\\[^"\r\n]*|\.{1,2}\\[^"\r\n]*)"'
    return re.sub(pattern, _fix_windows_path, content)


def _load_yaml(
    config_path: Path,
    *,
    root_dir: Path | None = None,
    include_stack: frozenset[Path] = frozenset(),
) -> Any:
    config_path = Path(config_path)
    config_dir = config_path.parent
    # Everything a config file pulls in through !include has to stay inside the
    # directory of the config file the caller named. Without that boundary an
    # include could walk out with `../` or an absolute path and read any file
    # the process can reach.
    if root_dir is None:
        root_dir = config_dir.resolve()
    if not include_stack:
        include_stack = frozenset({config_path.resolve()})

    class Loader(_ConfigLoader):
        def __init__(self, stream) -> None:
            super().__init__(
                stream,
                config_dir=config_dir,
                root_dir=root_dir,
                include_stack=include_stack,
            )

    try:
        content = config_path.read_text(encoding="utf-8")
        sanitized = _sanitize_windows_yaml_paths(content)
        # Loader subclasses yaml.SafeLoader; !include only resolves relative paths.
        return yaml.load(sanitized, Loader=Loader)  # nosec B506
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Failed to read config file: {config_path}") from exc
    except RecursionError as exc:
        # A chain long enough to exhaust the interpreter stack never reaches the
        # repeated-file check in _construct_include, so it has to be caught here.
        raise ConfigError(f"!include chain is too deep or circular: {config_path}") from exc


def _load_yaml_mapping(path: Path) -> dict[str, Any]:
    raw = _load_yaml(path)
    if raw is None:
        raise ConfigError(f"Config file is empty: {path}")
    if not isinstance(raw, dict):
        raise ConfigError(f"Config file must be a YAML mapping: {path}")
    return raw


def _write_remote_cache(
    data_dir: str,
    remote_data: dict[str, Any],
    *,
    source: str,
    sha: str | None,
) -> None:
    cache_dir = Path(data_dir)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = cache_dir / CACHE_FILENAME
        meta_path = cache_dir / CACHE_META_FILENAME
        with cache_path.open("w", encoding="utf-8") as handle:
            yaml.safe_dump(remote_data, handle, sort_keys=False, allow_unicode=True)
        with meta_path.open("w", encoding="utf-8") as handle:
            yaml.safe_dump({"source": source, "sha": sha}, handle, sort_keys=False)
    except OSError as exc:
        logger.warning(
            "Failed to write remote config cache",
            extra={"data_dir": data_dir, "error": str(exc)},
        )


def _read_remote_cache(data_dir: str) -> tuple[dict[str, Any], str | None, str | None] | None:
    cache_path = Path(data_dir) / CACHE_FILENAME
    if not cache_path.is_file():
        return None
    try:
        data = _load_yaml_mapping(cache_path)
    except ConfigError:
        return None
    source = None
    sha = None
    meta_path = Path(data_dir) / CACHE_META_FILENAME
    if meta_path.is_file():
        try:
            meta = _load_yaml_mapping(meta_path)
            source = meta.get("source") if isinstance(meta.get("source"), str) else None
            sha = meta.get("sha") if isinstance(meta.get("sha"), str) else None
        except ConfigError:
            pass
    return data, source, sha


def _resolve_remote_settings(bootstrap: dict[str, Any]) -> RemoteConfigSettings | None:
    raw = bootstrap.get("remote_config")
    if raw is None:
        return None
    try:
        return RemoteConfigSettings.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid remote_config: {exc}") from exc

def _merge_remote_into_bootstrap(
    bootstrap: dict[str, Any], *, write_cache: bool = True
) -> dict[str, Any]:
    settings = _resolve_remote_settings(bootstrap)
    if settings is None or not settings.enabled:
        return bootstrap

    data_dir = ""
    runtime = bootstrap.get("runtime")
    if isinstance(runtime, dict):
        data_dir = str(runtime.get("data_dir") or "")

    api_base = "https://api.github.com"
    github = bootstrap.get("github")
    if isinstance(github, dict) and github.get("api_base"):
        api_base = str(github["api_base"]).rstrip("/")

    configured_token = (
        str(github.get("token") or "").strip()
        if isinstance(github, dict)
        else ""
    )
    pat = configured_token or (os.getenv("GITHUB_TOKEN") or "").strip()
    try:
        fetched = fetch_remote_config_yaml(
            owner=settings.owner.strip(),
            repo=settings.repo.strip(),
            path=settings.path.strip(),
            ref=(settings.ref.strip() if settings.ref else None),
            api_base=api_base,
            pat=pat,
        )

        if data_dir and write_cache:
            _write_remote_cache(
                data_dir,
                fetched.data,
                source=fetched.source,
                sha=fetched.sha,
            )

        logger.info(
            "Loaded remote config from %s%s",
            fetched.source,
            f" sha={fetched.sha}" if fetched.sha else "",
        )

        remote_data = fetched.data

    except (ConfigError, RuntimeError) as fetch_exc:
        if not data_dir:
            raise ConfigError(
                f"Unable to fetch remote config: {fetch_exc}"
            ) from fetch_exc

        cached = _read_remote_cache(data_dir)

        if cached is None:
            raise ConfigError(
                f"{fetch_exc} No local remote_config_cache.yaml under {data_dir}."
            ) from fetch_exc

        remote_data, source, sha = cached

        logger.warning(
            "Remote config fetch failed; using cached config",
            extra={
                "error": str(fetch_exc),
                "cache_source": source,
                "cache_sha": sha,
                "data_dir": data_dir,
            },
        )

    remote_expanded = _expand_env_vars(remote_data)
    return apply_bootstrap_overlays(remote_expanded, bootstrap)
def load_config(path: str, *, write_remote_cache: bool = True) -> BotConfig:
    """Load, merge and validate the config.

    ``write_remote_cache=False`` still fetches remote config (and still falls back to
    the cached copy) but never rewrites that cache, for read-only callers.
    """
    load_dotenv()
    config_path = Path(path)
    if not config_path.exists() or not config_path.is_file():
        raise ConfigError(f"Config file does not exist: {path}")

    bootstrap_raw = _load_yaml_mapping(config_path)
    bootstrap = _expand_env_vars(bootstrap_raw)
    raw = _merge_remote_into_bootstrap(bootstrap, write_cache=write_remote_cache)

    try:
        config = BotConfig.model_validate(raw)
        global _ACTIVE_CONFIG
        _ACTIVE_CONFIG = config
        return config
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration: {exc}") from exc


def get_active_config() -> BotConfig | None:
    """Return the last loaded config for adapter access."""
    return _ACTIVE_CONFIG


def _expand_env_vars(value: Any) -> Any:
    """Recursively expand ${VAR} in strings using environment variables."""
    if isinstance(value, dict):
        return {key: _expand_env_vars(val) for key, val in value.items()}
    if isinstance(value, list):
        return [_expand_env_vars(item) for item in value]
    if isinstance(value, str):
        return _ENV_PATTERN.sub(_replace_env_var, value)
    return value


# ``github.token`` is optional when the bot runs as a GitHub App, and the shipped configs
# still reference ``${GITHUB_TOKEN}``, so an empty value is allowed for this key alone when
# the App env vars are complete. Every other reference must resolve to a real value.
_APP_AUTH_OPTIONAL_ENV_VARS = frozenset({"GITHUB_TOKEN"})


def _replace_env_var(match: re.Match[str]) -> str:
    env_key = match.group(1)
    env_value = os.getenv(env_key)
    if env_value is not None and env_value.strip():
        return env_value
    if env_key in _APP_AUTH_OPTIONAL_ENV_VARS and _github_app_auth_configured():
        return ""
    raise ConfigError(f"Missing required environment variable: {env_key}")


def _github_app_auth_configured() -> bool:
    """Return True when the env holds everything GitHub App auth needs.

    Mirrors the checks in ``ghdcbot.adapters.github.app_auth`` without building a provider,
    so config expansion stays free of side effects.
    """
    app_id = (os.getenv("GITHUB_APP_ID") or "").strip()
    installation_id = (os.getenv("GITHUB_APP_INSTALLATION_ID") or "").strip()
    if not app_id or not installation_id:
        return False
    if (os.getenv("GITHUB_APP_PRIVATE_KEY") or "").strip():
        return True
    key_path = (os.getenv("GITHUB_APP_PRIVATE_KEY_PATH") or "").strip()
    return bool(key_path) and Path(key_path).is_file()
