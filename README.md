# Prism

Self-hosted ChatGPT-style backend + web dashboard. FastAPI proxies to [NVIDIA NIM](https://build.nvidia.com) models for chat, vision, and document understanding — with a built-in chat UI, conversation history, and token auth. Includes an Android companion app (Kotlin/Compose) in `android/`.

## Features

- **Streaming chat** — SSE token-by-token responses via `POST /chat/completions`
- **Model routing** — fast text model by default, vision model auto-selected for image messages
- **Reasoning support** — chain-of-thought streams as separate `reasoning` events; collapsible "Thinking" UI
- **Markdown rendering** — bold, italic, code, headers, lists, tables, links
- **Attachments** — images (png/jpg/webp/gif) sent as vision input; text files & PDFs extracted into context (10 MB cap)
- **Conversations** — persistent history in SQLite, auto-titled, rename/delete supported
- **Projects** — folder system for grouping conversations in the sidebar
- **Adaptive memory** — the assistant remembers facts about you (`memory__*` tools), injected into relevant replies; manage in Settings → Memory
- **Agent tools (MCP)** — connect any MCP server (browser automation, APIs, etc.); tool calls stream into the collapsible Thinking section
- **Agent view** — live SSE preview of the agent's browser with click/type forwarding and a take-control mode to pause the agent and drive it yourself
- **Code execution** — `run_code` (Python) and `run_shell` (bash) tools in a persistent `/workspace`, locally or in Docker on a remote host; coding mode toggle in Settings → Advanced
- **Package tracking** — `track_package` tool across 500+ carriers via lastscanned.com (free tier, optional API key)
- **Telegram bot** — notifications when agent tasks finish, plus `/status`, `/tasks`, and chat commands; scheduled tasks (daily/interval) push results to Telegram
- **Voice** — speech-to-text input and Piper TTS read-aloud replies
- **Auth** — bearer token (`API_TOKEN` env var, changeable in Settings → Advanced)
- **Dashboard** — single-page chat UI served at `/` (no build step)

## Models (configured via env)

| Role | Default model | Notes |
|---|---|---|
| Primary chat | `nvidia/nemotron-3-ultra-550b-a55b` | ~1s first token |
| Secondary | `moonshotai/kimi-k3.1-pro` | deep reasoning, slow (~30–150s) |
| Vision | `moonshotai/kimi-k3.1-pro` | auto-used when images present |

Any NIM model ID can be passed per-request via the `model` field.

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

The installer creates a venv, installs deps, writes `.env` (auto-generates a
random dashboard password if you skip it), downloads the Piper voice model,
seeds default settings, and optionally installs a `prism` systemd service.
It prints your dashboard URL + password at the end.

**Windows:** `install.ps1` does the same (venv, deps, `.env` prompts, voice
model, settings seed) — no service install, it prints the uvicorn command.

**Manual install:**

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt   # Linux: venv/bin/pip
copy .env.example .env                        # then edit .env
venv\Scripts\uvicorn app.main:app --port 8080
```

Open http://localhost:8080 and log in with your `API_TOKEN`.

### Configuration (`.env`)

| Variable | Description |
|---|---|
| `NIM_API_KEY` | API key from [build.nvidia.com](https://build.nvidia.com/settings) |
| `NIM_CHAT_MODEL` | Primary chat model |
| `NIM_CHAT_MODEL_SECONDARY` | Secondary model |
| `NIM_VISION_MODEL` | Model for image attachments |
| `API_TOKEN` | Bearer token clients must send |
| `HOST` / `PORT` | Bind address (default `0.0.0.0:8080`) |
| `DATABASE_URL` | SQLite path (default `sqlite:///./data/ai_server.db`) |
| `UPLOAD_DIR` | Attachment storage (default `./data/uploads`) |

## API

All endpoints except `/health` and `/` require `Authorization: Bearer <API_TOKEN>` (or `?token=` for file downloads).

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

## Deployment (Linux / LXC)

```bash
sudo mkdir -p /opt/ai-server
# copy project files, then:
cd /opt/ai-server
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in values

sudo cp systemd/ai-server.service /etc/systemd/system/
sudo systemctl enable --now ai-server
```

Serves on port 8080. For HTTPS put it behind nginx/caddy.

## Development

```bash
# benchmark model latency
venv/Scripts/python scripts/bench_models.py

# sample files for attachment testing
sample-files/homebrew-recipes.pdf
```

## Roadmap

- [x] Voice: STT (NIM ASR) + local TTS
- [ ] PDF OCR / scanned-document support
- [x] Android companion app
- [ ] Multi-user accounts
