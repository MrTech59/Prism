#!/usr/bin/env bash
# Prism installer — sets up the AI server on Debian/Ubuntu (incl. LXC).
#
# Usage:
#   git clone https://github.com/MrTech59/Prism.git && cd Prism
#   ./install.sh                      # interactive setup
#   ./install.sh --yes                # defaults, no prompts
#   ./install.sh --dir /opt/prism --service   # custom dir + systemd
#   ./install.sh --update             # backup config, pull latest + reinstall deps
set -euo pipefail

REPO_URL="https://github.com/MrTech59/Prism.git"
INSTALL_DIR="${PRISM_DIR:-}"
ASSUME_YES=0
USE_SERVICE=0
UPDATE_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --service) USE_SERVICE=1; shift ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    --update) UPDATE_ONLY=1; shift ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

say()  { printf '\033[1;36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN:\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

ensure_group() {
  # ensure_group NAME
  getent group "$1" >/dev/null 2>&1 || groupadd --system "$1"
}

ensure_user() {
  # ensure_user NAME HOME_DIR
  id -u "$1" >/dev/null 2>&1 || useradd --system --home-dir "$2" --shell /usr/sbin/nologin "$1"
}

setup_service_accounts() {
  # Must run as root. Keeps privileged install (here) separate from the
  # unprivileged accounts the services run as.
  [ "$(id -u)" = "0" ] || die "setup_service_accounts requires root"
  ensure_group prism
  ensure_user prism "$SRC_DIR/data"
  mkdir -p "$SRC_DIR/data" "$SRC_DIR/backups" "$SRC_DIR/browser_mcp" \
           "$SRC_DIR/browser_mcp/downloads" "$SRC_DIR/browser_data/home" "$SRC_DIR/browser_data/ms-playwright"
  # Repository stays root-owned/read-only for service accounts except for
  # runtime directories that need writes.
  chown -R prism:prism "$SRC_DIR/data" "$SRC_DIR/backups"
  chmod 700 "$SRC_DIR/data" "$SRC_DIR/backups"
  chown prism:prism "$SRC_DIR/browser_mcp"
  chmod 750 "$SRC_DIR/browser_mcp"
  [ -f "$SRC_DIR/.env" ] && chown root:prism "$SRC_DIR/.env" && chmod 640 "$SRC_DIR/.env"
  ensure_group prism
  ensure_user prism-browser "$SRC_DIR/browser_data/home"
  usermod -aG prism prism-browser 2>/dev/null || true
  chown -R prism-browser:prism-browser "$SRC_DIR/browser_data" "$SRC_DIR/browser_mcp/downloads"
  chmod 700 "$SRC_DIR/browser_data"
  chmod 750 "$SRC_DIR/browser_mcp/downloads"
}

# When piped (curl | bash) stdin is the script — read prompts from the
# terminal instead so they don't eat the rest of the script. Probe by
# actually opening /dev/tty: -r passes on the device node even when the
# open fails (e.g. docker run without -t).
if ( : </dev/tty ) 2>/dev/null; then exec 3</dev/tty; else exec 3<&0; fi

ask() { # ask VAR "prompt" [default]
  local var="$1" prompt="$2" def="${3:-}" reply
  if [ "$ASSUME_YES" = 1 ]; then
    printf -v "$var" '%s' "$def"; return
  fi
  if [ -n "$def" ]; then
    read -rp "$prompt [$def]: " reply <&3 || true
    [ -z "$reply" ] && reply="$def"
  else
    read -rp "$prompt: " reply <&3 || true
  fi
  printf -v "$var" '%s' "$reply"
}

ask_secret() { # ask_secret VAR "prompt"
  local var="$1" prompt="$2" reply
  if [ "$ASSUME_YES" = 1 ]; then printf -v "$var" '%s' ""; return; fi
  read -rsp "$prompt: " reply <&3 || true; echo
  printf -v "$var" '%s' "$reply"
}

# ---------- locate or clone the repo ----------
if [ -f "app/main.py" ] && [ -f "requirements.txt" ]; then
  SRC_DIR="$(pwd)"
elif [ -n "$INSTALL_DIR" ] && [ -f "$INSTALL_DIR/app/main.py" ]; then
  SRC_DIR="$INSTALL_DIR"
else
  # piped installs (curl | bash) land here — default to /opt/prism for
  # root, ~/prism otherwise
  if [ -z "$INSTALL_DIR" ]; then
    if [ "$(id -u)" = "0" ]; then INSTALL_DIR="/opt/prism"; else INSTALL_DIR="$HOME/prism"; fi
  fi
  if [ -d "$INSTALL_DIR/.git" ]; then
    SRC_DIR="$INSTALL_DIR"
  else
    # piped installs run before the apt step below — make sure git/curl
    # exist first (fresh containers/images won't have them)
    if ! command -v git >/dev/null && [ "$(id -u)" = "0" ]; then
      say "Installing git/curl for clone"
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq
      apt-get install -y -qq git curl ca-certificates >/dev/null
    fi
    command -v git >/dev/null || die "git not found — install git and re-run"
    say "Cloning Prism into $INSTALL_DIR"
    git clone "$REPO_URL" "$INSTALL_DIR"
    SRC_DIR="$INSTALL_DIR"
  fi
fi

# ---------- dependencies ----------
say "Checking dependencies"
export DEBIAN_FRONTEND=noninteractive
if [ "$(id -u)" = "0" ]; then
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip git curl ca-certificates >/dev/null
elif ! command -v git >/dev/null || ! python3 -c 'import venv' 2>/dev/null; then
  warn "Not root — skipping apt installs. Install python3-venv/git/curl yourself if missing."
fi
command -v python3 >/dev/null || die "python3 not found"
command -v git >/dev/null || die "git not found"
PYVER="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
[ "${PYVER%%.*}" -ge 3 ] && [ "${PYVER#*.}" -ge 10 ] || die "Python >= 3.10 required (found $PYVER)"

cd "$SRC_DIR"

# ---------- update mode ----------
backup_config() {
  # snapshot .env + sqlite DBs (chats, memory, settings) before touching anything
  local ts bdir
  ts="$(date +%Y%m%d-%H%M%S)"
  bdir="$SRC_DIR/backups/$ts"
  mkdir -p "$bdir"
  [ -f "$SRC_DIR/.env" ] && cp -a "$SRC_DIR/.env" "$bdir/.env"
  find "$SRC_DIR/data" -maxdepth 1 -name '*.db' -exec cp -a {} "$bdir/" \; 2>/dev/null || true
  say "Config backed up to $bdir"
}

if [ "$UPDATE_ONLY" = 1 ]; then
  say "Updating Prism"
  backup_config
  git pull --ff-only || warn "git pull failed — continuing with local files"
fi

# ---------- venv + deps ----------
say "Creating virtualenv"
[ -d venv ] || python3 -m venv venv
say "Installing Python dependencies"
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r requirements.txt

# ---------- configuration ----------
ENV_FILE="$SRC_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  say "Configuring Prism"
  echo
  echo "  NVIDIA Developer Program API access is for prototyping and testing; production use requires the applicable NVIDIA subscription/licence."
  echo "  Review https://docs.api.nvidia.com/nim/docs/product before using NIM with real end users."
  echo "  Get API access at https://build.nvidia.com"
  ask NIM_KEY "NVIDIA API key (nvapi-...)" ""
  if [ -z "$NIM_KEY" ]; then
    warn "No NIM key — chat won't work until you add one in Settings or .env"
  fi
  AUTO_TOKEN="$(head -c 24 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 24)"
  ask TOKEN "Dashboard password / API token (blank = auto-generate)" ""
  [ -n "$TOKEN" ] || TOKEN="$AUTO_TOKEN"
  unset AUTO_TOKEN
  ask TG_ENABLED "Enable Telegram bot notifications? [y/N]" "n"
  TG_TOKEN=""; TG_CHAT=""
  if [ "$TG_ENABLED" = "y" ] || [ "$TG_ENABLED" = "Y" ]; then
    ask_secret TG_TOKEN "Telegram bot token (from @BotFather)"
    ask TG_CHAT "Your Telegram chat ID (message @userinfobot)"
  fi

  cp .env.example "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  # rewrite the .env with our values; secrets go through env vars (not argv)
  # and the file is created with 0600 permissions from the start.
  PRISM_ENV_FILE="$ENV_FILE" PRISM_NIM_KEY="$NIM_KEY" PRISM_API_TOKEN="$TOKEN" \
  PRISM_TG_ENABLED="$TG_ENABLED" PRISM_TG_TOKEN="$TG_TOKEN" PRISM_TG_CHAT="$TG_CHAT" \
  python3 - <<'PY'
import os, re
env = os.environ["PRISM_ENV_FILE"]
s = open(env).read()
def setv(text, key, val):
    return re.sub(rf'^{key}=.*$', f'{key}={val}', text, flags=re.M)
s = setv(s, 'NIM_API_KEY', os.environ.get("PRISM_NIM_KEY", ""))
s = setv(s, 'API_TOKEN', os.environ.get("PRISM_API_TOKEN", ""))
s = setv(s, 'TELEGRAM_ENABLED', 'true' if os.environ.get("PRISM_TG_ENABLED", "").lower() == 'y' else 'false')
if os.environ.get("PRISM_TG_TOKEN"): s = setv(s, 'TELEGRAM_BOT_TOKEN', os.environ["PRISM_TG_TOKEN"])
if os.environ.get("PRISM_TG_CHAT"): s = setv(s, 'TELEGRAM_CHAT_ID', os.environ["PRISM_TG_CHAT"])
fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write(s)
PY
  chmod 600 "$ENV_FILE"
  say "Wrote $ENV_FILE"
else
  say ".env already exists — leaving it unchanged (edit it to reconfigure)"
fi

# ---------- voice model ----------
if grep -q '^TTS_ENABLED=true' "$ENV_FILE"; then
  VOICE_DIR="$SRC_DIR/data/voices"
  VOICE_ONNX="$VOICE_DIR/en_US-lessac-medium.onnx"
  if [ ! -f "$VOICE_ONNX" ]; then
    say "Downloading Piper voice model"
    mkdir -p "$VOICE_DIR"
    BASE="https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium"
    curl -fsSL "$BASE/en_US-lessac-medium.onnx" -o "$VOICE_ONNX" \
      || warn "Voice download failed — TTS will error until the file exists"
    curl -fsSL "$BASE/en_US-lessac-medium.onnx.json" -o "$VOICE_ONNX.json" || true
  fi
fi

# ---------- embedding model (RAG) ----------
say "Downloading local embedding model for document search (~100MB, one-time)"
venv/bin/python - <<'PY' || warn "Embedding model download failed — it will retry on first use"
from app.services import rag
rag._embed(["warmup"])
print("embedding model ready")
PY

# ---------- seed app settings ----------
say "Seeding default settings"
venv/bin/python - <<'PY' || warn "settings seed failed (non-fatal)"
from app.db import init_db
from app.settings_store import get_app_setting, set_app_setting
init_db()
# Secure defaults on fresh installs; never overwrite existing admin choices
# (e.g. on --update).
defaults = {
    "coding_mode": "0",
    "code_exec_backend": "docker",
    "code_exec_network": "none",
}
for key, value in defaults.items():
    if get_app_setting(key) is None:
        set_app_setting(key, value)
print("security defaults seeded")
PY

# ---------- systemd ----------
if [ "$USE_SERVICE" = 1 ]; then
  [ "$(id -u)" = "0" ] || die "--service needs root"
  say "Creating unprivileged service accounts and directories"
  setup_service_accounts
  say "Installing systemd service"
  sed -e "s|/opt/ai-server|$SRC_DIR|g" \
      systemd/ai-server.service > /etc/systemd/system/prism.service
  chown root:root /etc/systemd/system/prism.service
  chmod 644 /etc/systemd/system/prism.service
  systemctl daemon-reload
  systemctl enable --now prism.service
  say "Service 'prism' enabled and started as user 'prism'"
else
  say "To run manually:  cd $SRC_DIR && venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8080"
  say "Or reinstall with --service for a systemd unit"
fi

# ---------- optional extras ----------
# Android emulator (agent-view pane + android_* chat tools) and browser
# tools (MCP). Both default to no; --yes skips the prompts entirely.
ANDROID_VIEW_URL=""
BROWSER_MCP_URL=""
BROWSER_MCP_TOKEN=""
CODE_EXEC_HOST_SET=""
ANDROID_VNC_PASSWORD=""
ANDROID_VNC_SECRET_PATH=""
ANDROID_BIND_ADDRESS=""

if [ "$UPDATE_ONLY" != 1 ]; then
  ask ANDROID_SETUP "Set up the Android emulator (agent view + tools)? [y/N]" "n"
  if [ "$ANDROID_SETUP" = "y" ] || [ "$ANDROID_SETUP" = "Y" ]; then
    ask DOCKER_HOST "Docker host for the emulator — 'local' or user@host (SSH)" "local"
    ask ANDROID_URL "noVNC URL Prism should proxy (e.g. http://127.0.0.1:6080)" ""
    ANDROID_VNC_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
    KVM_FLAG=""
    if [ "$DOCKER_HOST" = "local" ]; then
      command -v docker >/dev/null || die "docker not found — install docker or choose a remote host"
      ANDROID_BIND_ADDRESS="127.0.0.1"
      ask ANDROID_BIND_ADDRESS "Host IPv4 address to bind noVNC (loopback recommended)" "127.0.0.1"
      [[ "$ANDROID_BIND_ADDRESS" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "Enter an IPv4 bind address"
      [ "$ANDROID_BIND_ADDRESS" = "127.0.0.1" ] || warn "noVNC is bound to a non-loopback interface; restrict TCP 6080 with a host firewall."
      [ -c /dev/kvm ] && KVM_FLAG="--device /dev/kvm"
      mkdir -p "$SRC_DIR/data"
      ANDROID_VNC_SECRET_PATH="$SRC_DIR/data/android-vnc.password"
      ( umask 077; printf '%s' "$ANDROID_VNC_PASSWORD" > "$ANDROID_VNC_SECRET_PATH" )
      chmod 600 "$ANDROID_VNC_SECRET_PATH"
      say "Building prism-android image (this takes a while)"
      docker build -t prism-android docker/prism-android
      docker rm -f prism-android 2>/dev/null || true
      docker run -d --name prism-android --restart unless-stopped \
        $KVM_FLAG --memory 4g -p "$ANDROID_BIND_ADDRESS:6080:6080" \
        -v "$ANDROID_VNC_SECRET_PATH:/run/secrets/vnc-password:ro" prism-android
      [ -z "$ANDROID_URL" ] && ANDROID_URL="http://127.0.0.1:6080"
      CODE_EXEC_HOST_SET="local"
    else
      command -v ssh >/dev/null || die "ssh not found — cannot reach $DOCKER_HOST"
      ANDROID_BIND_ADDRESS="$(ssh "$DOCKER_HOST" 'hostname -I 2>/dev/null | awk "{print \$1}"' || true)"
      ANDROID_BIND_ADDRESS="${ANDROID_BIND_ADDRESS%% *}"
      [ -n "$ANDROID_BIND_ADDRESS" ] || ANDROID_BIND_ADDRESS="127.0.0.1"
      ask ANDROID_BIND_ADDRESS "Remote Docker host IPv4 interface to bind (private interface + firewall)" "$ANDROID_BIND_ADDRESS"
      [[ "$ANDROID_BIND_ADDRESS" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "Enter an IPv4 bind address"
      warn "Remote noVNC is bound to $ANDROID_BIND_ADDRESS; firewall TCP 6080 to the Prism host and trusted administrators."
      say "Copying emulator build context to $DOCKER_HOST"
      tar -czf - -C "$SRC_DIR" docker/prism-android \
        | ssh "$DOCKER_HOST" 'mkdir -p /opt/prism-android-src && tar -xzf - -C /opt/prism-android-src'
      printf '%s' "$ANDROID_VNC_PASSWORD" | ssh "$DOCKER_HOST" \
        'mkdir -p "$HOME/.config/prism" && chmod 700 "$HOME/.config/prism" && umask 077 && cat > "$HOME/.config/prism/android-vnc.password" && chmod 600 "$HOME/.config/prism/android-vnc.password"'
      ANDROID_VNC_SECRET_PATH="$(ssh "$DOCKER_HOST" 'printf "%s" "$HOME/.config/prism/android-vnc.password"')"
      say "Building prism-android image on $DOCKER_HOST"
      ssh "$DOCKER_HOST" 'cd /opt/prism-android-src && docker build -q -t prism-android docker/prism-android'
      ssh "$DOCKER_HOST" 'test -c /dev/kvm' && KVM_FLAG="--device /dev/kvm"
      ssh "$DOCKER_HOST" "docker rm -f prism-android 2>/dev/null || true; docker run -d --name prism-android --restart unless-stopped $KVM_FLAG --memory 4g -p $ANDROID_BIND_ADDRESS:6080:6080 -v $ANDROID_VNC_SECRET_PATH:/run/secrets/vnc-password:ro prism-android"
      if [ -z "$ANDROID_URL" ]; then ANDROID_URL="http://$ANDROID_BIND_ADDRESS:6080"; fi
      CODE_EXEC_HOST_SET="$DOCKER_HOST"
    fi
    unset ANDROID_VNC_PASSWORD
    say "Emulator deployed — VNC authentication is enabled."
    say "Keep TCP 6080 restricted to the Prism host and trusted administrators."
    ANDROID_VIEW_URL="$ANDROID_URL"
    say "Emulator deployed — first boot takes a few minutes"
    say "noVNC will be at $ANDROID_URL/vnc.html"
  fi

  ask BROWSER_SETUP "Set up browser tools? [y/N]" "n"
  if [ "$BROWSER_SETUP" = "y" ] || [ "$BROWSER_SETUP" = "Y" ]; then
    ask BROWSER_MODE "Browser backend — 'bundled' (local Chromium, no external deps) or 'url' (existing MCP server)" "bundled"
    if [ "$BROWSER_MODE" = "url" ]; then
      ask BROWSER_MCP_URL "Browser MCP server URL (e.g. https://xxx.ngrok-free.dev/mcp)" ""
      [ -n "$BROWSER_MCP_URL" ] || warn "No URL given — skipping browser tools"
      BROWSER_MCP_TOKEN=""
    else
      # ---- bundled prism-browser MCP ----
      say "Installing Playwright + Chromium for the bundled browser"
      venv/bin/pip install -q playwright
      mkdir -p "$SRC_DIR/browser_data/ms-playwright"
      if [ "$(id -u)" = "0" ]; then
        setup_service_accounts
        PLAYWRIGHT_BROWSERS_PATH="$SRC_DIR/browser_data/ms-playwright" \
          venv/bin/playwright install --with-deps chromium || \
          PLAYWRIGHT_BROWSERS_PATH="$SRC_DIR/browser_data/ms-playwright" \
          venv/bin/playwright install chromium
        chown -R prism-browser:prism-browser "$SRC_DIR/browser_data" 2>/dev/null || true
      else
        PLAYWRIGHT_BROWSERS_PATH="$SRC_DIR/browser_data/ms-playwright" \
          venv/bin/playwright install chromium
      fi
      BROWSER_MCP_TOKEN="$(head -c 24 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 32)"
      ask CDP_URL "CDP endpoint for an existing browser (blank = bundled Chromium)" ""
      BROWSER_MCP_PORT="8812"
      BROWSER_MCP_URL="http://127.0.0.1:$BROWSER_MCP_PORT/mcp"
      if [ "$(id -u)" = "0" ]; then
        # service env file — created 0600 from the start, readable by
        # systemd/root, owned by the service user
        ( umask 077
          cat > /etc/prism-browser.env <<EOF
MCP_HOST=127.0.0.1
MCP_PORT=$BROWSER_MCP_PORT
BROWSER_MCP_TOKEN=$BROWSER_MCP_TOKEN
CLOAK_CDP_URL=$CDP_URL
BROWSER_HEADLESS=true
EOF
        )
        chmod 600 /etc/prism-browser.env
        chown root:prism-browser /etc/prism-browser.env
        say "Installing prism-browser systemd service"
        sed -e "s|/opt/ai-server|$SRC_DIR|g" \
            systemd/prism-browser.service > /etc/systemd/system/prism-browser.service
        chmod 644 /etc/systemd/system/prism-browser.service
        systemctl daemon-reload
        systemctl enable --now prism-browser.service
        say "prism-browser service started on 127.0.0.1:$BROWSER_MCP_PORT"
      else
        # server also reads browser_mcp/.env next to itself
        ( umask 077
          cat > "$SRC_DIR/browser_mcp/.env" <<EOF
MCP_HOST=127.0.0.1
MCP_PORT=$BROWSER_MCP_PORT
BROWSER_MCP_TOKEN=$BROWSER_MCP_TOKEN
CLOAK_CDP_URL=$CDP_URL
BROWSER_HEADLESS=true
EOF
        )
        chmod 600 "$SRC_DIR/browser_mcp/.env"
        warn "Not root — start the browser MCP manually:"
        warn "  cd $SRC_DIR && venv/bin/python browser_mcp/server.py"
      fi
    fi
  fi
fi

# ---------- seed optional-extra settings ----------
if [ -n "$ANDROID_VIEW_URL" ] || [ -n "$BROWSER_MCP_URL" ] || [ -n "$CODE_EXEC_HOST_SET" ]; then
  say "Saving optional-extra settings"
  ANDROID_VIEW_URL="$ANDROID_VIEW_URL" BROWSER_MCP_URL="$BROWSER_MCP_URL" \
  BROWSER_MCP_TOKEN="$BROWSER_MCP_TOKEN" CODE_EXEC_HOST_SET="$CODE_EXEC_HOST_SET" \
  venv/bin/python - <<'PY' || warn "extras seed failed (non-fatal)"
import os
from app.db import init_db
from app.settings_store import get_app_setting, set_app_setting
from app.services import mcp_manager
init_db()
if os.environ.get("ANDROID_VIEW_URL"):
    set_app_setting("android_view_url", os.environ["ANDROID_VIEW_URL"])
    host = os.environ.get("CODE_EXEC_HOST_SET", "")
    if host and host != "local" and not get_app_setting("code_exec_host"):
        set_app_setting("code_exec_host", host)
    elif host == "local" and not get_app_setting("code_exec_host"):
        set_app_setting("code_exec_host", "localhost")
if os.environ.get("BROWSER_MCP_URL"):
    entry = {
        "name": "browser", "transport": "http", "enabled": True,
        "url": os.environ["BROWSER_MCP_URL"],
        "allow_local_network": True,
    }
    token = os.environ.get("BROWSER_MCP_TOKEN", "")
    if token:
        entry["headers"] = {"Authorization": f"Bearer {token}"}
    mcp_manager.upsert_server(entry)
    if token:
        print("bundled browser MCP registered (token auth, no OAuth needed)")
    else:
        print("browser MCP registered — authorize it in Settings → MCP servers")
PY
fi

# ---------- summary ----------
PORT_VAL="$(grep '^PORT=' "$ENV_FILE" | cut -d= -f2-)"
PORT_VAL="${PORT_VAL:-8080}"
HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
cat <<EOF

============================================================
 Prism is installed!

 Dashboard : http://${HOST_IP:-localhost}:${PORT_VAL}
 Password  : stored in $ENV_FILE (API_TOKEN); not printed here.

 Change the password later in Settings → Advanced → Dashboard access.
 Logs      : journalctl -u prism -f   (with --service)
             or see terminal output if running manually
============================================================
EOF
[ -n "$ANDROID_VIEW_URL" ] && echo " Emulator   : $ANDROID_VIEW_URL/vnc.html (agent-view Android tab)"
[ -n "$BROWSER_MCP_URL" ] && echo " Browser    : MCP registered — authorize in Settings → MCP servers"
