from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import sys
from pathlib import Path

from ghdcbot.config.loader import load_config
from ghdcbot.config.setup_validate import run_validate
from ghdcbot.config.sync_safety import assert_sync_safe, collect_sync_safety_violations
from ghdcbot.core.errors import AdapterError, ConfigError
from ghdcbot.adapters.github.app_auth import resolve_github_token
from ghdcbot.adapters.github.identity import GitHubIdentityReader
from ghdcbot.adapters.storage.sqlite import IdentityClaimChangedError
from ghdcbot.engine.identity_linking import IdentityLinkService
from ghdcbot.engine.orchestrator import Orchestrator
from ghdcbot.logging.setup import configure_logging
from ghdcbot.plugins.registry import build_adapter


def _build_release_notes_context(config_path: str):
    """Load config without remote-cache writes and build only the GitHub reader."""
    config = load_config(config_path, write_remote_cache=False)
    configure_logging(config.runtime.log_level)
    github_token = resolve_github_token(
        pat=config.github.token,
        api_base=str(config.github.api_base),
    )
    github_adapter = build_adapter(
        config.runtime.github_adapter,
        token=github_token,
        org=config.github.org,
        api_base=str(config.github.api_base),
    )
    return config, github_adapter


def build_orchestrator(config_path: str) -> Orchestrator:
    config = load_config(config_path)
    configure_logging(config.runtime.log_level)
    logger = logging.getLogger("CLI")
    logger.info("Loaded configuration", extra={"mode": config.runtime.mode.value})

    github_token = resolve_github_token(
        pat=config.github.token,
        api_base=str(config.github.api_base),
    )
    github_adapter = build_adapter(
        config.runtime.github_adapter,
        token=github_token,
        org=config.github.org,
        api_base=str(config.github.api_base),
    )
    discord_adapter = build_adapter(
        config.runtime.discord_adapter,
        token=config.discord.token,
        guild_id=config.discord.guild_id,
    )
    storage_adapter = build_adapter(
        config.runtime.storage_adapter,
        data_dir=config.runtime.data_dir,
    )

    return Orchestrator(
        github_reader=github_adapter,
        github_writer=github_adapter,
        discord_reader=discord_adapter,
        discord_writer=discord_adapter,
        storage=storage_adapter,
        config=config,
    )


def _build_identity_service(
    config_path: str,
) -> tuple[IdentityLinkService, Orchestrator, GitHubIdentityReader]:
    """Build an IdentityLinkService using the same config + storage.

    Returns the service and an orchestrator for cleanup (close()).
    """
    orchestrator = build_orchestrator(config_path)
    # Reuse the orchestrator's already-resolved token/provider (same App mint cache).
    github_token = getattr(orchestrator.github_reader, "_token", None)
    if github_token is None:
        github_token = resolve_github_token(
            pat=orchestrator.config.github.token,
            api_base=str(orchestrator.config.github.api_base),
        )
    github_identity = GitHubIdentityReader(
        token=github_token,
        api_base=str(orchestrator.config.github.api_base),
    )
    service = IdentityLinkService(storage=orchestrator.storage, github_identity=github_identity)
    return service, orchestrator, github_identity


def main() -> None:
    parser = argparse.ArgumentParser(description="Discord-GitHub automation engine")
    parser.add_argument("--config", required=True, help="Path to config YAML file")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run-once", help="Run a single orchestration cycle")
    sub.add_parser(
        "validate",
        help="Check config, tokens, and GitHub/Discord access without starting the bot (read-only)",
    )
    sub.add_parser(
        "preflight-sync",
        help="Validate config is safe for run-once (blocks bulk issue assign / PR review requests)",
    )
    link_p = sub.add_parser("link", help="Create a GitHub identity link claim (phase-1 verification)")
    link_p.add_argument("--discord-user-id", required=True, help="Discord user ID (numeric)")
    link_p.add_argument("github_user", help="GitHub username to claim")
    verify_p = sub.add_parser("verify-link", help="Verify a pending identity claim")
    verify_p.add_argument("--discord-user-id", required=True, help="Discord user ID (numeric)")
    verify_p.add_argument("github_user", help="GitHub username to verify")
    unlink_p = sub.add_parser("unlink", help="Unlink your verified GitHub identity (Discord-initiated, cooldown applies)")
    unlink_p.add_argument("--discord-user-id", required=True, help="Discord user ID (numeric)")
    identity_p = sub.add_parser("identity", help="Identity status (read-only)")
    identity_sub = identity_p.add_subparsers(dest="identity_command", required=True)
    identity_status_p = identity_sub.add_parser("status", help="Show linked GitHub account and verification status")
    identity_status_p.add_argument("--discord-user-id", required=True, help="Discord user ID (numeric)")
    identity_sub.add_parser("list", help="List all verified contributors (Discord ID ↔ GitHub username)")
    sub.add_parser("bot", help="Run Discord bot with /link and /verify-link slash commands")
    preview_p = sub.add_parser(
        "preview-pr-timeline",
        help="Print PR channel timeline posts from live GitHub data (read-only, no Discord edits)",
    )
    preview_p.add_argument("--repo", required=True, help="Repository name in the org")
    preview_p.add_argument(
        "--pr", dest="pr_numbers", type=int, action="append", required=True,
        help="PR number (repeat for several)",
    )
    sub.add_parser(
        "digest-preview",
        help="Print the weekly digest as it would be posted now (read-only, no Discord post)",
    )
    export_p = sub.add_parser("export-audit", help="Export append-only audit events (JSON, CSV, or Markdown)")
    export_p.add_argument("--format", choices=("json", "csv", "md"), default="json", help="Output format")
    export_p.add_argument("--output", type=str, default=None, help="Output file (default: stdout)")
    export_p.add_argument("--user", type=str, default=None, help="Filter by GitHub user or Discord user ID")
    export_p.add_argument("--event-type", type=str, default=None, help="Filter by event type (e.g. identity_verified)")
    export_p.add_argument("--from", dest="from_time", type=str, default=None, help="Filter from time (ISO-8601 UTC)")
    export_p.add_argument("--to", dest="to_time", type=str, default=None, help="Filter to time (ISO-8601 UTC)")

    doctor_p = sub.add_parser("doctor", help="Inspect SQLite, config safety, routes, and optionally prune stale records")
    doctor_p.add_argument(
        "--prune",
        action="store_true",
        help="Prune expired claims and old non-replayable notifications (use --dry-run to preview; run SQLite VACUUM afterward if file size must shrink)",
    )
    doctor_p.add_argument(
        "--dry-run",
        dest="prune_dry_run",
        action="store_true",
        help="Preview --prune counts without deleting any database rows",
    )
    doctor_p.add_argument(
        "--prune-contributions",
        action="store_true",
        help="Also prune non-merge contributions older than --retention-days when --prune is set (may affect /summary and role history)",
    )
    doctor_p.add_argument("--retention-days", type=int, default=365, help="Contribution retention window in days (default: 365)")
    doctor_p.add_argument("--notification-retention-days", type=int, default=180, help="Notification dedupe key retention window in days (default: 180; cursor-replayable keys are preserved)")
    doctor_p.add_argument("--claim-grace-days", type=int, default=7, help="Grace period in days before expired unverified claims are pruned (default: 7)")
    doctor_p.add_argument("--check-network", action="store_true", help="Probe GitHub API /rate_limit headroom and remote config")
    doctor_p.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")

    rel_p = sub.add_parser(
        "release-notes",
        help="Draft release notes from merged PRs since the latest release/tag or a given date (read-only)",
    )
    rel_p.add_argument("--repo", required=True, help="Repository name in the org")
    rel_p.add_argument(
        "--since",
        type=str,
        default=None,
        help="Start date/timestamp (YYYY-MM-DD or ISO-8601 UTC; defaults to latest release date)",
    )
    rel_p.add_argument("--base", type=str, default=None, help="Optional base branch filter (e.g. main)")
    rel_p.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format")
    rel_p.add_argument(
        "--include-discord-mentions",
        action="store_true",
        help="Include verified Discord <@id> mentions in the Contributors section",
    )

    args = parser.parse_args()
    if args.command == "validate":
        raise SystemExit(run_validate(args.config))

    orchestrator = None
    try:
        identity_reader = None
        if args.command == "preflight-sync":
            config = load_config(args.config)
            configure_logging(config.runtime.log_level)
            violations = collect_sync_safety_violations(config)
            for item in violations:
                logging.getLogger("CLI").error("sync preflight: %s", item)
            assert_sync_safe(config)
            logging.getLogger("CLI").info("Sync preflight OK")
        elif args.command == "run-once":
            orchestrator = build_orchestrator(args.config)
            orchestrator.run_once()
        elif args.command == "bot":
            from ghdcbot.bot import main as bot_main
            bot_main(args.config)
        elif args.command == "preview-pr-timeline":
            from ghdcbot.engine.pr_timeline_refresh import preview_pr_posts

            orchestrator = build_orchestrator(args.config)
            print(
                preview_pr_posts(
                    [(args.repo, number) for number in args.pr_numbers],
                    github_reader=orchestrator.github_reader,
                    storage=orchestrator.storage,
                    github_org=orchestrator.config.github.org,
                )
            )
        elif args.command == "digest-preview":
            from ghdcbot.adapters.storage.sqlite import SqliteStorage
            from ghdcbot.engine.digest import preview_weekly_digest

            config = load_config(args.config)
            configure_logging(config.runtime.log_level)
            db_path = Path(config.runtime.data_dir) / "state.db"
            if not db_path.is_file():
                raise ConfigError(f"No database at {db_path}; run a sync first")
            storage_adapter = SqliteStorage(config.runtime.data_dir, read_only=True)
            print(
                preview_weekly_digest(
                    storage=storage_adapter,
                    org=config.github.org,
                    digest_config=config.discord.digest,
                    guild_id=config.discord.guild_id,
                )
            )
        elif args.command == "export-audit":
            from datetime import date, time
            from datetime import datetime as dt
            from ghdcbot.engine.audit_export import (
                filter_audit_events,
                format_audit_csv,
                format_audit_markdown,
            )
            config = load_config(args.config)
            configure_logging(config.runtime.log_level)
            # Read audit events (reuse storage method if available, else read file directly)
            storage_adapter = build_adapter(
                config.runtime.storage_adapter,
                data_dir=config.runtime.data_dir,
            )
            list_events = getattr(storage_adapter, "list_audit_events", None)
            if callable(list_events):
                events = list_events()
            else:
                # Fallback to direct file read (backward compatible)
                path = Path(config.runtime.data_dir) / "audit_events.jsonl"
                events = []
                if path.exists():
                    with path.open(encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line:
                                try:
                                    events.append(json.loads(line))
                                except json.JSONDecodeError:
                                    continue
            # Parse time filters
            from_time = None
            to_time = None
            if args.from_time:
                try:
                    from_time = dt.fromisoformat(args.from_time.replace("Z", "+00:00"))
                except ValueError as e:
                    logging.getLogger("CLI").error("Invalid --from time format (use ISO-8601 UTC): %s", e)
                    raise SystemExit(1) from e
            if args.to_time:
                try:
                    try:
                        # A date without a time means "through the end of that day".
                        to_time = dt.combine(date.fromisoformat(args.to_time), time.max)
                    except ValueError:
                        to_time = dt.fromisoformat(args.to_time.replace("Z", "+00:00"))
                except ValueError as e:
                    logging.getLogger("CLI").error("Invalid --to time format (use ISO-8601 UTC): %s", e)
                    raise SystemExit(1) from e
            # Apply filters
            filtered = filter_audit_events(
                events,
                user=args.user,
                event_type=args.event_type,
                from_time=from_time,
                to_time=to_time,
            )
            # Format output
            if args.format == "json":
                out = json.dumps(filtered, indent=2)
            elif args.format == "csv":
                out = format_audit_csv(filtered)
            else:  # md
                out = format_audit_markdown(filtered)
            if args.output and args.format == "csv":
                # The CSV writer already ends every row with \r\n. Opening in text
                # mode would translate that to \r\r\n on Windows, which reads back
                # as a blank row after every record.
                with open(args.output, "w", encoding="utf-8", newline="") as fd:
                    fd.write(out)
            elif args.output:
                Path(args.output).write_text(out, encoding="utf-8")
            elif args.format == "csv":
                # print() adds a newline after the last row, and a text-mode stdout
                # turns the writer's \r\n into \r\r\n on Windows. Neither is wanted:
                # write the rows through with no newline translation.
                if hasattr(sys.stdout, "reconfigure"):
                    sys.stdout.reconfigure(newline="")
                sys.stdout.write(out)
            else:
                print(out)
        elif args.command == "doctor":
            from datetime import datetime, timezone

            from ghdcbot.config.loader import (
                OfflineRemoteConfigUnavailableError,
                get_last_remote_fetch_warning,
            )
            from ghdcbot.engine.diagnostics import (
                DiagnosticCheck,
                DoctorReport,
                format_doctor_report,
                run_diagnostics,
            )

            try:
                config = load_config(
                    args.config,
                    offline_remote_only=not bool(args.check_network),
                    strict_cache_source=True,
                )
            except (OfflineRemoteConfigUnavailableError, ConfigError, RuntimeError, ValueError) as exc:
                import yaml
                from pydantic import ValidationError

                check_name = (
                    "remote_config"
                    if isinstance(exc, OfflineRemoteConfigUnavailableError)
                    else "config"
                )
                val_err = exc if isinstance(exc, ValidationError) else (
                    exc.__cause__ if isinstance(exc.__cause__, ValidationError) else None
                )
                yaml_err = exc if isinstance(exc, yaml.YAMLError) else (
                    exc.__cause__ if isinstance(exc.__cause__, yaml.YAMLError) else None
                )
                if val_err is not None:
                    parts = [
                        f"{'.'.join(str(loc) for loc in err.get('loc', ()))}: {err.get('msg', '')} [{err.get('type', '')}]"
                        for err in val_err.errors(include_input=False)
                    ]
                    detail = f"Invalid configuration ({len(parts)} error(s)): {'; '.join(parts)}"
                elif yaml_err is not None:
                    problem = getattr(yaml_err, "problem", None) or type(yaml_err).__name__
                    mark = getattr(yaml_err, "problem_mark", None)
                    loc = (
                        f" at line {mark.line + 1}, column {mark.column + 1}"
                        if mark is not None
                        else ""
                    )
                    detail = f"Invalid YAML ({type(yaml_err).__name__}): {problem}{loc}"
                else:
                    detail = str(exc)
                report = DoctorReport(
                    checked_at=datetime.now(timezone.utc).isoformat(),
                    checks=(
                        DiagnosticCheck(
                            name=check_name,
                            status="fail",
                            detail=detail,
                        ),
                    ),
                    storage_stats={},
                    prune_result=None,
                )
                print(format_doctor_report(report, as_json=bool(args.as_json)))
                raise SystemExit(1)

            configure_logging(config.runtime.log_level)
            data_dir_path = Path(config.runtime.data_dir)
            try:
                is_bad_data_dir = (
                    data_dir_path.exists() or data_dir_path.is_symlink()
                ) and not data_dir_path.is_dir()
            except OSError as exc:
                report = DoctorReport(
                    checked_at=datetime.now(timezone.utc).isoformat(),
                    checks=(
                        DiagnosticCheck(
                            name="data_dir",
                            status="fail",
                            detail=f"Unable to inspect data_dir {config.runtime.data_dir}: {exc}",
                        ),
                    ),
                    storage_stats={},
                    prune_result=None,
                )
                print(format_doctor_report(report, as_json=bool(args.as_json)))
                raise SystemExit(1) from exc
            if is_bad_data_dir:
                report = DoctorReport(
                    checked_at=datetime.now(timezone.utc).isoformat(),
                    checks=(
                        DiagnosticCheck(
                            name="data_dir",
                            status="fail",
                            detail=f"data_dir path exists and is not a directory: {config.runtime.data_dir}",
                        ),
                    ),
                    storage_stats={},
                    prune_result=None,
                )
                print(format_doctor_report(report, as_json=bool(args.as_json)))
                raise SystemExit(1)

            read_only_inspect = not bool(args.prune) or bool(args.prune_dry_run)
            try:
                if config.runtime.storage_adapter in {
                    "sqlite",
                    "ghdcbot.adapters.storage.sqlite:SqliteStorage",
                }:
                    from ghdcbot.adapters.storage.sqlite import SqliteStorage

                    storage_adapter = SqliteStorage(
                        data_dir=config.runtime.data_dir,
                        read_only=read_only_inspect,
                    )
                else:
                    storage_adapter = build_adapter(
                        config.runtime.storage_adapter,
                        data_dir=config.runtime.data_dir,
                    )
            except Exception as exc:  # noqa: BLE001
                report = DoctorReport(
                    checked_at=datetime.now(timezone.utc).isoformat(),
                    checks=(
                        DiagnosticCheck(
                            name="data_dir",
                            status="fail",
                            detail=f"Storage initialization failed at {config.runtime.data_dir}: {exc}",
                        ),
                    ),
                    storage_stats={},
                    prune_result=None,
                )
            else:
                report = run_diagnostics(
                    config,
                    storage_adapter,
                    prune=bool(args.prune),
                    prune_dry_run=bool(args.prune_dry_run),
                    prune_contributions=bool(args.prune_contributions),
                    contribution_retention_days=int(args.retention_days),
                    notification_retention_days=int(args.notification_retention_days),
                    expired_claim_grace_days=int(args.claim_grace_days),
                    check_network=bool(args.check_network),
                )
                if args.check_network:
                    remote_warn = get_last_remote_fetch_warning()
                    if remote_warn:
                        report = DoctorReport(
                            checked_at=report.checked_at,
                            checks=(
                                DiagnosticCheck(
                                    name="remote_config",
                                    status="warn",
                                    detail=remote_warn,
                                ),
                                *report.checks,
                            ),
                            storage_stats=report.storage_stats,
                            prune_result=report.prune_result,
                        )
            print(format_doctor_report(report, as_json=bool(args.as_json)))
            if report.has_failures:
                raise SystemExit(1)
        elif args.command == "identity":
            config = load_config(args.config)
            configure_logging(config.runtime.log_level)
            storage_adapter = build_adapter(
                config.runtime.storage_adapter,
                data_dir=config.runtime.data_dir,
            )
            storage_adapter.init_schema()
            if args.identity_command == "list":
                list_verified = getattr(storage_adapter, "list_verified_identity_mappings", None)
                if not callable(list_verified):
                    logging.getLogger("CLI").error("identity list is not available for this storage")
                    raise SystemExit(1)
                mappings = list_verified()
                if not mappings:
                    print("No verified contributors yet.")
                else:
                    print(f"Verified contributors ({len(mappings)}):")
                    for m in mappings:
                        print(f"  Discord: {m.discord_user_id}  ↔  GitHub: {m.github_user}")
            elif args.identity_command == "status":
                get_status = getattr(storage_adapter, "get_identity_status", None)
                if not callable(get_status):
                    logging.getLogger("CLI").error("identity status is not available")
                    raise SystemExit(1)
                max_age_days = None
                if config.identity is not None:
                    max_age_days = getattr(config.identity, "verified_max_age_days", None)
                status = get_status(args.discord_user_id, max_age_days=max_age_days)
                github_user = status.get("github_user") or "-"
                st = status.get("status") or "not_linked"
                if st == "verified":
                    status_label = "Verified"
                elif st == "verified_stale":
                    status_label = "Verified (Stale)"
                elif st == "pending":
                    status_label = "Pending"
                else:
                    status_label = "Not linked"
                verified_at = status.get("verified_at") or "-"
                print(f"Discord user: {args.discord_user_id}")
                print(f"GitHub user: {github_user}")
                print(f"Status: {status_label}")
                print(f"Verified at: {verified_at}")
                if status.get("is_stale"):
                    print("Warning: Identity verification is stale. Use verify-link to refresh it.")
            else:
                logging.getLogger("CLI").error("Unknown identity command: %s", args.identity_command)
                raise SystemExit(1)
        elif args.command == "unlink":
            config = load_config(args.config)
            configure_logging(config.runtime.log_level)
            service, orchestrator, identity_reader = _build_identity_service(args.config)
            cooldown = (config.identity.unlink_cooldown_hours if config.identity else 24)
            try:
                service.unlink(args.discord_user_id, cooldown)
                print("Unlinked. You can use /link or the link command again to relink.")
            except ValueError as e:
                print(str(e))
                raise SystemExit(1) from e
        elif args.command == "release-notes":
            from ghdcbot.engine.pr_status import is_repo_allowed
            from ghdcbot.engine.release_notes import (
                build_release_notes_draft,
                format_release_notes_markdown,
                parse_since_date,
            )

            config, github_reader = _build_release_notes_context(args.config)
            try:
                clean_repo = (args.repo or "").strip()
                if not is_repo_allowed(getattr(config.github, "repos", None), clean_repo):
                    print(f"Repository '{clean_repo}' is not allowed by Gitcord configuration.")
                    raise SystemExit(1)
                try:
                    since_dt = parse_since_date(args.since)
                except ValueError as exc:
                    print(str(exc))
                    raise SystemExit(1) from exc

                tag_name: str | None = None
                if since_dt is None:
                    try:
                        latest = github_reader.get_latest_release_or_tag(clean_repo)
                    except (RuntimeError, ValueError) as exc:
                        print(str(exc))
                        raise SystemExit(1) from exc
                    if latest:
                        tag_name = latest.get("tag")
                        since_dt = latest.get("published_at")

                try:
                    prs, incomplete = github_reader.list_merged_pull_requests_since(
                        clean_repo,
                        since=since_dt,
                        base_branch=args.base,
                    )
                except ValueError as exc:
                    print(str(exc))
                    raise SystemExit(1) from exc

                discord_by_github: dict[str, str] = {}
                if args.include_discord_mentions:
                    from ghdcbot.adapters.storage.sqlite import SqliteStorage

                    data_dir = Path(config.runtime.data_dir)
                    state_db = data_dir / "state.db"
                    if not state_db.exists():
                        logging.getLogger("CLI").warning(
                            "No state.db found at %s; continuing without Discord mentions.",
                            state_db,
                        )
                    else:
                        try:
                            ro_storage = SqliteStorage(str(data_dir), read_only=True)
                            for m in ro_storage.list_verified_identity_mappings():
                                if getattr(m, "github_user", None) and getattr(
                                    m, "discord_user_id", None
                                ):
                                    discord_by_github[str(m.github_user).lower()] = str(
                                        m.discord_user_id
                                    )
                        except Exception as exc:  # noqa: BLE001
                            logging.getLogger("CLI").warning(
                                "Could not load verified identity mappings; continuing without Discord mentions: %s",
                                exc,
                            )

                draft = build_release_notes_draft(
                    prs,
                    org=config.github.org,
                    repo=clean_repo,
                    tag_name=tag_name,
                    since=since_dt,
                    base_branch=args.base,
                    incomplete=incomplete,
                    discord_by_github=discord_by_github,
                )
                if args.format == "json":
                    payload = {
                        "org": draft.org,
                        "repo": draft.repo,
                        "tag_name": draft.tag_name,
                        "since": draft.since.isoformat() if draft.since else None,
                        "base_branch": draft.base_branch,
                        "incomplete": draft.incomplete,
                        "total_prs": draft.total_prs,
                        "contributors": list(draft.contributors),
                        "sections": {
                            cat: [
                                {
                                    "number": pr.number,
                                    "title": pr.title,
                                    "author": pr.author,
                                    "html_url": pr.html_url,
                                    "merged_at": pr.merged_at.isoformat() if pr.merged_at else None,
                                    "is_breaking": pr.is_breaking,
                                }
                                for pr in items
                            ]
                            for cat, items in draft.sections.items()
                        },
                    }
                    print(json.dumps(payload, indent=2))
                else:
                    print(
                        format_release_notes_markdown(
                            draft,
                            include_discord_mentions=bool(args.include_discord_mentions),
                        )
                    )
            finally:
                close = getattr(github_reader, "close", None)
                if callable(close):
                    close()
        elif args.command in {"link", "verify-link"}:
            config = load_config(args.config)
            configure_logging(config.runtime.log_level)
            service, orchestrator, identity_reader = _build_identity_service(args.config)
            if args.command == "link":
                max_age_days = None
                if config.identity is not None:
                    max_age_days = getattr(config.identity, "verified_max_age_days", None)
                claim = service.create_claim(args.discord_user_id, args.github_user, max_age_days=max_age_days)
                logging.getLogger("CLI").info(
                    "Link claim created",
                    extra={
                        "discord_user_id": claim.discord_user_id,
                        "github_user": claim.github_user,
                        "expires_at": claim.expires_at.isoformat(),
                    },
                )
                print(
                    "\n".join(
                        [
                            "Verification steps:",
                            f"1) Put this code in your GitHub bio OR in a public GitHub gist: {claim.verification_code}",
                            "2) Re-run verification:",
                            f"   ghdcbot --config {args.config} verify-link --discord-user-id {args.discord_user_id} {args.github_user}",
                            f"Expires at (UTC): {claim.expires_at.isoformat()}",
                        ]
                    )
                )
            else:
                try:
                    ok, location = service.verify_claim(args.discord_user_id, args.github_user)
                except IdentityClaimChangedError as exc:
                    print(f"Verification failed: {exc}")
                    raise SystemExit(1) from exc
                if ok:
                    print(f"Verified: {args.github_user} ↔ {args.discord_user_id} (found in {location})")
                elif location == "expired":
                    print("Verification code expired. Run link again to generate a new code.")
                elif location == "user-not-found":
                    login = args.github_user.strip().removeprefix("@")
                    print(f"GitHub user '{login}' not found. Check the username and retry.")
                elif location == "rate-limited":
                    print("GitHub is rate-limiting requests. Please retry verification later.")
                elif location == "unavailable":
                    print("Could not verify due to a GitHub API or network error. Please retry.")
                else:
                    print("Not verified yet. Add the code to your bio or a public gist and retry.")
                if not ok:
                    raise SystemExit(1)
    except (ConfigError, AdapterError) as exc:
        logging.getLogger("CLI").error("Fatal error: %s", exc)
        raise SystemExit(1) from exc
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("CLI").exception("Unhandled error")
        raise SystemExit(1) from exc
    finally:
        if orchestrator is not None:
            orchestrator.close()
        if "identity_reader" in locals() and identity_reader is not None:
            close = getattr(identity_reader, "close", None)
            if callable(close):
                close()


if __name__ == "__main__":
    main()
