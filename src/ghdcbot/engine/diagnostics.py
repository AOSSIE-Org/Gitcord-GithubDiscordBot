"""System diagnostics & storage retention pruner (``ghdcbot doctor``)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client, resolve_github_token
from ghdcbot.config.models import BotConfig
from ghdcbot.config.sync_safety import collect_sync_safety_violations
from ghdcbot.engine.pr_status import is_repo_allowed


@dataclass(frozen=True)
class DiagnosticCheck:
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    checked_at: str
    checks: tuple[DiagnosticCheck, ...]
    storage_stats: dict[str, Any]
    prune_result: dict[str, int] | None = None

    @property
    def has_failures(self) -> bool:
        return any(c.status == "fail" for c in self.checks)


def run_diagnostics(
    config: BotConfig,
    storage: Any,
    *,
    prune: bool = False,
    prune_dry_run: bool = False,
    prune_contributions: bool = False,
    contribution_retention_days: int = 365,
    notification_retention_days: int = 180,
    expired_claim_grace_days: int = 7,
    check_network: bool = False,
    now: datetime | None = None,
) -> DoctorReport:
    """Run offline-first system diagnostics and optional storage retention pruning."""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)

    checks: list[DiagnosticCheck] = []

    # 1. Data directory check
    data_dir = Path(config.runtime.data_dir)
    if data_dir.is_dir():
        writable = os.access(data_dir, os.W_OK)
        checks.append(
            DiagnosticCheck(
                name="data_dir",
                status="ok" if writable else "warn",
                detail=f"{data_dir} ({'writable' if writable else 'read-only'})",
            )
        )
    else:
        checks.append(
            DiagnosticCheck(
                name="data_dir",
                status="warn",
                detail=f"{data_dir} does not exist yet (will be created on first sync)",
            )
        )

    # 2. SQLite health & table counts
    storage_stats: dict[str, Any] = {}
    storage_ok = True
    get_diag = getattr(storage, "get_storage_diagnostics", None)
    if callable(get_diag):
        try:
            storage_stats = get_diag(now=ref)
        except Exception as exc:  # noqa: BLE001
            storage_ok = False
            checks.append(
                DiagnosticCheck(
                    name="sqlite_db",
                    status="fail",
                    detail=f"SQLite inspection failed: {exc}",
                )
            )
        else:
            if not storage_stats.get("db_exists"):
                checks.append(
                    DiagnosticCheck(
                        name="sqlite_db",
                        status="warn",
                        detail=f"Database not initialized at {storage_stats.get('db_path')}",
                    )
                )
            elif not storage_stats.get("integrity_ok"):
                storage_ok = False
                checks.append(
                    DiagnosticCheck(
                        name="sqlite_db",
                        status="fail",
                        detail="SQLite PRAGMA integrity_check failed",
                    )
                )
            else:
                jm = storage_stats.get("journal_mode") or "unknown"
                size_kb = round(int(storage_stats.get("db_size_bytes") or 0) / 1024, 1)
                checks.append(
                    DiagnosticCheck(
                        name="sqlite_db",
                        status="ok",
                        detail=f"integrity=ok, journal_mode={jm}, size={size_kb} KiB",
                    )
                )

    # 3. Sync safety check
    override_active = os.environ.get("GITCORD_SYNC_SAFETY_OVERRIDE", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    violations = collect_sync_safety_violations(config)
    if override_active:
        checks.append(
            DiagnosticCheck(
                name="sync_safety",
                status="warn",
                detail=(
                    f"mode={config.runtime.mode.value}, "
                    "GITCORD_SYNC_SAFETY_OVERRIDE is active (sync safety checks bypassed)"
                ),
            )
        )
    elif violations:
        checks.append(
            DiagnosticCheck(
                name="sync_safety",
                status="warn",
                detail="; ".join(violations),
            )
        )
    else:
        checks.append(
            DiagnosticCheck(
                name="sync_safety",
                status="ok",
                detail=f"mode={config.runtime.mode.value}, bulk GitHub mutations guarded",
            )
        )

    # 4. Channel route consistency against effective repo filter (after stored-route allowlist expansion)
    list_routes = getattr(storage, "list_repo_channel_routes", None)
    yaml_channels = getattr(config.discord, "pr_open_channels", None) or {}
    can_read_db_routes = callable(list_routes) and bool(storage_stats.get("db_exists", True))
    if can_read_db_routes or bool(yaml_channels):
        try:
            routes = list_routes() if can_read_db_routes else []
            repos_cfg = getattr(config.github, "repos", None)
            if repos_cfg is not None and getattr(repos_cfg, "mode", None) == "allow":
                effective_names = list(getattr(repos_cfg, "names", []) or [])
                seen_lower = {n.lower() for n in effective_names}
                for r in routes:
                    repo_name = r.get("repo")
                    if repo_name and str(repo_name).lower() not in seen_lower:
                        effective_names.append(str(repo_name))
                        seen_lower.add(str(repo_name).lower())
                effective_filter = repos_cfg.model_copy(update={"names": effective_names})
            else:
                effective_filter = repos_cfg
            candidate_repos: dict[str, str] = {}
            for r in routes:
                repo_name = r.get("repo")
                if repo_name:
                    clean = str(repo_name).strip()
                    if clean:
                        candidate_repos.setdefault(clean.lower(), clean)
            for repo_name in yaml_channels:
                clean = str(repo_name).strip()
                if clean:
                    candidate_repos.setdefault(clean.lower(), clean)
            blocked = [
                name
                for name in candidate_repos.values()
                if not is_repo_allowed(effective_filter, name)
            ]
            if blocked:
                checks.append(
                    DiagnosticCheck(
                        name="channel_routes",
                        status="warn",
                        detail=f"Channel routes blocked by repo filter: {', '.join(sorted(blocked))}",
                    )
                )
            else:
                checks.append(
                    DiagnosticCheck(
                        name="channel_routes",
                        status="ok",
                        detail=f"{len(candidate_repos)} channel route(s) valid",
                    )
                )
        except Exception as exc:  # noqa: BLE001
            checks.append(
                DiagnosticCheck(
                    name="channel_routes",
                    status="warn",
                    detail=f"Could not inspect routes: {exc}",
                )
            )

    # 5. Optional network probe for GitHub rate-limit headroom
    if check_network:
        checks.append(_probe_github_rate_limit(config))

    # 6. Optional retention pruning
    prune_result: dict[str, int] | None = None
    if prune:
        if not storage_ok:
            checks.append(
                DiagnosticCheck(
                    name="storage_prune",
                    status="fail",
                    detail="Skipped pruning because SQLite inspection failed",
                )
            )
        else:
            prune_fn = getattr(storage, "prune_stale_records", None)
            if callable(prune_fn):
                try:
                    activity_days = int(getattr(config.runtime, "activity_period_days", 30) or 30)
                    prune_result = prune_fn(
                        contribution_retention_days=contribution_retention_days,
                        notification_retention_days=notification_retention_days,
                        expired_claim_grace_days=expired_claim_grace_days,
                        activity_period_days=activity_days,
                        prune_contributions=prune_contributions,
                        dry_run=prune_dry_run,
                        now=ref,
                    )
                except Exception as exc:  # noqa: BLE001
                    checks.append(
                        DiagnosticCheck(
                            name="storage_prune",
                            status="fail",
                            detail=f"Pruning failed: {exc}",
                        )
                    )
                else:
                    prefix = "dry-run would delete" if prune_dry_run else "deleted"
                    checks.append(
                        DiagnosticCheck(
                            name="storage_prune",
                            status="ok",
                            detail=(
                                f"{prefix} contributions={prune_result['deleted_contributions']}, "
                                f"notifications={prune_result['deleted_notifications']}, "
                                f"expired_claims={prune_result['deleted_expired_claims']}"
                            ),
                        )
                    )

    return DoctorReport(
        checked_at=ref.isoformat(),
        checks=tuple(checks),
        storage_stats=storage_stats,
        prune_result=prune_result,
    )


def _probe_github_rate_limit(config: BotConfig) -> DiagnosticCheck:
    try:
        token = resolve_github_token(
            pat=config.github.token,
            api_base=str(config.github.api_base),
        )
        client = build_github_httpx_client(
            token,
            api_base=str(config.github.api_base).rstrip("/"),
            timeout=10.0,
        )
        try:
            resp = client.get("/rate_limit")
        finally:
            client.close()
        if resp.status_code != 200:
            return DiagnosticCheck(
                name="github_api",
                status="fail",
                detail=f"GitHub /rate_limit returned HTTP {resp.status_code}",
            )
        core = (resp.json().get("resources") or {}).get("core") or {}
        remaining = core.get("remaining")
        limit = core.get("limit")
        status = "warn" if isinstance(remaining, int) and remaining < 100 else "ok"
        return DiagnosticCheck(
            name="github_api",
            status=status,
            detail=f"authenticated, core rate limit {remaining}/{limit} remaining",
        )
    except (httpx.HTTPError, Exception) as exc:  # noqa: BLE001
        return DiagnosticCheck(
            name="github_api",
            status="fail",
            detail=f"GitHub probe failed: {exc}",
        )


def format_doctor_report(report: DoctorReport, *, as_json: bool = False) -> str:
    """Format DoctorReport for human terminal output or JSON."""
    if as_json:
        payload = {
            "checked_at": report.checked_at,
            "has_failures": report.has_failures,
            "checks": [asdict(c) for c in report.checks],
            "storage_stats": report.storage_stats,
            "prune_result": report.prune_result,
        }
        return json.dumps(payload, indent=2)

    lines = [f"Gitcord Doctor ({report.checked_at})", ""]
    badge = {"ok": "[OK]", "warn": "[WARN]", "fail": "[FAIL]"}
    for chk in report.checks:
        lines.append(f"  {badge.get(chk.status, '[?]'):6s} {chk.name}: {chk.detail}")
    counts = report.storage_stats.get("table_counts") or {}
    if counts:
        lines.append("")
        lines.append("Table row counts:")
        for tbl, n in sorted(counts.items()):
            lines.append(f"  - {tbl}: {n}")
    if "expired_pending_claims" in report.storage_stats:
        lines.append("")
        lines.append(
            f"Expired pending claims: {report.storage_stats['expired_pending_claims']}"
        )
    return "\n".join(lines)
