# Gitcord — Local handover

**Start here:** [`HANDOVER-EASY.txt`](../HANDOVER-EASY.txt) (plain language).

**One tool:** `./scripts/gitcord-handover`

| Who | Command |
| --- | --- |
| Old PC | `./scripts/gitcord-handover pack [--encrypt]` → one file on Desktop (`.tar.gz` or `.tar.gz.gpg`) |
| New PC | `./scripts/gitcord-handover restore /path/to/that-file` (auto-detects encryption) |
| Old PC after move | `./scripts/gitcord-handover stop-old` |
| Anyone | `./scripts/gitcord-handover check` |

**AI:** paste [`HANDOVER_AI_PROMPT.md`](HANDOVER_AI_PROMPT.md) into Cursor and give the archive path.

## Authentication Scope (GitHub App-only)

`scripts/gitcord-handover` (`pack` / `restore`) is intentionally **GitHub App-only** for the dual-stack AOSSIE + Stability Nexus deployment. It requires:

- `gitcordapp.pem` inside the handover bundle (and `GITCORD_PEM_HOST` pointing to the host key path; defaults to `~/privateKeys/gitcordapp.pem` on restore).
- `docker-compose.github-app.yml` present alongside `docker-compose.yml` to mount `/secrets/gitcordapp.pem:ro`.

For PAT-only single-stack deployments (no `.pem` file or `GITCORD_PEM_HOST` needed), use `docker compose up -d` directly instead of `scripts/gitcord-handover`. See [DOCKER.md — GitHub Authentication](DOCKER.md#github-authentication-pat-vs-github-app).

## Rules & Security

- Archive contains sensitive credentials (`.env` tokens, GitHub App private key, database).
- Without `--encrypt`, secrets are stored in plaintext. Only transfer over a trusted channel (e.g. secure USB).
- With `--encrypt`, secrets are encrypted with AES-256 (passphrase-protected). Keep the passphrase separate from the archive file.
- Delete the archive from both machines after `restore` is complete and verified.
- Do not commit or upload the archive (`.tar.gz` or `.tar.gz.gpg`) to public GitHub or untrusted storage.
- Do not run bots on two PCs with the same Discord token.
- Keep AOSSIE and Stability Nexus separate (the script already does).

## Details

Docker background: [DOCKER.md](DOCKER.md). Safety: [AGENTS.md](../AGENTS.md).
