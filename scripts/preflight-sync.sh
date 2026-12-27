#!/usr/bin/env bash
# Fail fast before run-once if config would bulk-assign issues or request PR reviews.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

CONFIG_HOST="${GITCORD_CONFIG:-config/config.yaml}"
CONFIG_BASENAME="$(basename "$CONFIG_HOST")"
CONFIG_CONTAINER="/app/config/${CONFIG_BASENAME}"

if [[ ! -f "$CONFIG_HOST" ]]; then
  echo "Config not found: $CONFIG_HOST" >&2
  exit 1
fi

# shellcheck source=scripts/compose-args.sh
source "$ROOT/scripts/compose-args.sh"

if [[ -f .env ]]; then
  gitcord_set_compose_args docker-compose.yml
  docker compose "${COMPOSE_ARGS[@]}" run --rm --no-TTY bot \
    --config "$CONFIG_CONTAINER" preflight-sync
else
  ghdcbot --config "$CONFIG_HOST" preflight-sync
fi
