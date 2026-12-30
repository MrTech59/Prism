# Prism

Self-hosted AI workspace with a ChatGPT-style web dashboard and FastAPI backend. Model inference is provided by external [NVIDIA NIM](https://build.nvidia.com) endpoints configured by the operator; Prism does not bundle or host model weights or inference. Includes conversation history, account authentication, and an Android companion app (Kotlin/Compose) in `android/`.

## Features

- **Streaming chat** — SSE token-by-token responses via `POST /chat/completions`
- **Model routing** — fast text model by default, vision model auto-selected for image messages
- **Reasoning/status display** — model-provided reasoning or status events can be shown separately from answer text in a collapsible "Thinking" UI; availability and content depend on the selected model
- **Markdown rendering** — bold, italic, code, headers, lists, tables, links
- **Attachments** — images (png/jpg/webp/gif) sent as vision input; text files & PDFs extracted into context (10 MB cap)
- **Conversations** — persistent history in SQLite, auto-titled, rename/delete supported
- **Projects** — folder system for grouping conversations in the sidebar
- **Adaptive memory** — the assistant remembers facts about you (`memory__*` tools), injected into relevant replies; manage in Settings → Memory
- **Agent tools (MCP)** — connect any MCP server (browser automation, APIs, etc.); tool calls stream into the collapsible Thinking section
- **Agent view** — live SSE preview of the agent's browser with click/type forwarding and a take-control mode to pause the agent and drive it yourself
- **Code execution** — `run_code` (Python) and `run_shell` (bash) tools in a persistent `/workspace`, sandboxed in non-root, network-isolated Docker containers by default (admin-only unless explicitly opened to users); coding mode toggle in Settings → Advanced
- **Package tracking** — optional `track_package` integration using an external tracking provider (coverage and availability depend on that provider), plus carrier-direct tracking links
- **Security auditor** — continuous GitHub repo auditing: managed clones, Semgrep SAST + Gitleaks secrets + OSV dependency scanning in a network-isolated Docker sandbox, AI triage and bounded investigation, webhook + polling triggers, findings dashboard with status tracking, Telegram alerts
- **Telegram bot** — notifications when agent tasks finish, plus `/status`, `/tasks`, and chat commands; scheduled tasks (daily/interval) push results to Telegram
- **Voice** — speech-to-text through a configured NVIDIA NIM ASR endpoint and local Piper TTS read-aloud replies
- **Auth** — multi-user accounts (register/login, per-user data isolation, hashed expiring sessions, login throttling, invitation-only registration option) plus an optional server-token fallback for admins (`API_TOKEN` env var, changeable in Settings → Advanced)
- **QR device pairing** — scan a QR from the app to sign in without typing URL/credentials; admins can pair a device to any account from Settings → Users
- **QR login approval (Prism Defender)** — Steam Guard-style web sign-in: the login page shows a QR, you approve it in the Android app's Defender screen, and the browser session is issued — no password on shared machines
- **Android app** — full companion: streaming chat, voice in/out, attachments & vision, notifications with unread badges, bottom taskbar (Chats · Defender · Alerts · Settings), LAN auto-discovery, QR pairing, share-to-Prism
- **Document search (RAG)** — uploaded PDFs/docs embedded locally (bge-small) with hybrid vector + FTS5 keyword search; per-chat toggle and an index manager (reindex/remove) in Settings → Memory
- **Prompt personas** — reusable system prompts assigned per conversation (global or private)
- **Export & usage** — download any conversation as Markdown; token spend tracked globally and per-chat
- **In-app notifications** — scheduled-task results, auditor alerts, and deep links into the result conversation
- **Full-text search** — search message content across all conversations
- **Dashboard** — single-page chat UI served at `/` (no build step)

## Models (configured via env)

| Role | Default model | Notes |
|---|---|---|
| Primary chat | `nvidia/nemotron-3-ultra-550b-a55b` | Default in `.env.example`; availability depends on NVIDIA NIM |
| Secondary | `mistralai/mistral-large-4-1t-a52b` | Default secondary model in `.env.example` |
| Vision | `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | Default vision model in `.env.example`; auto-used when images are present |

Defaults are examples and may need changing to models available to your NVIDIA NIM account. Any supported NIM model ID can be passed per-request via the `model` field.

## Quick start

**One-command install** (Debian/Ubuntu, incl. Proxmox LXC — run as root):

**One-liner install** (no clone needed — the script fetches the repo):

```bash
# Linux (Debian/Ubuntu — also works on Proxmox LXC) / WSL
curl -fsSL https://raw.githubusercontent.com/MrTech59/Prism/main/install.sh | bash -s -- --service

# Windows (PowerShell)
irm https://raw.githubusercontent.com/MrTech59/Prism/main/install.ps1 | iex
```

Or clone and run it:

```bash
git clone https://github.com/MrTech59/Prism.git && cd Prism
./install.sh --service        # interactive: prompts for NIM key, password, Telegram
./install.sh --yes --service  # non-interactive defaults
./install.sh --update         # backup .env + database, pull latest + reinstall deps
```

The installer creates a virtual environment, installs Python dependencies, writes .env (including a generated random legacy dashboard token when needed), downloads the Piper voice model, seeds secure defaults (Docker execution, no network, coding tools off), and can install a systemd service running as the unprivileged prism user. Installation time depends on network speed, model downloads, host resources and optional components. Protect .env and never commit it.

**NVIDIA NIM eligibility:** Free NVIDIA Developer Program/API Catalog access is intended for prototyping, research, development and testing. NVIDIA's hosted API trial terms restrict trial access to evaluation and require a separate subscription for production use. NVIDIA's NIM FAQ says production deployments require NVIDIA AI Enterprise. Exact entitlements vary between hosted API services, downloadable NIM microservices, NIM/NIM Certified offerings and separate product agreements. Before serving real end users or using NIM commercially, check the current terms for the exact service and model and obtain the required subscription or licence. A free API key alone is not production-use permission. See [NVIDIA's NIM FAQ](https://docs.api.nvidia.com/nim/docs/product), [NVIDIA API Trial Terms](https://assets.ngc.nvidia.com/products/api-catalog/legal/NVIDIA%20API%20Trial%20Terms%20of%20Service.pdf), and [NVIDIA Technology Access Terms](https://developer.nvidia.com/legal/terms).

Optional extras (both default to no, `--yes` skips them): the installer
can deploy the **Android emulator** container (`docker/prism-android`)
to a local or SSH-reachable Docker host — enabling the agent-view Android
tab and `android_*` chat tools — and register a **browser MCP server**
URL for browser tools (authorize it afterwards in Settings → MCP servers).

**Windows:** `install.ps1` does the same (venv, deps, `.env` prompts, voice
model, settings seed) — no service install, it prints the uvicorn command.

**Manual install:**

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt   # Linux: venv/bin/pip
copy .env.example .env                        # then edit .env
venv\Scripts\uvicorn app.main:app --port 8080
```

Open http://localhost:8080. The first account to register becomes the
administrator (registration is invite-only in the shipped `.env.example`;
configure `AUTH_REGISTRATION_MODE=open|invite|closed`). Legacy clients can
log in with `API_TOKEN` if set.

> **Security:** Read [docs/security.md](docs/security.md) and
> [SECURITY.md](SECURITY.md) before exposing Prism to untrusted networks.
> The optional Android emulator uses VNC authentication and binds to a
> selected host interface; keep it on loopback or a firewalled private
> network and use an SSH tunnel for remote access where possible.

### Configuration (`.env`)

| Variable | Description |
|---|---|
| `NIM_API_KEY` | API key from [build.nvidia.com](https://build.nvidia.com/settings) |
| `NIM_CHAT_MODEL` | Primary chat model |
| `NIM_CHAT_MODEL_SECONDARY` | Secondary model |
| `NIM_VISION_MODEL` | Model for image attachments |
| `NIM_ASR_URL` | NVIDIA NIM speech-to-text endpoint for voice input (set in `.env`) |
| `API_TOKEN` | Optional legacy admin bearer token (disabled if empty; no default) |
| `HOST` / `PORT` | Bind address (default `0.0.0.0:8080`) |
| `DATABASE_URL` | SQLite path (default `sqlite:///./data/ai_server.db`) |
| `UPLOAD_DIR` | Attachment storage (default `./data/uploads`) |
| `CORS_ALLOWED_ORIGINS` | Explicit comma-separated browser origins (no wildcards) |
| `AUTH_REGISTRATION_MODE` | `open`, `invite` (shipped `.env.example`) or `closed` |
| `SESSION_TTL_HOURS` | Account session lifetime (default 168) |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_WINDOW_SECONDS` | Login brute-force throttling |
| `CODE_EXEC_HOST` | Docker host for isolated execution (`user@host` or `local`) |
| `SELF_UPDATE_ENABLED` | Web-triggered privileged update (default `false`) |

## API

All data endpoints except `/health`, `/`, and the HMAC-authenticated audit
webhook require `Authorization: Bearer <session-or-API-token>`. Query-string
`?token=` is accepted only by `GET /uploads/{id}/file` for the Android image
loader. Admin-only routes include `/settings` writes, `/mcp` server config,
`/workspace`, `/audit` reads and writes, user management, invites, and
voice model management. MCP calls use per-user permissions granted by an
administrator.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Health check |
| GET | `/chat/models` | Configured chat models |
| POST | `/chat/completions` | Send message, SSE stream (`conversation_id`, `message`, `model`, `attachments[]`, `reasoning_effort`) |
| GET | `/chat/{id}/messages` | Message history with attachment metadata |
| GET/POST | `/conversations` | List / create conversations |
| GET/PATCH/DELETE | `/conversations/{id}` | Get, rename, delete |
| POST | `/uploads` | Upload attachment (multipart `file`) |
| GET | `/uploads/{id}/file` | Download attachment |

### SSE event format

```
data: {"reasoning": "..."}   // thinking delta (reasoning models)
data: {"delta": "..."}       // answer delta
data: {"done": true, "conversation_id": 3}
data: {"error": "..."}
```

## Security auditor

Continuous auditing of GitHub repositories (public repos work out of the box; private repos need a GitHub token with `repo` scope saved on the repo record).

- **Pipeline** — managed clones (fetch-only, never re-cloned) → Semgrep (SAST) + Gitleaks (secrets, redacted) + OSV-Scanner (dependencies) in a `--network none`, read-only Docker container → AI triage (verdicts capped below "confirmed"; only OSV gets confirmed) → bounded investigation agent for critical/high findings
- **Triggers** — manual audit, GitHub webhook (HMAC-SHA256 verified, delivery-id deduplicated), or polling fallback (default every 24h per repo, ≥15 min between GitHub API checks)
- **Isolation** — scanners run in the `prism-audit` image (`scanner/Dockerfile`) with no network and no host mounts; repo content is treated as untrusted data in all AI prompts
- **UI** — dashboard "Security" overlay: repos, findings (filter by severity/status/confidence, mark resolved/acknowledged/false-positive), per-commit audit history
- **Chat tools** — `audit_list_repos`, `audit_findings`, `audit_report` available to the assistant (Settings → Advanced → `audit_enabled`)

### Auditor API

All routes require auth except `/audit/webhook` (HMAC is the auth).

| Method | Endpoint | Description |
|---|---|---|
| GET/POST | `/audit/repos` | List / register repos (`repo_url`, `scan_interval_hours`, optional `github_token`) |
| GET/PATCH/DELETE | `/audit/repos/{id}` | Detail / update settings / remove |
| POST | `/audit/repos/{id}/audit` | Trigger manual audit |
| GET | `/audit/repos/{id}/webhook-info` | Webhook URL + secret for GitHub repo settings |
| GET | `/audit/findings` | Query findings (filters: repo_id, severity, status, validation, min_confidence, q) |
| GET/PATCH | `/audit/findings/{id}` | Detail / update status |
| GET | `/audit/jobs`, `/audit/jobs/{id}` | Job queue / job detail with per-scanner results |
| POST | `/audit/webhook` | GitHub webhook receiver (push/release/ping) |

### Auditor setup

```bash
# build the scanner image once on the docker host
ssh <code-exec-host> "cd <repo> && docker build -t prism-audit scanner/"
```

Set `code_exec_host` in Settings → Advanced (SSH target used for clones and scanner containers). For webhooks, copy the URL + secret from the repo's "webhook-info" into the GitHub repo's webhook settings (events: push, release) — polling works without it.

## Deployment (Linux / LXC)

```bash
git clone https://github.com/MrTech59/Prism.git /opt/prism
cd /opt/prism
sudo ./install.sh --service    # creates prism/prism-browser users + hardening
```

Serves on port 8080. `install.sh --service` creates dedicated unprivileged
service accounts (`prism` and `prism-browser`), sets ownership on runtime
directories, and installs a systemd unit with `NoNewPrivileges`,
`ProtectSystem=strict` and narrow write paths. The app never runs as root.
Keep host updates privileged (`sudo ./install.sh --update`); the web update
button is disabled by default. For HTTPS put it behind nginx/caddy and set
`CORS_ALLOWED_ORIGINS` and (optionally) `ALLOWED_HOSTS` for your public
hostname. Follow [docs/deployment-backups.md](docs/deployment-backups.md)
for firewall, secrets, backup and restore guidance.

## Project independence and legal information

Prism is an independent, community-developed project. It is not affiliated with, sponsored by, or endorsed by OpenAI, NVIDIA, Google, or any other third-party provider. Third-party product names and trademarks belong to their respective owners. References to integrations identify compatibility only and do not imply endorsement. Prism's use of a provider API does not imply that the provider has reviewed, approved or supports Prism.

Prism's source code is licensed under the MIT License; see [LICENSE](LICENSE). Third-party dependencies, model weights, voice models, scanner tools, container images and other assets may have separate licences and terms. See the initial [third-party licence inventory](docs/THIRD_PARTY_NOTICES.md); it is not a complete SBOM or a substitute for checking the exact release's dependencies and assets.

For operators preparing a hosted deployment, the repository includes an optional [privacy notice template](docs/PRIVACY_TEMPLATE.md) and [hosted-service terms template](docs/HOSTED_SERVICE_TERMS_TEMPLATE.md). These templates are for operators of hosted instances; they do not impose terms on people who simply download, modify or self-host the open-source software. They are not legal advice or ready-to-publish policies. Each hosted operator must complete them to reflect its actual data flows, providers, retention periods, pricing and business arrangements before inviting users or taking payment.

NVIDIA NIM and other external services have their own eligibility rules, usage limits, pricing, data-handling terms and acceptable-use policies. Operators must review the current terms directly with each provider before deploying Prism, especially for commercial or public-facing use. Prism does not grant rights to third-party APIs, models, model weights or services.

## Security

See [SECURITY.md](SECURITY.md) for vulnerability reporting,
[docs/security.md](docs/security.md) for the security model, and
[docs/deployment-backups.md](docs/deployment-backups.md) for deployment
and backup guidance. CI generates Python and Android CycloneDX SBOM artifacts
and runs dependency audits:

- code execution is Docker-isolated by default (non-root user, no network,
  dropped capabilities, memory/CPU/PID limits, no Docker socket); local
  execution requires explicit administrator approval
- MCP servers are admin-configured, credentials are redacted from API
  responses/logs, URLs are SSRF-validated, and per-user/tool read/write
  permissions must be granted by an admin
- uploads are content-validated and documents are served as opaque
  attachments; audit data is admin-only
- regression tests in `tests/test_security.py` cover the Phase 1 requirements

## Development

```bash
# benchmark model latency
venv/Scripts/python scripts/bench_models.py

# sample files for attachment testing
sample-files/homebrew-recipes.pdf
```

## Roadmap

- [x] Voice: STT (NIM ASR) + local TTS
- [x] PDF OCR — scanned PDFs are OCR'd via pymupdf + tesseract (first 10 pages)
- [x] Android companion app
- [x] Security auditor — GitHub repo monitoring, sandboxed SAST/secret/dependency scanning, AI triage + investigation
- [x] Multi-user accounts — per-user chats/projects/memory/uploads; first registrant is admin, legacy token = admin
- [x] Auditor: custom Semgrep rules and per-repo rule packs (global rules in Auditor config + per-repo YAML)
- [x] Auditor: GitHub webhook auto-registration — one-click from the repo card (push/release events, HMAC secret auto-generated)
- [x] Auditor: SARIF export — `GET /audit/repos/{id}/sarif` returns SARIF 2.1.0 for CI dashboards/code scanning
- [x] QR device pairing — app scans a QR to sign in; admins pair devices to any user
- [x] QR login approval — web "sign in with QR" approved via the Android app's Prism Defender screen
- [x] Android app polish — bottom taskbar, full-page Alerts/Settings/Defender, notifications, LAN auto-discovery
