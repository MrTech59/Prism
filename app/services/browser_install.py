"""Install/manage the bundled browser MCP (browser_mcp/server.py).

Mirrors what install.sh's 'bundled' browser option does, but drivable
from Settings → Advanced → Browser tools so a declined installer prompt
can be completed later.
"""

import asyncio
import logging
import os
import secrets
import shutil
import time
from pathlib import Path

import httpx

from ..settings_store import get_app_setting, set_app_setting
from . import mcp_manager

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
VENV = REPO_ROOT / "venv"
SERVER_PY = REPO_ROOT / "browser_mcp" / "server.py"
ENV_FILE = REPO_ROOT / "browser_mcp" / ".env"
LOG_PATH = REPO_ROOT / "data" / "browser-mcp-install.log"
BROWSER_PORT = 8812
BROWSER_URL = f"http://127.0.0.1:{BROWSER_PORT}/mcp"

_state = {"running": False, "started": 0.0, "log_tail": []}


def _log(line: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    _state["log_tail"] = (_state["log_tail"] + [f"{stamp} {line}"]) [-200:]
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{stamp} {line}\n")
    except OSError:
        pass


async def _run(cmd: list[str]) -> int:
    _log(f"$ {' '.join(cmd)}")
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=str(REPO_ROOT),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        _log(line.decode("utf-8", "replace").rstrip())
    return await proc.wait()


def _venv_bin(name: str) -> str:
    exe = "Scripts" if shutil.os.name == "nt" else "bin"
    return str(VENV / exe / name)


def _read_env() -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    except OSError:
        pass
    return env


def _write_env(env: dict[str, str]) -> None:
    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    ENV_FILE.write_text(
        "".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8",
    )
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        pass


def _lan_ips() -> list[str]:
    ips: set[str] = set()
    try:
        import subprocess
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=5)
        ips.update(out.split())
    except Exception:  # noqa: BLE001
        pass
    try:
        import socket
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ip = info[4][0]
            if "." in ip and not ip.startswith("127."):
                ips.add(ip)
    except Exception:  # noqa: BLE001
        pass
    return sorted(ips)


def is_exposed() -> bool:
    return _read_env().get("MCP_HOST") == "0.0.0.0"


async def set_exposed(enabled: bool) -> dict:
    """Bind the browser MCP to all interfaces (LAN) or loopback only."""
    if not ENV_FILE.exists():
        return {"ok": False, "error": "not installed"}
    env = _read_env()
    env["MCP_HOST"] = "0.0.0.0" if enabled else "127.0.0.1"
    if enabled:
        hosts = {"127.0.0.1:*", "localhost:*", "[::1]:*"}
        hosts.update(f"{ip}:*" for ip in _lan_ips())
        env["MCP_ALLOWED_HOSTS"] = ",".join(sorted(hosts))
    else:
        env.pop("MCP_ALLOWED_HOSTS", None)
    _write_env(env)
    restarted = False
    if await _service_active():
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "restart", "prism-browser.service",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        restarted = True
    elif await _health_ok():
        # running but not via systemd — needs a manual restart
        return {"ok": True, "exposed": enabled, "restart_required": True}
    return {"ok": True, "exposed": enabled, "restarted": restarted}


def _write_env_token(token: str) -> None:
    _write_env({
        "MCP_HOST": "127.0.0.1",
        "MCP_PORT": str(BROWSER_PORT),
        "BROWSER_MCP_TOKEN": token,
        "BROWSER_HEADLESS": "true",
    })


async def _service_active() -> bool:
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "is-active", "--quiet", "prism-browser.service",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


async def _health_ok() -> bool:
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            r = await client.get(f"http://127.0.0.1:{BROWSER_PORT}/health")
            return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


async def status() -> dict:
    registered = any(s.get("name") == "browser" for s in mcp_manager.load_servers())
    playwright = (VENV / ("Scripts" if shutil.os.name == "nt" else "bin") / "playwright")
    installed = playwright.exists() or shutil.which("playwright") is not None
    running = await _health_ok()
    service = await _service_active() if shutil.which("systemctl") else False
    return {
        "installed": bool(installed and SERVER_PY.exists()),
        "running": running,
        "exposed": is_exposed(),
        "port": BROWSER_PORT,
        "lan_ips": _lan_ips(),
        "service_active": service,
        "registered": registered,
        "url": BROWSER_URL,
        "installing": _state["running"],
        "install_started": _state["started"] or None,
        "log_tail": _state["log_tail"][-30:],
    }


async def _install_service_unit() -> None:
    """Best-effort systemd unit install (root + systemd only)."""
    if not shutil.which("systemctl") or shutil.os.name == "nt":
        _log("systemd not available — start manually: "
             f"{_venv_bin('python')} {SERVER_PY}")
        return
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        _log("not root — skipping systemd unit")
        return
    unit_src = REPO_ROOT / "systemd" / "prism-browser.service"
    unit_dst = Path("/etc/systemd/system/prism-browser.service")
    text = unit_src.read_text(encoding="utf-8").replace(
        "/opt/ai-server", str(REPO_ROOT),
    )
    unit_dst.write_text(text, encoding="utf-8")
    for cmd in (["systemctl", "daemon-reload"],
                ["systemctl", "enable", "--now", "prism-browser.service"]):
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    _log("prism-browser.service enabled")


async def install() -> None:
    """Background install: playwright + chromium + env + service + MCP entry."""
    global _state
    _state["running"] = True
    _state["started"] = time.time()
    try:
        _log("=== browser MCP install started ===")
        pip = _venv_bin("pip")
        playwright = _venv_bin("playwright")
        if await _run([pip, "install", "-q", "playwright"]) != 0:
            _log("pip install playwright failed — aborting")
            return
        # --with-deps needs root+apt; fall back to plain install
        rc = await _run([playwright, "install", "--with-deps", "-q", "chromium"])
        if rc != 0:
            _log("playwright install --with-deps failed, retrying without deps")
            if await _run([playwright, "install", "-q", "chromium"]) != 0:
                _log("chromium install failed — aborting")
                return
        token = secrets.token_urlsafe(24)
        set_app_setting("browser_mcp_token", token)
        _write_env_token(token)
        _log("wrote browser_mcp/.env")
        mcp_manager.upsert_server({
            "name": "browser",
            "transport": "http",
            "enabled": True,
            "url": BROWSER_URL,
            "headers": {"Authorization": f"Bearer {token}"},
        })
        _log("registered MCP server 'browser'")
        await _install_service_unit()
        # give the service a moment, then verify
        for _ in range(15):
            await asyncio.sleep(2)
            if await _health_ok():
                _log("browser MCP is healthy")
                return
        _log("service did not come up within 30s — check journalctl -u prism-browser")
    except Exception as exc:  # noqa: BLE001
        _log(f"install error: {exc!r}")
    finally:
        _state["running"] = False
