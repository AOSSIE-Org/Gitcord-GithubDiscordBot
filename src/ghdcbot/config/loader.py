from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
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
    owner: str = "",
    repo: str = "",
    path: str = "",
    ref: str | None = None,
    api_base: str = "",
) -> None:
    cache_dir = Path(data_dir)
    tmp_envelope_path: Path | None = None
    tmp_cache_path: Path | None = None
    tmp_meta_path: Path | None = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        envelope_path = cache_dir / f".{CACHE_FILENAME}.envelope.yaml"
        cache_path = cache_dir / CACHE_FILENAME
        meta_path = cache_dir / CACHE_META_FILENAME

        body_bytes = yaml.safe_dump(
            remote_data, sort_keys=False, allow_unicode=True
        ).encode("utf-8")
        body_sha256 = hashlib.sha256(body_bytes).hexdigest()

        meta_payload: dict[str, Any] = {
            "source": source,
            "sha": sha,
            "body_sha256": body_sha256,
        }
        if owner or repo or path:
            meta_payload.update(
                {
                    "owner": owner,
                    "repo": repo,
                    "path": path,
                    "ref": ref or "",
                }
            )
        if api_base:
            meta_payload["api_base"] = api_base.strip().rstrip("/").lower()

        envelope_bytes = yaml.safe_dump(
            {"data": remote_data, "meta": meta_payload},
            sort_keys=False,
            allow_unicode=True,
        ).encode("utf-8")
        env_fd, env_tmp_name = tempfile.mkstemp(
            dir=cache_dir, prefix=f".{CACHE_FILENAME}.env.", suffix=".tmp"
        )
        tmp_envelope_path = Path(env_tmp_name)
        with os.fdopen(env_fd, "wb") as handle:
            handle.write(envelope_bytes)
        tmp_envelope_path.replace(envelope_path)
        tmp_envelope_path = None

        cache_fd, cache_tmp_name = tempfile.mkstemp(
            dir=cache_dir, prefix=f".{CACHE_FILENAME}.", suffix=".tmp"
        )
        tmp_cache_path = Path(cache_tmp_name)
        with os.fdopen(cache_fd, "wb") as handle:
            handle.write(body_bytes)

        meta_bytes = yaml.safe_dump(meta_payload, sort_keys=False).encode("utf-8")
        meta_fd, meta_tmp_name = tempfile.mkstemp(
            dir=cache_dir, prefix=f".{CACHE_META_FILENAME}.", suffix=".tmp"
        )
        tmp_meta_path = Path(meta_tmp_name)
        with os.fdopen(meta_fd, "wb") as handle:
            handle.write(meta_bytes)

        tmp_cache_path.replace(cache_path)
        tmp_cache_path = None
        tmp_meta_path.replace(meta_path)
        tmp_meta_path = None
    except OSError as exc:
        for leftover in (tmp_envelope_path, tmp_cache_path, tmp_meta_path):
            if leftover is not None:
                try:
                    leftover.unlink(missing_ok=True)
                except OSError:
                    pass
        logger.warning(
            "Failed to write remote config cache",
            extra={"data_dir": data_dir, "error": str(exc)},
        )


def _extract_cache_metadata(
    meta: dict[str, Any],
) -> tuple[str | None, str | None, dict[str, str] | None]:
    source = meta.get("source") if isinstance(meta.get("source"), str) else None
    sha = meta.get("sha") if isinstance(meta.get("sha"), str) else None
    source_parts: dict[str, str] | None = None
    if (
        isinstance(meta.get("owner"), str)
        and isinstance(meta.get("repo"), str)
        and isinstance(meta.get("path"), str)
    ):
        raw_ref = meta.get("ref")
        raw_api_base = meta.get("api_base")
        source_parts = {
            "owner": meta["owner"],
            "repo": meta["repo"],
            "path": meta["path"],
            "ref": raw_ref if isinstance(raw_ref, str) else "",
            "api_base": (
                raw_api_base.strip().rstrip("/").lower()
                if isinstance(raw_api_base, str)
                else ""
            ),
        }
    return source, sha, source_parts


def _read_envelope_cache(
    data_dir: str,
    *,
    required_body_sha256: str | None = None,
) -> tuple[dict[str, Any], str | None, str | None, dict[str, str] | None] | None:
    envelope_path = Path(data_dir) / f".{CACHE_FILENAME}.envelope.yaml"
    if not envelope_path.is_file():
        return None
    try:
        envelope = _load_yaml_mapping(envelope_path)
    except ConfigError:
        return None
    data = envelope.get("data")
    meta = envelope.get("meta")
    if not isinstance(data, dict) or not isinstance(meta, dict):
        return None
    if required_body_sha256 is not None and meta.get("body_sha256") != required_body_sha256:
        return None
    source, sha, source_parts = _extract_cache_metadata(meta)
    return data, source, sha, source_parts


def _read_remote_cache(
    data_dir: str,
) -> tuple[dict[str, Any], str | None, str | None, dict[str, str] | None] | None:
    cache_path = Path(data_dir) / CACHE_FILENAME
    if not cache_path.is_file():
        return _read_envelope_cache(data_dir)
    try:
        raw_bytes = cache_path.read_bytes()
        data = yaml.safe_load(raw_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            return _read_envelope_cache(data_dir)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ConfigError):
        return _read_envelope_cache(data_dir)
    source = None
    sha = None
    source_parts: dict[str, str] | None = None
    meta_path = Path(data_dir) / CACHE_META_FILENAME
    if meta_path.is_file():
        try:
            meta = _load_yaml_mapping(meta_path)
            expected_body_sha256 = meta.get("body_sha256")
            if isinstance(expected_body_sha256, str) and expected_body_sha256:
                actual_body_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                if actual_body_sha256 != expected_body_sha256:
                    # Only recover from the atomic envelope if the body on disk matches
                    # the envelope's digest (interrupted pair replacement), not tampering.
                    return _read_envelope_cache(
                        data_dir, required_body_sha256=actual_body_sha256
                    )
            source, sha, source_parts = _extract_cache_metadata(meta)
        except ConfigError:
            pass
    return data, source, sha, source_parts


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
    source_parts: dict[str, str] | None = None,
    expected_parts: tuple[str, str, str, str] | None = None,
    strict: bool = False,
    expected_api_base: str = "",
) -> None:
    mismatch = False
    if source_parts is not None and expected_parts is not None:
        cached_key = (
            source_parts["owner"].strip().lower(),
            source_parts["repo"].strip().lower(),
            source_parts["path"].strip(),
            source_parts.get("ref", "").strip(),
        )
        expected_key = (
            expected_parts[0].strip().lower(),
            expected_parts[1].strip().lower(),
            expected_parts[2].strip(),
            expected_parts[3].strip(),
        )
        mismatch = cached_key != expected_key
        cached_api_base = source_parts.get("api_base", "").strip().rstrip("/").lower()
        norm_expected_api = expected_api_base.strip().rstrip("/").lower()
        if not mismatch and cached_api_base and norm_expected_api and cached_api_base != norm_expected_api:
            mismatch = True
    elif (offline or strict) and (not source or "/" not in source.strip()):
        mismatch = True
    elif source and "/" in source.strip():
        if "@" in source or "@" in expected_source:
            mismatch = True
        elif _normalize_remote_source_key(source) != _normalize_remote_source_key(expected_source):
            mismatch = True

    if mismatch:
        msg = (
            f"Cached remote config source {source!r} does not match configured "
            f"{expected_source!r} under {data_dir}."
        )
        if offline:
            raise OfflineRemoteConfigUnavailableError(msg)
        if cause is not None:
            safe_cause = _format_safe_remote_fetch_error(cause)
            raise ConfigError(f"{safe_cause} {msg}") from cause
        raise ConfigError(msg)


def _merge_remote_into_bootstrap(
    bootstrap: dict[str, Any],
    *,
    write_cache: bool = True,
    offline_remote_only: bool = False,
    strict_cache_source: bool = False,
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
            data_dir = str(raw_data_dir)

    api_base = "https://api.github.com"
    github = bootstrap.get("github")
    if isinstance(github, dict) and github.get("api_base"):
        api_base = str(github["api_base"]).rstrip("/")

    expected_parts = (
        settings.owner.strip(),
        settings.repo.strip(),
        settings.path.strip(),
        (settings.ref.strip() if settings.ref else ""),
    )
    expected_source = f"{expected_parts[0]}/{expected_parts[1]}/{expected_parts[2]}"
    if expected_parts[3]:
        expected_source = f"{expected_source}@{expected_parts[3]}"

    if offline_remote_only:
        cached = _read_remote_cache(data_dir) if data_dir else None
        if cached is None:
            raise OfflineRemoteConfigUnavailableError(
                f"Remote config is enabled, offline mode is active, and no local "
                f"{CACHE_FILENAME} exists under {data_dir or '<unset>'}."
            )
        remote_data, source, sha, source_parts = cached
        _ensure_matching_cache_source(
            source,
            expected_source,
            data_dir,
            offline=True,
            source_parts=source_parts,
            expected_parts=expected_parts,
            expected_api_base=api_base,
        )
        logger.info(
            "Loaded cached remote config offline (source=%s%s)",
            source,
            f", sha={sha}" if sha else "",
        )
        return apply_bootstrap_overlays(_expand_env_vars(remote_data), bootstrap)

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
                owner=expected_parts[0],
                repo=expected_parts[1],
                path=expected_parts[2],
                ref=expected_parts[3],
                api_base=api_base,
            )

        logger.info(
            "Loaded remote config from %s%s",
            fetched.source,
            f" sha={fetched.sha}" if fetched.sha else "",
        )

        remote_data = fetched.data

    except (ConfigError, RuntimeError) as fetch_exc:
        safe_fetch_err = _format_safe_remote_fetch_error(fetch_exc)
        if not data_dir:
            raise ConfigError(
                f"Unable to fetch remote config: {safe_fetch_err}"
            ) from fetch_exc

        cached = _read_remote_cache(data_dir)

        if cached is None:
            raise ConfigError(
                f"{safe_fetch_err} No local remote_config_cache.yaml under {data_dir}."
            ) from fetch_exc

        remote_data, source, sha, source_parts = cached
        _ensure_matching_cache_source(
            source,
            expected_source,
            data_dir,
            offline=False,
            strict=strict_cache_source,
            cause=fetch_exc,
            source_parts=source_parts,
            expected_parts=expected_parts,
            expected_api_base=api_base,
        )
        safe_error = _format_safe_remote_fetch_error(fetch_exc)
        _LAST_REMOTE_FETCH_WARNING = (
            f"Remote config fetch failed ({safe_error}); using cached {source or CACHE_FILENAME}."
        )
        logger.warning(
            "Remote config fetch failed; using cached config",
            extra={
                "error": safe_error,
                "cache_source": source,
                "cache_sha": sha,
                "data_dir": data_dir,
            },
        )

    remote_expanded = _expand_env_vars(remote_data)
    return apply_bootstrap_overlays(remote_expanded, bootstrap)
def _format_safe_remote_fetch_error(exc: Exception) -> str:
    """Return a sanitized error description without rejected YAML source snippets."""
    yaml_err = (
        exc
        if isinstance(exc, yaml.YAMLError)
        else (exc.__cause__ if isinstance(exc.__cause__, yaml.YAMLError) else None)
    )
    if yaml_err is not None:
        mark = getattr(yaml_err, "problem_mark", None)
        if mark is not None:
            return f"YAML parse error at line {mark.line + 1}, column {mark.column + 1}"
        return "YAML parse error"
    return str(exc)


def load_config(
    path: str,
    *,
    write_remote_cache: bool = True,
    offline_remote_only: bool = False,
    strict_cache_source: bool = False,
) -> BotConfig:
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
    raw = _merge_remote_into_bootstrap(
        bootstrap,
        write_cache=write_remote_cache,
        offline_remote_only=offline_remote_only,
        strict_cache_source=strict_cache_source,
    )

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
