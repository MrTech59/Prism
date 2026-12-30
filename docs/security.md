# Prism Security Guide (1.0 hardened defaults)

This document describes the Phase 1 security hardening: secure defaults,
administrator controls, migration notes, and known residual risks.

## Security defaults

| Area | Default | How to change |
|---|---|---|
| Code execution backend | Isolated Docker (`docker`) | Admin `PUT /settings` `code_exec_backend` |
| Container network | `none` | Admin `code_exec_network=bridge` |
| Container user | `1000:1000` (non-root) | `code_exec_user` app setting (root UID/GID rejected) |
| Coding tools (`run_code` / `run_shell`) | Off, admin-only when enabled | Admin `coding_mode=true`; optional `code_exec_users_enabled=true` |
| Local host execution | Disabled; requires explicit approval | Admin `PUT /settings` with `code_exec_backend=local` **and** `approve_unrestricted_execution=true` |
| Autonomous coder | Admin-only, Docker-only | `coder_enabled` (admins only) |
| MCP server config | Admin-only; credentials redacted | Admin `/mcp/servers` |
| MCP user access | None until granted per-user, per-server | Admin `/mcp/permissions/{user_id}` |
| MCP tool access | Conservative `write` unless read-only annotation or explicit `read` policy | Server `tool_permissions` |
| MCP private/LAN URLs | Rejected unless `allow_local_network=true`; cloud metadata always blocked | Admin server config |
| Browser MCP auth | `Authorization: Bearer` header only (no `?token=`) | `BROWSER_MCP_TOKEN` |
| Registration | Configurable `open` / `invite` / `closed`; installers ship `.env.example` with `invite` | Admin `registration_mode` / `AUTH_REGISTRATION_MODE` |
| Login throttling | 5 failures / 15 min per account+IP, 20 / 15 min per IP | `LOGIN_*` env vars |
| Sessions | Random 384-bit tokens, stored as SHA-256 hashes, 7-day expiry | `SESSION_TTL_HOURS` |
| Legacy admin token | Disabled unless `API_TOKEN` is explicitly set; no `changeme` default | `.env` or admin Settings |
| CORS | Explicit origins only (defaults to `localhost:8080`/`127.0.0.1:8080`) | `CORS_ALLOWED_ORIGINS` |
| Security headers | CSP, `X-Content-Type-Options`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy`, `Permissions-Policy`, conditional HSTS | `app/main.py` |
| Uploads | Magic-byte validation, canonical types, 10 MB cap, documents download as opaque attachments | `/uploads` |
| Audit API | Admin-only (webhook remains HMAC-authenticated) | n/a |
| Service accounts | `prism` (app), `prism-browser` (browser MCP) | systemd units / `install.sh` |
| Web self-update | Disabled; updates via root `install.sh --update` | `SELF_UPDATE_ENABLED=true` (root only) |

## How administrators enable code execution

1. Configure a Docker host for code execution:
   - Remote: set `CODE_EXEC_HOST=user@host` in `.env` or use the admin
     Settings API (`code_exec_host`). The SSH account needs permission to
     run `docker run` and manage the workspace directories. For least
     privilege, use a dedicated account with Docker access rather than
     `root`, and restrict its authorized_keys command if possible.
   - Local: set `CODE_EXEC_HOST=local` (or leave empty) and ensure the
     `docker` CLI is available to the `prism` service account.
2. Build the execution image (for example `prism-dev:latest`). It should
   contain Python 3 and bash and must not require root at runtime.
3. Enable tools in Settings / API:
   ```json
   PUT /settings
   {
     "coding_mode": true,
     "code_exec_backend": "docker",
     "code_exec_network": "none"
   }
   ```
4. By default only administrators can use `run_code` / `run_shell`.
   `code_exec_users_enabled=true` allows regular users to use the
   **sandboxed Docker** tools with per-user workspaces
   (`/opt/prism-workspace/users/<id>`). Unrestricted local execution is
   always admin-only and still requires the explicit approval flag.

### Unrestricted local execution (discouraged)

Enabling host execution requires both the backend change and an explicit
confirmation in the same request:

```json
PUT /settings
{
  "code_exec_backend": "local",
  "approve_unrestricted_execution": true
}
```

Local execution runs as the unprivileged `prism` service account with a
configured workspace, timeouts and a minimal environment, but it is not a
security boundary. Use isolated Docker for untrusted code.

### Docker execution requirements

Containers are launched with:

- `--network none` (unless an admin sets `bridge`)
- `--cap-drop ALL`, `--security-opt no-new-privileges`
- `--user 1000:1000` (non-root, root UID/GID rejected)
- `--pids-limit 256`, `--memory 1g`, `--memory-swap 1g`, `--cpus 1`
- writable `/tmp` tmpfs only; workspace bind mount is the only host path
- no Docker socket, no privileged mode, no host root credentials

The Docker host must have a workspace directory owned by the configured
container UID/GID (the app attempts `chown` over SSH when possible). The
coding agent runs the same way with stricter caps and `/work` as the only
mount; the host `/root/.wrongstack` directory is no longer bind-mounted.
The coding-agent image must make the `wstack` binary available to a
non-root user (on `PATH` or at `/opt/wrongstack/bin/wstack`). The coding
agent uses `--network bridge` so it can reach the configured LLM API; all
other container isolation flags still apply.

## How MCP permissions work

- Server configuration (commands, URLs, env, headers, OAuth) is
  admin-only. API responses redact `env`/`headers` values, returning only
  key names and `has_env`/`has_headers` booleans.
- Private/loopback/LAN URLs require `allow_local_network: true` on the
  server; cloud metadata hosts (`169.254.169.254`, `metadata.google.internal`,
  etc.) and non-HTTP(S) schemes are always rejected. OAuth discovery,
  registration and token endpoints are validated the same way.
- Stdio MCP servers receive a minimal environment allowlist plus their
  configured `env`; they never inherit `API_TOKEN`, `NIM_API_KEY`, or
  other Prism process secrets.
- Per-user grants are managed by admins:
  ```http
  PUT /mcp/permissions/{user_id}
  {"servers": {"browser": "read", "filesystem": "write"}}
  ```
  Valid values are `read`, `write` (granting `write` is the explicit
  administrator approval for write-capable/sensitive operations) or
  `none`/omitted to revoke.
- Tool-level policy: an explicit `tool_permissions` map on the server
  config wins (`read`, `write`, `blocked`). Otherwise an MCP
  `readOnlyHint` annotation classifies the tool as `read`; everything
  else defaults to `write`. Users with `read` grants can only invoke
  `read` tools. `blocked` tools are denied to everyone, including admins.
- The chat tool loop and `POST /mcp/call` enforce the same server-side
  checks. There is no fallback from an unprefixed tool name to the first
  configured server.
- Browser MCP requires the bearer token in the `Authorization` header;
  `?token=` is ignored. When no token is configured, the server refuses
  to bind to a non-loopback address. Exposing on LAN automatically
  generates a token.

## How registration is configured

Registration mode resolution order:

1. App setting `auth_registration_mode` (`open`, `invite`, `closed`)
2. Legacy `auth_registration_open` (`1` = open, `0` = closed)
3. Environment `AUTH_REGISTRATION_MODE` (library default `open`; the
   shipped `.env.example` and installers use `invite`)

The first account can always register and becomes the administrator,
even in `invite`/`closed` mode. After that:

- `open`: self-registration allowed
- `invite`: requires a single-use admin invitation code; admins create
  codes with `POST /auth/invites` (plaintext is returned once, the hash
  is stored, codes expire) and can revoke unused codes.
- `closed`: only admins can create accounts via `POST /auth/users`.

Registration requests can never set a role; role injection is ignored.
Admins can list/revoke sessions, reset passwords and revoke sessions for
other users. The last administrator cannot be deleted.

## Authentication and sessions

- Passwords: PBKDF2-HMAC-SHA256, 600,000 iterations, per-user salt;
  legacy 200,000-iteration hashes remain verifiable and are upgraded on
  successful login.
- Session tokens: `secrets.token_urlsafe(48)`, stored as SHA-256 in
  `auth_tokens` with `expires_at`; logout and password changes revoke
  sessions. Query-string tokens are accepted only for `GET
  /uploads/{id}/file` for Android image-loader compatibility; all other
  endpoints require the `Authorization: Bearer` header.
- The legacy `API_TOKEN` env/token is optional and disabled unless set.
  It remains a virtual admin for compatibility; prefer account sessions.

## Deployment and privilege separation

- `install.sh --service` creates system users `prism` and
  `prism-browser`, owns runtime directories (`data/`, `backups/`,
  `browser_mcp/`, `browser_data/`), and installs systemd units that run
  the app and browser MCP as those unprivileged users.
- The units enable `NoNewPrivileges`, `ProtectSystem=strict`,
  `ProtectHome=true`, `PrivateTmp`, capability bounding set removal and
  narrow `ReadWritePaths`. The browser unit also gets memory/task caps.
- Privileged operations stay in the root installer (`install.sh
  --update`, service management). The web-triggered self-update endpoint
  is disabled by default and requires root if explicitly enabled.
- `.env` is root:prism mode 640; `/etc/prism-browser.env` is
  root:prism-browser mode 600 (read by systemd before privilege drop).
- Keep Prism behind HTTPS (Caddy/nginx). Set
  `CORS_ALLOWED_ORIGINS=https://your-prism-host` and optionally
  `ALLOWED_HOSTS=your-prism-host` for internet-facing installs.

## Migration from pre-1.0 installations

The first account created on a brand-new database becomes the
administrator. Complete initial registration immediately after install and
before exposing Prism to untrusted networks.

1. Back up `.env` and `data/*.db` (`sudo ./install.sh --update` does this).
2. Deploy the new code and re-apply the hardened service definitions:
   `sudo ./install.sh --update --service`. This creates the `prism` /
   `prism-browser` accounts, fixes runtime directory ownership and installs
   the unprivileged systemd unit. Stop any old root-run unit first. On
   startup:
   - existing plaintext `auth_tokens` rows are migrated to SHA-256
     `token_hash` rows with the configured session TTL;
   - existing MCP server entries without `allow_local_network` retain
     their configured destinations as trusted legacy entries (the admin
     UI/API marks new entries explicitly);
   - existing passwords remain valid and are rehashed on next login.
3. If you use local host execution, explicitly approve it as shown above;
   otherwise set `code_exec_backend=docker` and configure
   `CODE_EXEC_HOST`.
4. Set `AUTH_REGISTRATION_MODE=invite` (or `closed`) and
   `CORS_ALLOWED_ORIGINS` in `.env` if not already present.
5. If you previously relied on the default `API_TOKEN=changeme`, set a
   strong token or remove the env line and use account login.
6. If you use the bundled browser MCP, re-run the installer with the
   browser option selected (as root, so it installs the `prism-browser`
   service and `/etc/prism-browser.env`) or re-save the server with
   `allow_local_network: true`, and ensure it runs the new
   bearer-header-only middleware. Old `?token=` client URLs must be
   switched to the `Authorization` header.
7. Existing accounts, conversations, files, memories, projects, tasks
   and audit data keep their ownership. Deleting a user now also removes
   that user's rows and uploaded files.

### Breaking changes

- Default execution backend is Docker; local execution requires explicit
  approval. Coding tools are off until enabled; ordinary users do not
  get them unless `code_exec_users_enabled=true`.
- MCP servers are no longer usable by ordinary users by default; admins
  must grant per-user access. MCP server API responses no longer contain
  secret values.
- Private/loopback MCP URLs require `allow_local_network: true` for new
  entries.
- Audit read APIs are admin-only.
- Query-string bearer tokens are limited to attachment downloads.
- Browser MCP rejects `?token=`; use the `Authorization` header.
- `AUTH_REGISTRATION_MODE` defaults to `open` when no env/setting is
  present for backwards compatibility, but `.env.example` and the
  installers set `invite`.
- Web self-update is off by default; use `install.sh --update`.

## Android emulator access

The optional prism-android container exposes noVNC on TCP 6080. The
installer generates an eight-character alphanumeric VNC password and
stores it in a mode-0600 file on the Docker host; the container receives
that file read-only at /run/secrets/vnc-password. The entrypoint refuses
to start without a valid secret and configures x11vnc with VNC
authentication. The VNC server itself listens only on container loopback.

The installer defaults the published host binding to 127.0.0.1. For a
remote Docker host, choose a private interface and apply host firewall
rules allowing TCP 6080 only from the Prism server and trusted
administrators. Prefer an SSH tunnel or authenticated TLS reverse proxy
for access across untrusted networks. VNC's legacy password protocol is
limited to eight characters and is not strong internet-facing
authentication. Do not publish this port directly to the public internet.

## Known residual risks / operational notes

- The Docker host SSH account (and any account in the Docker group) is
  effectively host-privileged. Use a dedicated non-root Docker account
  with restricted SSH keys and do not expose SSH credentials to users.
- Android emulator container (`prism-android`) requires an eight-character
  VNC password supplied through a read-only Docker secret-file mount.
  x11vnc listens only on container loopback; noVNC is published on the
  selected host IPv4 address (installer default: 127.0.0.1). VNC's legacy
  authentication is not a substitute for a firewall or encrypted transport.
  Prefer loopback plus an SSH tunnel; if binding to a private interface,
  restrict TCP 6080 to the Prism host and trusted administrators. Never
  expose it directly to the public internet.
- MCP OAuth access/refresh tokens and server env/headers are stored in
  the SQLite database. Protect database files (`data/`, mode 700 in the
  systemd install) and backups.
- Legacy `API_TOKEN` has no expiry; rotate it in `.env`.
- Audit webhook secrets are shown to admins via `/audit/repos/{id}/webhook-info`
  because they must be copied into GitHub; do not share admin tokens.
- The browser agent can navigate to arbitrary URLs by design; treat it as
  a privileged admin tool and only grant MCP access to trusted users.
- In-memory login throttling is per-process. If you run multiple Prism
  workers behind a proxy, move throttling to a shared store.
