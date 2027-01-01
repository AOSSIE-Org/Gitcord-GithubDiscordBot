#!/usr/bin/env bash
# Shared helper to detect whether Docker Compose resolves GitHub App PEM config.
# Used by scripts/preflight-sync.sh and scripts/scheduled-run-once.sh.

gitcord_uses_github_app_compose() {
  local compose_file="${1:-docker-compose.yml}"

  if [[ -n "${GITCORD_PEM_HOST:-}" && -n "${GITCORD_PEM_HOST//[[:space:]]/}" ]]; then
    return 0
  fi
  if [[ -n "${GITHUB_APP_PRIVATE_KEY_PATH:-}" && -n "${GITHUB_APP_PRIVATE_KEY_PATH//[[:space:]]/}" ]]; then
    return 0
  fi

  local compose_json
  compose_json="$(docker compose -f "$compose_file" config --format json)" || return 2

  local py_bin
  if command -v python3 >/dev/null 2>&1; then
    py_bin=python3
  elif command -v python >/dev/null 2>&1; then
    py_bin=python
  else
    echo "python3 or python is required to inspect Docker Compose config JSON" >&2
    return 2
  fi

  "$py_bin" -c '
import json, sys
data = json.load(sys.stdin)
env = (data.get("services") or {}).get("bot", {}).get("environment") or {}
for key in ("GITCORD_PEM_HOST", "GITHUB_APP_PRIVATE_KEY_PATH"):
    val = env.get(key)
    if val is not None and str(val).strip():
        sys.exit(0)
sys.exit(1)
' <<<"$compose_json"
}

gitcord_set_compose_args() {
  local compose_file="${1:-docker-compose.yml}"
  COMPOSE_ARGS=(-f "$compose_file")

  local rc=0
  gitcord_uses_github_app_compose "$compose_file" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    if [[ ! -f docker-compose.github-app.yml ]]; then
      echo "Missing docker-compose.github-app.yml (required when GitHub App PEM is configured)" >&2
      exit 1
    fi
    COMPOSE_ARGS+=(-f docker-compose.github-app.yml)
  elif [[ "$rc" -ne 1 ]]; then
    exit "$rc"
  fi
}
