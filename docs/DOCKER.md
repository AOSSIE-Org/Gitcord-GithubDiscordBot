# Gitcord Docker Guide

Docker support is designed for **mentor-friendly deployment** and **reproducible runs** without changing Gitcord’s offline-first architecture. The bot and `run-once` both work; SQLite and reports persist across restarts.

For GitHub PAT setup, Discord bot creation, and first-time configuration, start with **[INSTALLATION.md](../INSTALLATION.md)**. This document covers Docker-specific details.

---

## Why Docker?

- **No local Python/setup**: Mentors run `docker compose up` after adding `.env` and config.
- **Same behavior as CLI**: Same code paths; only the runtime is containerized.
- **Persistent state**: Named volume keeps SQLite, reports, and identity links across restarts.
- **Audit-first unchanged**: Dry-run and reports work the same; config and mutation policy are unchanged.

---

## Quick Start

1. **Create `.env`** in the project root (copy from `.env.example`):

   ```bash
   cp .env.example .env
   ```

   Edit `.env` and set your tokens:

   ```env
   GITHUB_TOKEN=your_fine_grained_pat
   DISCORD_TOKEN=your_discord_bot_token
   ```

2. **Create config** (use Docker-specific data dir):

   ```bash
   cp config/docker-example.yaml config/config.yaml
   ```

   Edit `config/config.yaml`: set `github.org`, `discord.guild_id`, and any other options. **Do not change `data_dir`**; it must stay `/data` so the mounted volume is used.

   **Remote org config (optional):** mentors can keep non-secret settings in the org’s `.github` repo (`gitcord.yaml`) so every Gitcord instance shares one source of truth. Secrets stay in `.env`.

   ```bash
   # Example AOSSIE bootstrap (tokens still from .env)
   cp config/examples/bootstrap-remote-aossie.yaml config/config.yaml
   # Publish org settings once:
   #   config/examples/remote-gitcord-aossie.yaml → AOSSIE-Org/.github/gitcord.yaml
   ```

   On startup Gitcord fetches the remote YAML, caches it under `/data/remote_config_cache.yaml`, and expands `${GITHUB_TOKEN}` / `${DISCORD_TOKEN}` from `.env`. If GitHub is temporarily unreachable, the last cache is used. Set `remote_config.ref` to the `.github` repo’s default branch (`master` for AOSSIE-Org/.github, `main` for StabilityNexus/.github), or omit `ref` to use the repo default.

3. **Start the bot**:

   ```bash
   docker compose up -d
   docker compose logs -f bot
   ```

   The Discord bot runs in the background. Slash commands sync within ~30 seconds.

**Validate setup (read-only, before first sync):**

```bash
docker compose run --rm bot --config /app/config/config.yaml validate
```

Checks config, tokens, GitHub/Discord API access, guild, and role names. Exit code `0` = ready; `1` = fix reported issues.

**Run a one-off sync (dry-run or active):**

```bash
docker compose run --rm bot --config /app/config/config.yaml run-once
```

The image `ENTRYPOINT` is `ghdcbot`, so you only pass subcommand arguments after the service name.

---

## Recommended Folder Structure

```
Gitcord-GithubDiscordBot/
├── .env                    # Tokens (never commit; not in image)
├── .env.example
├── config/
│   ├── config.yaml         # Your active config (create from docker-example.yaml; gitignored)
│   ├── docker-example.yaml # Template for Docker
│   ├── example.yaml        # Template for local install
│   └── examples/           # Reference configs (not used by compose)
├── docker-compose.yml
├── docker-compose.instance.example.yml  # Template for a second org instance
├── Dockerfile
├── pyproject.toml
├── src/
└── ...
```

**Inside the container:**

- `/app` = app root (code, config mount at `/app/config`).
- `/data` = persistent volume (SQLite `state.db`, `reports/`, `audit_events.jsonl`). Set `data_dir: "/data"` in config.

---

## Multiple organizations (separate instances)

Gitcord is designed for **any** open-source org. To run more than one org/server on the same host, use **isolated** stacks — never share `.env`, config, or the SQLite volume.

For each org:

1. Create a **new Discord application** (own bot token) and upload [`public/gitcord-discord-icon-large.png`](../public/gitcord-discord-icon-large.png) as App Icon + Bot Icon ([INSTALLATION.md](../INSTALLATION.md#22-set-app-icon-recommended)).
2. Create a **separate GitHub PAT** with access to that org.
3. Copy templates and fill placeholders:

   ```bash
   cp .env.example .env.myorg
   cp config/docker-example.yaml config/myorg.local.yaml
   cp docker-compose.instance.example.yml docker-compose.myorg.local.yml
   ```

4. Edit `config/myorg.local.yaml` (`github.org`, `discord.guild_id`, channels, notifications) and the copied compose file (`env_file`, config path, volume name).
5. Start with a unique project name:

   ```bash
   docker compose -p gitcord-myorg -f docker-compose.myorg.local.yml --env-file .env.myorg up -d --build
   docker compose -p gitcord-myorg -f docker-compose.myorg.local.yml --env-file .env.myorg --profile scheduler up -d
   ```

`*.local.yaml` and `docker-compose.*.local.yml` are gitignored so live org IDs stay off the public repo.

---

## Dockerfile Design (Why Each Part)

| Section | Purpose |
|--------|--------|
| `FROM python:3.11-slim` | Matches `requires-python = ">=3.11"`; slim reduces image size and attack surface. |
| `PYTHONDONTWRITEBYTECODE=1` | Avoids writing `.pyc` in the image; cleaner and slightly faster. |
| `PYTHONUNBUFFERED=1` | Logs show up immediately in `docker compose logs`. |
| Copy `pyproject.toml` + `src/` then `pip install -e .` | Dependency layer is cached; only code/setup changes trigger reinstall. |
| `useradd appuser` / `USER appuser` | Process runs as non-root. |
| `ENTRYPOINT ["ghdcbot"]` | Lets `docker compose run bot --config … run-once` work without repeating the binary name. |
| `CMD ["--config", "/app/config/config.yaml", "bot"]` | Default is Discord bot; override args for `run-once` etc. |

---

## GitHub Authentication (PAT vs GitHub App)

Gitcord supports two GitHub authentication modes in Docker Compose. `GITCORD_PEM_HOST` is **only required** when using GitHub App authentication via `docker-compose.github-app.yml`.

### PAT-only deployment (default)

No PEM file or `GITCORD_PEM_HOST` variable is needed:

```env
GITHUB_TOKEN=your_fine_grained_pat
DISCORD_TOKEN=your_discord_bot_token
```

```bash
docker compose up -d                        # bot only
docker compose --profile scheduler up -d    # bot + sync-scheduler
```

### GitHub App deployment (optional override)

Set the App variables and `GITCORD_PEM_HOST` in `.env`, then include `docker-compose.github-app.yml`:

```env
DISCORD_TOKEN=your_discord_bot_token
GITHUB_APP_ID=4423364
GITHUB_APP_INSTALLATION_ID=your_installation_id
GITHUB_APP_PRIVATE_KEY_PATH=/secrets/gitcordapp.pem
GITCORD_PEM_HOST=/path/to/gitcordapp.pem
```

```bash
docker compose -f docker-compose.yml -f docker-compose.github-app.yml up -d
docker compose -f docker-compose.yml -f docker-compose.github-app.yml --profile scheduler up -d
```

The override mounts `GITCORD_PEM_HOST` read-only at `/secrets/gitcordapp.pem:ro` in both `bot` and `sync-scheduler`. If `GITHUB_APP_ID` and `GITHUB_APP_INSTALLATION_ID` are set without a valid key file, Gitcord fails loudly instead of silently falling back to `GITHUB_TOKEN`.

### AOSSIE handover vs general Compose deployments

- **General Docker Compose** supports both PAT-only (`docker compose up -d`, no `GITCORD_PEM_HOST`) and GitHub App (`-f docker-compose.yml -f docker-compose.github-app.yml`).
- **`scripts/gitcord-handover`** (`pack` / `restore`) is intentionally **GitHub App-only** for the dual-stack AOSSIE + Stability Nexus deployment. It requires `gitcordapp.pem` in the handover bundle, `GITCORD_PEM_HOST`, and `docker-compose.github-app.yml`. For PAT-only single-stack deployments, run `docker compose` directly instead of `scripts/gitcord-handover`. See [HANDOVER.md](HANDOVER.md).
- Docker Compose reads `GITCORD_PEM_HOST` from `.env`, but `scripts/gitcord-handover pack` reads it from the **shell environment** (not `.env`). If your key is outside the default search paths (`~/privateKeys/gitcordapp.pem`, `~/privateKeys/gitcordapp*.pem`, or `~/privateKeys/*.private-key.pem`), export it before packing:

  ```bash
  export GITCORD_PEM_HOST="/absolute/path/to/gitcordapp.pem"
  ./scripts/gitcord-handover pack
  ```

### Validating your Compose configuration

```bash
# PAT-only (bot and optional scheduler)
docker compose config
docker compose --profile scheduler config

# GitHub App (bot and optional scheduler)
docker compose -f docker-compose.yml -f docker-compose.github-app.yml config
docker compose -f docker-compose.yml -f docker-compose.github-app.yml --profile scheduler config
```

---

## docker-compose.yml Design

| Section | Purpose |
|--------|--------|
| `init_data` service | Runs once as root to `chown` the volume to `appuser` so the bot (non-root) can write; then exits. Bot starts after it completes. |
| `env_file: .env` | Loads `GITHUB_TOKEN` and `DISCORD_TOKEN`; config YAML uses `${GITHUB_TOKEN}` etc. |
| `./config:/app/config:ro` | Host config dir mounted read-only; edit YAML on host without rebuilding. |
| `gitcord_data:/data` | Named volume for SQLite and reports; survives `docker compose down`. |
| `command: ["--config", "/app/config/config.yaml", "bot"]` | Ensures config path is correct and default is bot. |
| `restart: unless-stopped` | Bot comes back after reboot or Docker restart. |

---

## Common Pitfalls and How to Avoid Them

| Pitfall | Cause | Fix |
|--------|--------|-----|
| **"Config file does not exist"** | No `config/config.yaml` or wrong path. | Copy `config/docker-example.yaml` to `config/config.yaml` and keep `data_dir: "/data"`. |
| **"Missing required environment variable: GITHUB_TOKEN"** | `.env` missing or not loaded. | Create `.env` in project root (same dir as `docker-compose.yml`) with `GITHUB_TOKEN` and `DISCORD_TOKEN`. |
| **State lost after restart** | `data_dir` pointed at a non-persistent path. | Use `data_dir: "/data"` and the provided `docker-compose` volume; do not override `/data` with a host path unless you intend to. |
| **Bot doesn’t respond / "application did not respond"** | Same as non-Docker: slow storage or missing intents. | Ensure Server Members Intent is enabled; check logs with `docker compose logs -f`. |
| **Permission errors on `/data`** | Container user cannot write. | Dockerfile already runs as `appuser`; the volume is writable by the container. If you use a host bind mount for `data`, ensure the host dir is writable (e.g. `chown` to the same UID as `appuser`). |
| **Running both bot and run-once** | Need two invocations. | Bot: `docker compose up -d`. Run-once: `docker compose run --rm bot --config /app/config/config.yaml run-once`. |

---

## Audit-First Workflow in Docker

1. Keep `runtime.mode: "dry-run"` in config.
2. Run once:  
   `docker compose run --rm bot --config /app/config/config.yaml run-once`
3. Inspect reports in the volume (e.g. copy out or run a temporary container that mounts the same volume and cats the file):  
   Reports are under `/data/reports/` (e.g. `audit.md`, `audit.json`).
4. When satisfied, set `runtime.mode: "active"`, `runtime.enable_discord_role_updates: true`, and `discord.permissions.write: true` in config, then run `run-once` again or let the bot apply changes on the next sync.

---

## Scheduled sync (`run-once`)

The Discord bot handles slash commands; **background sync** ingests GitHub activity, sends notifications, and (when enabled) updates roles. Run it on a schedule so mentors do not need `/sync` every time.

**Prerequisites:** for a large first ingest, set `discord.notifications.enabled: false` once, run `run-once`, then re-enable notifications in `config/config.yaml` (from `config/docker-example.yaml`).

**Safety:** every `run-once` (CLI, `/sync`, scheduler) runs a **preflight** that aborts if `assignments.issue_assignees` or `assignments.review_roles` are set while `github.permissions.write: true` — this blocks the bulk auto-assign incident. Check manually:

```bash
./scripts/preflight-sync.sh
```

### Option A — Docker scheduler (recommended)

Runs `run-once` every **6 hours** in a sidecar container (same SQLite volume as the bot):

```bash
cp config/aussie.yaml config/config.yaml   # if not already done
docker compose up -d                        # bot only
docker compose --profile scheduler up -d    # bot + sync-scheduler
docker compose logs -f sync-scheduler
```

Change interval in `.env` (seconds):

```env
GITCORD_SYNC_INTERVAL_SECONDS=43200   # 12 hours
```

Stop scheduler only: `docker compose --profile scheduler stop sync-scheduler`

### Option B — Host cron

For VPS hosts that already use cron:

```bash
chmod +x scripts/scheduled-run-once.sh
# Edit path in deploy/cron/gitcord-sync.crontab, then:
crontab -e
```

Example line (every 6 hours):

```cron
0 */6 * * * cd /path/to/Gitcord-GithubDiscordBot && ./scripts/scheduled-run-once.sh >> /var/log/gitcord-sync.log 2>&1
```

Overlapping runs are skipped via a lock file on the `/data` volume.

### Weekly maintainer digest (optional)

Distinct from `discord.activity_channel_id` (which can post a truncated activity feed **every** sync).

When enabled, Gitcord posts **one** maintainer digest per ISO week after a successful `run-once` (default: Sunday ≥ 12:00 UTC). No `/digest` slash command.

```yaml
discord:
  digest:
    enabled: true
    channel_id: "YOUR_MENTOR_CHANNEL_ID"
    weekday_utc: 6   # Sunday
    hour_utc: 12
    lookback_days: 7
    top_n: 5
```

Requires `runtime.mode: active` and `discord.permissions.write: true`. Default is **off** until you set a channel.

What it contains (built from the local SQLite only — no extra GitHub calls):

- **Pulse:** PRs merged, issues closed/opened, active repos in the window.
- **Top contributors:** by merged PRs, bots excluded. Shown by **GitHub login only** — no Discord mentions, so the post never reveals which Discord account is linked to which GitHub account.
- **Needs attention:** open tracked PRs, new PRs still open, and the 5 oldest open PRs by human authors (link to GitHub + the Gitcord post).

Preview the exact post before enabling it (read-only; nothing is sent and the weekly dedupe is not touched):

```bash
docker compose run --rm bot --config /app/config/config.yaml digest-preview
```

### Manual one-off

```bash
docker compose run --rm bot --config /app/config/config.yaml run-once
```

### Connect repos to channels from Discord (`/pr-channel`)

Mentors can route a repo's **PR-opened and issue-opened** posts to a channel or thread without editing `gitcord.yaml` or restarting the bot:

| Command | What it does |
| ------- | ------------ |
| `/pr-channel set repo:<name> [channel:<channel or thread>]` | Post the repo's new PRs and issues to `channel` (default: where you run it). Re-running moves the repo. |
| `/pr-channel remove repo:<name>` | Delete the route set from Discord. If `gitcord.yaml` also maps the repo, it falls back to that channel. |
| `/pr-channel list [all:true]` | Repos posting to this channel, or every route grouped by channel (`config` = `gitcord.yaml`, `discord` = set with the command). |

- **Who:** `discord.command_permissions.pr-channel`; when that key is absent, the `sync` rule applies (Mentor + admins in AOSSIE / SN).
- **Layering:** routes are stored in SQLite (`repo_channel_routes`, shared by bot and scheduler on the same volume) and applied on top of `gitcord.yaml` at every sync. A Discord route overrides the YAML channel for that repo. With `repos.mode: allow` the repo is added to the scan list automatically; deny-listed repos are refused.
- **Checks:** the repo must exist in the org; forum channels are rejected (pick a post inside the forum); the bot must have **View Channel**, **Send Messages** (or **Send Messages in Threads**) and **Embed Links** there.
- **Only new activity:** PRs and issues opened after the route is set are posted on the next sync (scheduler or `/sync`); already-open PRs are not re-posted.
- Posting still needs `discord.notifications.pr_opened` / `issue_opened`, `runtime.mode: active` and `discord.permissions.write: true`. Every set/remove is appended to `audit_events.jsonl`.

---

## Production and Maintainability Notes

- **Reproducibility**: Same image and config produce the same behavior; use tagged images if you need to pin versions.
- **Secrets**: Never bake tokens into the image; use `.env` or a secrets manager and `env_file` / env.
- **Updates**: Rebuild with `docker compose build --no-cache` after dependency or code changes; config and data are unchanged.
- **Logs**: Use `docker compose logs -f bot` for live logs; log level is controlled by config `runtime.log_level`.
- **Scheduled sync**: Use `sync-scheduler` profile or host cron; with 15 AOSSIE repos expect **10–30+ minutes** per run.
- **Handover and migration**: When moving stacks between machines, use `./scripts/gitcord-handover pack [--encrypt]` and `restore` per [HANDOVER-EASY.txt](../HANDOVER-EASY.txt) and [HANDOVER.md](HANDOVER.md). Security notice: the archive contains credentials (`.env` tokens, GitHub App private key, databases) in plaintext unless `--encrypt` is used; only transfer over a trusted channel, keep passphrases separate, and delete the archive once restored.
