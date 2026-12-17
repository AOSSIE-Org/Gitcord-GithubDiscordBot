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
_LAST_REMOTE_FETCH_WARNING: str | None = None
_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")


def get_last_remote_fetch_warning() -> str | None:
    """Return any remote-config fetch fallback warning from the last load_config call."""
    return _LAST_REMOTE_FETCH_WARNING


class OfflineRemoteConfigUnavailableError(ConfigError):
    """Raised when offline config loading is requested and no cached remote config exists."""


class _ConfigLoader(yaml.SafeLoader):
    """YAML loader with !include relative to the config file directory."""

    def __init__(self, stream, *, config_dir: Path) -> None:
        super().__init__(stream)
        self.config_dir = config_dir


def _construct_include(loader: _ConfigLoader, node: yaml.Node) -> Any:
    relative = loader.construct_scalar(node)
    include_path = (loader.config_dir / relative).resolve()
    if not include_path.is_file():
        raise ConfigError(f"Included config file does not exist: {relative}")
    return _load_yaml(include_path)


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


def _load_yaml(config_path: Path) -> Any:
    config_dir = config_path.parent

    class Loader(_ConfigLoader):
        def __init__(self, stream) -> None:
            super().__init__(stream, config_dir=config_dir)

    try:
        content = config_path.read_text(encoding="utf-8")
        sanitized = _sanitize_windows_yaml_paths(content)
        # Loader subclasses yaml.SafeLoader; !include only resolves relative paths.
        return yaml.load(sanitized, Loader=Loader)  # nosec B506
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse YAML: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"Failed to read config file: {config_path}") from exc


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


def _normalize_remote_source_key(raw: str) -> tuple[str, str, str]:
    """Normalize owner and repository case-insensitively while keeping path/ref case-sensitive."""
    parts = raw.strip().split("/", 2)
    if len(parts) < 3:
        return (raw.strip(), "", "")
    return (parts[0].lower(), parts[1].lower(), parts[2])


def _ensure_matching_cache_source(
    source: str | None,
    expected_source: str,
    data_dir: str,
    *,
    offline: bool,
    cause: Exception | None = None,
) -> None:
    if (
        source
        and "/" in source.strip()
        and _normalize_remote_source_key(source) != _normalize_remote_source_key(expected_source)
    ):
        msg = (
            f"Cached remote config source {source!r} does not match configured "
            f"{expected_source!r} under {data_dir}."
        )
        if offline:
            raise OfflineRemoteConfigUnavailableError(msg)
        if cause is not None:
            raise ConfigError(f"{cause} {msg}") from cause
        raise ConfigError(msg)


def _merge_remote_into_bootstrap(
    bootstrap: dict[str, Any], *, offline_remote_only: bool = False
) -> dict[str, Any]:
    global _LAST_REMOTE_FETCH_WARNING
    _LAST_REMOTE_FETCH_WARNING = None
    settings = _resolve_remote_settings(bootstrap)
    if settings is None or not settings.enabled:
        return bootstrap

    data_dir = ""
    runtime = bootstrap.get("runtime")
    if isinstance(runtime, dict):
        raw_data_dir = runtime.get("data_dir")
        if raw_data_dir:
            data_dir = str(_expand_env_vars(str(raw_data_dir)))

    expected_source = f"{settings.owner.strip()}/{settings.repo.strip()}/{settings.path.strip()}"
    if settings.ref and settings.ref.strip():
        expected_source = f"{expected_source}@{settings.ref.strip()}"

    if offline_remote_only:
        cached = _read_remote_cache(data_dir) if data_dir else None
        if cached is None:
            raise OfflineRemoteConfigUnavailableError(
                f"Remote config is enabled, offline mode is active, and no local "
                f"{CACHE_FILENAME} exists under {data_dir or '<unset>'}."
            )
        remote_data, source, sha = cached
        _ensure_matching_cache_source(source, expected_source, data_dir, offline=True)
        logger.info(
            "Loaded cached remote config offline (source=%s%s)",
            source,
            f", sha={sha}" if sha else "",
        )
        return apply_bootstrap_overlays(remote_data, bootstrap)

    api_base = "https://api.github.com"
    github = bootstrap.get("github")
    if isinstance(github, dict) and github.get("api_base"):
        api_base = str(github["api_base"]).rstrip("/")

    pat = (os.getenv("GITHUB_TOKEN") or "").strip()

    try:
        fetched = fetch_remote_config_yaml(
            owner=settings.owner.strip(),
            repo=settings.repo.strip(),
            path=settings.path.strip(),
            ref=(settings.ref.strip() if settings.ref else None),
            api_base=api_base,
            pat=pat,
        )
        if data_dir:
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
        return apply_bootstrap_overlays(fetched.data, bootstrap)
    except ConfigError as fetch_exc:
        if not data_dir:
            raise
        cached = _read_remote_cache(data_dir)
        if cached is None:
            raise ConfigError(
                f"{fetch_exc} No local remote_config_cache.yaml under {data_dir}."
            ) from fetch_exc
        remote_data, source, sha = cached
        _ensure_matching_cache_source(source, expected_source, data_dir, offline=False, cause=fetch_exc)
        _LAST_REMOTE_FETCH_WARNING = (
            f"Remote config fetch failed ({fetch_exc}); using cached {source or CACHE_FILENAME}."
        )
        logger.warning(
            "Remote config fetch failed; using cached config",
            extra={
                "error": str(fetch_exc),
                "cache_source": source,
                "cache_sha": sha,
                "data_dir": data_dir,
            },
        )
        return apply_bootstrap_overlays(remote_data, bootstrap)


def load_config(path: str, *, offline_remote_only: bool = False) -> BotConfig:
    load_dotenv()
    config_path = Path(path)
    if not config_path.exists() or not config_path.is_file():
        raise ConfigError(f"Config file does not exist: {path}")

    bootstrap = _load_yaml_mapping(config_path)
    raw = _merge_remote_into_bootstrap(bootstrap, offline_remote_only=offline_remote_only)

    try:
        expanded = _expand_env_vars(raw)
        config = BotConfig.model_validate(expanded)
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


def _replace_env_var(match: re.Match[str]) -> str:
    env_key = match.group(1)
    env_value = os.getenv(env_key)
    if env_value is None:
        raise ConfigError(f"Missing required environment variable: {env_key}")
    return env_value
