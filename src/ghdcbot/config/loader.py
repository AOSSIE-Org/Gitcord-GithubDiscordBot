from __future__ import annotations

import logging
import os
import re
from pathlib import Path, PureWindowsPath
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
_MAX_INCLUDE_DEPTH = 32


class _ConfigLoader(yaml.SafeLoader):
    """YAML loader with !include relative to the config file directory."""

    def __init__(
        self,
        stream,
        *,
        config_dir: Path,
        root_dir: Path | None = None,
        include_stack: frozenset[Path] = frozenset(),
    ) -> None:
        super().__init__(stream)
        self.config_dir = config_dir
        self.root_dir = (root_dir or config_dir).resolve()
        self.include_stack = include_stack


def _construct_include(loader: _ConfigLoader, node: yaml.Node) -> Any:
    if not isinstance(node, yaml.ScalarNode):
        raise ConfigError("!include expects a relative file path string")
    relative = loader.construct_scalar(node)
    if not isinstance(relative, str) or not relative.strip():
        raise ConfigError("!include path must be a non-empty relative path")
    rel_path = Path(relative)
    win_path = PureWindowsPath(relative)
    if (
        rel_path.is_absolute()
        or bool(rel_path.drive)
        or bool(rel_path.root)
        or bool(win_path.drive)
        or bool(win_path.root)
    ):
        raise ConfigError(f"!include path must be relative to config directory: {relative}")
    try:
        include_path = (loader.config_dir / rel_path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"Failed to resolve included config path: {relative}") from exc
    if not include_path.is_relative_to(loader.root_dir):
        raise ConfigError(f"!include path escapes config directory: {relative}")
    if include_path in loader.include_stack:
        raise ConfigError(f"Circular !include detected: {relative}")
    if len(loader.include_stack) >= _MAX_INCLUDE_DEPTH:
        raise ConfigError(
            f"!include nesting depth exceeds limit ({_MAX_INCLUDE_DEPTH}): {relative}"
        )
    if not include_path.is_file():
        raise ConfigError(f"Included config file does not exist: {relative}")
    return _load_yaml(
        include_path,
        root_dir=loader.root_dir,
        include_stack=loader.include_stack,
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


def _read_yaml_text_confined(
    config_path: Path,
    *,
    resolved_root: Path,
    enforce_containment: bool,
) -> str:
    """Read YAML text, re-verifying containment for included files.

    Note: Without portable per-component no-follow directory opens on all OSes,
    an attacker with write access under the config root could race directory
    swaps; O_NOFOLLOW is used on POSIX for the leaf file when available.
    """
    if enforce_containment:
        if not config_path.resolve().is_relative_to(resolved_root):
            raise ConfigError(f"!include path escapes config directory: {config_path}")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if nofollow:
            fd = os.open(config_path, os.O_RDONLY | nofollow)
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                return fh.read()
    return config_path.read_text(encoding="utf-8")


def _resolve_config_path(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"Failed to resolve config path: {path}") from exc


def _load_yaml(
    config_path: Path,
    *,
    root_dir: Path | None = None,
    include_stack: frozenset[Path] = frozenset(),
) -> Any:
    resolved_path = _resolve_config_path(config_path)
    config_dir = _resolve_config_path(config_path.parent)
    if root_dir is not None:
        resolved_root = _resolve_config_path(root_dir)
        if not resolved_path.is_relative_to(resolved_root):
            raise ConfigError(f"!include path escapes config directory: {config_path}")
    elif config_dir.name == "examples" and config_dir.parent.name == "config":
        resolved_root = _resolve_config_path(config_dir.parent)
    else:
        resolved_root = config_dir
    next_stack = include_stack | {resolved_path}

    class Loader(_ConfigLoader):
        def __init__(self, stream) -> None:
            super().__init__(
                stream,
                config_dir=config_dir,
                root_dir=resolved_root,
                include_stack=next_stack,
            )

    try:
        content = _read_yaml_text_confined(
            config_path,
            resolved_root=resolved_root,
            enforce_containment=root_dir is not None,
        )
        sanitized = _sanitize_windows_yaml_paths(content)
        # Loader subclasses yaml.SafeLoader; !include only resolves relative paths.
        return yaml.load(sanitized, Loader=Loader)  # nosec B506
    except ConfigError:
        raise
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse YAML: {exc}") from exc
    except RecursionError as exc:
        raise ConfigError(f"YAML nesting is too deep to parse: {config_path}") from exc
    except (OSError, RuntimeError, UnicodeDecodeError) as exc:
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


def _merge_remote_into_bootstrap(bootstrap: dict[str, Any]) -> dict[str, Any]:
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


def load_config(path: str) -> BotConfig:
    load_dotenv()
    config_path = Path(path)
    if not config_path.exists() or not config_path.is_file():
        raise ConfigError(f"Config file does not exist: {path}")

    bootstrap = _load_yaml_mapping(config_path)
    raw = _merge_remote_into_bootstrap(bootstrap)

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
