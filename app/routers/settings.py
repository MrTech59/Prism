import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user, require_admin, require_auth
from ..config import get_settings
from ..security import redact_text, validate_ssh_host
from ..services import browser_install, nim
from ..settings_store import get_app_setting, set_app_setting

router = APIRouter(prefix="/settings", tags=["settings"], dependencies=[Depends(require_auth)])

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_IMAGE = "prism-dev:latest"
DEFAULT_BACKEND = "docker"
DEFAULT_NETWORK = "none"


def _configured_host() -> str:
    return get_app_setting("code_exec_host") or get_settings().code_exec_host


def _registration_mode() -> str:
    mode = get_app_setting("auth_registration_mode")
    if mode in ("open", "invite", "closed"):
        return mode
    legacy = get_app_setting("auth_registration_open")
    if legacy is not None:
        return "open" if legacy == "1" else "closed"
    env_mode = (get_settings().auth_registration_mode or "open").lower()
    return env_mode if env_mode in ("open", "invite", "closed") else "closed"


class SettingsOut(BaseModel):
    primary_model: str
    secondary_model: str | None
    nim_key_set: bool
    code_exec_backend: str
    code_exec_image: str
    code_exec_network: str
    code_exec_host: str | None = None
    unrestricted_execution_approved: bool = False
    code_exec_users_enabled: bool = False
    coding_mode: bool
    api_token_set: bool
    tracking_api_key_set: bool
    github_token_set: bool
    github_webhook_secret_set: bool
    audit_enabled: bool
    registration_open: bool
    registration_mode: str = "open"
    rag_enabled: bool
    self_update_enabled: bool = False
    app_version: str


class SettingsIn(BaseModel):
    primary_model: str | None = Field(default=None, max_length=300)
    secondary_model: str | None = Field(default=None, max_length=300)
    api_key: str | None = Field(default=None, max_length=500)  # empty string clears the custom key
    code_exec_backend: str | None = Field(default=None, max_length=20)  # "local" | "docker"
    code_exec_image: str | None = Field(default=None, max_length=255)
    code_exec_network: str | None = Field(default=None, max_length=20)  # "none" | "bridge"
    code_exec_host: str | None = Field(default=None, max_length=255)
    # Explicit administrator approval is required to enable host execution.
    approve_unrestricted_execution: bool = False
    unrestricted_execution_approved: bool = False  # alias matching settings GET field
    code_exec_allow_local: bool | None = None
    coding_mode: bool | None = None  # enable run_code/run_shell tools (admin only by default)
    code_exec_users_enabled: bool | None = None  # opt-in regular-user access to sandboxed tools
    tracking_api_key: str | None = Field(default=None, max_length=500)  # lastscanned.com key, empty clears
    api_token: str | None = Field(default=None, max_length=500)  # legacy admin token; empty clears override
    github_token: str | None = Field(default=None, max_length=500)  # GitHub PAT
    github_webhook_secret: str | None = Field(default=None, max_length=500)  # fallback HMAC secret
    audit_enabled: bool | None = None  # expose audit tools to the chat agent (admins)
    registration_open: bool | None = None  # allow new account sign-ups
    registration_mode: str | None = Field(default=None, max_length=20)  # "open" | "invite" | "closed"
    rag_enabled: bool | None = None  # semantic search over uploaded documents


@router.get("", response_model=SettingsOut)
def get_settings_view(user: dict = Depends(current_user)):
    settings = get_settings()
    sec_raw = get_app_setting("secondary_model")
    secondary = None if sec_raw == "" else (sec_raw or settings.nim_chat_model_secondary)
    mode = _registration_mode()
    is_admin = user.get("role") == "admin"
    return SettingsOut(
        primary_model=get_app_setting("primary_model") or settings.nim_chat_model,
        secondary_model=secondary,
        nim_key_set=bool(get_app_setting("nim_api_key")),
        code_exec_backend=get_app_setting("code_exec_backend") or DEFAULT_BACKEND,
        code_exec_image=get_app_setting("code_exec_image") or DEFAULT_IMAGE,
        code_exec_network=get_app_setting("code_exec_network") or DEFAULT_NETWORK,
        code_exec_host=_configured_host() if is_admin else None,
        unrestricted_execution_approved=get_app_setting("code_exec_allow_local") == "1",
        code_exec_users_enabled=get_app_setting("code_exec_allow_users") == "1",
        coding_mode=get_app_setting("coding_mode") == "1",
        api_token_set=bool(get_app_setting("api_token")),
        tracking_api_key_set=bool(get_app_setting("tracking_api_key")),
        github_token_set=bool(get_app_setting("github_token")),
        github_webhook_secret_set=bool(get_app_setting("github_webhook_secret")),
        audit_enabled=get_app_setting("audit_enabled") != "0",
        registration_open=mode == "open",
        registration_mode=mode,
        rag_enabled=get_app_setting("rag_enabled") != "0",
        self_update_enabled=bool(settings.self_update_enabled),
        app_version=_git_version(),
    )


@router.put("")
def update_settings(body: SettingsIn, admin: dict = Depends(require_admin)):
    if body.primary_model is not None:
        set_app_setting("primary_model", body.primary_model.strip())
    if body.secondary_model is not None:
        set_app_setting("secondary_model", body.secondary_model.strip())
    if body.api_key is not None:
        set_app_setting("nim_api_key", body.api_key.strip())

    # --- code execution -------------------------------------------------
    approved_local = bool(body.approve_unrestricted_execution or body.unrestricted_execution_approved)
    if body.code_exec_host is not None:
        try:
            host = validate_ssh_host(body.code_exec_host.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        set_app_setting("code_exec_host", host)
    current_backend = get_app_setting("code_exec_backend") or DEFAULT_BACKEND
    if body.code_exec_allow_local is not None:
        if body.code_exec_allow_local:
            if not approved_local:
                raise HTTPException(
                    status_code=400,
                    detail="Enabling unrestricted local execution requires "
                           "approve_unrestricted_execution=true from an administrator",
                )
            set_app_setting("code_exec_allow_local", "1")
        else:
            set_app_setting("code_exec_allow_local", "0")
            if current_backend == "local":
                set_app_setting("code_exec_backend", "docker")
                current_backend = "docker"
    if body.code_exec_backend is not None:
        backend = body.code_exec_backend.strip().lower()
        if backend not in ("local", "docker"):
            raise HTTPException(status_code=400, detail="code_exec_backend must be 'local' or 'docker'")
        if backend == "local":
            if approved_local:
                set_app_setting("code_exec_allow_local", "1")
            elif get_app_setting("code_exec_allow_local") != "1":
                raise HTTPException(
                    status_code=400,
                    detail="Unrestricted local execution is disabled by default; "
                           "set approve_unrestricted_execution=true to opt in",
                )
        else:
            # Moving back to Docker can leave approval off unless specifically set.
            if body.code_exec_allow_local is None:
                set_app_setting("code_exec_allow_local", "0")
        set_app_setting("code_exec_backend", backend)
        current_backend = backend
    if body.code_exec_image is not None:
        image = body.code_exec_image.strip()
        from ..security import validate_image_ref
        try:
            image = validate_image_ref(image)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        set_app_setting("code_exec_image", image)
    if body.code_exec_network is not None:
        net = body.code_exec_network.strip().lower()
        if net not in ("none", "bridge"):
            raise HTTPException(status_code=400, detail="code_exec_network must be 'none' or 'bridge'")
        set_app_setting("code_exec_network", net)
    if body.code_exec_users_enabled is not None:
        set_app_setting("code_exec_allow_users", "1" if body.code_exec_users_enabled else "0")
    if body.coding_mode is not None:
        if body.coding_mode and current_backend == "local" and get_app_setting("code_exec_allow_local") != "1":
            raise HTTPException(
                status_code=400,
                detail="Docker backend or approved unrestricted execution is required for coding mode",
            )
        set_app_setting("coding_mode", "1" if body.coding_mode else "0")

    if body.tracking_api_key is not None:
        set_app_setting("tracking_api_key", body.tracking_api_key.strip())
    if body.api_token is not None:
        token = body.api_token.strip()
        if token and len(token) < 8:
            raise HTTPException(status_code=400, detail="API token must be at least 8 characters")
        # "" clears the override and falls back to the .env API_TOKEN
        set_app_setting("api_token", token)
    if body.github_token is not None and body.github_token.strip():
        set_app_setting("github_token", body.github_token.strip())
    if body.github_webhook_secret is not None and body.github_webhook_secret.strip():
        set_app_setting("github_webhook_secret", body.github_webhook_secret.strip())
    if body.audit_enabled is not None:
        set_app_setting("audit_enabled", "1" if body.audit_enabled else "0")
    if body.registration_mode is not None:
        mode = body.registration_mode.strip().lower()
        if mode not in ("open", "invite", "closed"):
            raise HTTPException(status_code=400, detail="registration_mode must be 'open', 'invite' or 'closed'")
        set_app_setting("auth_registration_mode", mode)
        set_app_setting("auth_registration_open", "1" if mode == "open" else "0")
    elif body.registration_open is not None:
        mode = "open" if body.registration_open else "closed"
        set_app_setting("auth_registration_mode", mode)
        set_app_setting("auth_registration_open", "1" if body.registration_open else "0")
    if body.rag_enabled is not None:
        set_app_setting("rag_enabled", "1" if body.rag_enabled else "0")
    return {"ok": True}


_images_cache: tuple[float, list[str]] | None = None
_IMAGES_TTL = 60


@router.get("/docker-images")
async def docker_images(admin: dict = Depends(require_admin)):
    """List docker images available on the code-exec host."""
    global _images_cache
    now = time.time()
    if _images_cache and now - _images_cache[0] < _IMAGES_TTL:
        return {"images": _images_cache[1]}
    host = _configured_host()
    argv = ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"]
    try:
        if host in ("", "local", "localhost"):
            proc = await asyncio.create_subprocess_exec(
                *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        else:
            host = validate_ssh_host(host)
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                "-o", "StrictHostKeyChecking=accept-new",
                host, "docker images --format '{{.Repository}}:{{.Tag}}'",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        out, err = await asyncio.wait_for(proc.communicate(), 20)
        if proc.returncode != 0:
            raise RuntimeError("docker image listing failed")
        images = sorted(
            line.strip() for line in out.decode("utf-8", "replace").splitlines() if line.strip()
        )
        _images_cache = (now, images)
        return {"images": images}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Failed to list docker images") from exc


@router.get("/models/available")
async def available_models():
    """All models the configured NIM key can see, minus probed-dead ones."""
    try:
        models = await nim.list_models()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Failed to list models") from exc
    dead = set(nim.dead_models())
    ids = sorted(m["id"] for m in models if m["id"] not in dead)
    return {
        "models": ids,
        "dead_models": sorted(dead),
        "key_source": "custom" if get_app_setting("nim_api_key") else "env",
    }


@router.post("/models/rescan")
async def rescan_models(admin: dict = Depends(require_admin)):
    """Probe every advertised model and drop the ones that don't serve."""
    try:
        return await nim.rescan_models()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Model rescan failed") from exc


# ---------- self-update (privileged; disabled by default) ----------

_version_cache: tuple[float, str] | None = None


def _git_version() -> str:
    global _version_cache
    now = time.time()
    if _version_cache and now - _version_cache[0] < 60:
        return _version_cache[1]
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT,
            capture_output=True, text=True, timeout=5,
        )
        ver = out.stdout.strip() if out.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        ver = ""
    _version_cache = (now, ver or "unknown")
    return _version_cache[1]


_update_running = False


async def _run(cmd: list[str], log) -> int:
    proc = await asyncio.create_subprocess_exec(
        *cmd, cwd=REPO_ROOT,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        log.write(line.decode("utf-8", "replace"))
        log.flush()
    return await proc.wait()


async def _do_update() -> None:
    """Backup config, git pull, reinstall deps, then restart the service.

    Only reaches here when an administrator explicitly enabled self-update
    and the process has root privileges; normal deployments run unprivileged
    and updates happen via ``install.sh --update`` as root.
    """
    global _update_running
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = REPO_ROOT / "backups" / ts
    log_path = REPO_ROOT / "data" / "update.log"
    try:
        backup.mkdir(parents=True, exist_ok=True)
        (REPO_ROOT / "data").mkdir(exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"\n===== update {ts} =====\n")
            env = REPO_ROOT / ".env"
            if env.exists():
                shutil.copy2(env, backup / ".env")
            for db in (REPO_ROOT / "data").glob("*.db"):
                shutil.copy2(db, backup / db.name)
            log.write(f"backed up to {backup}\n")
            if await _run(["git", "pull", "--ff-only"], log) != 0:
                log.write("git pull failed — aborting update\n")
                return
            pip = REPO_ROOT / "venv" / "bin" / "pip"
            pip_cmd = [str(pip)] if pip.exists() else ["python", "-m", "pip"]
            if await _run([*pip_cmd, "install", "-r", "requirements.txt"], log) != 0:
                log.write("pip install failed — continuing anyway\n")
            for unit in ("ai-server.service", "prism.service"):
                if shutil.which("systemctl") and await _service_exists(unit):
                    await _schedule_restart(unit, log)
                    return
            log.write("no systemd service found — restart manually to apply\n")
    except Exception as exc:  # noqa: BLE001
        try:
            with open(log_path, "a", encoding="utf-8") as log:
                log.write(f"update error: {redact_text(str(exc))}\n")
        except Exception:  # noqa: BLE001
            pass
    finally:
        _update_running = False


async def _service_exists(unit: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "cat", unit,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


async def _schedule_restart(unit: str, log) -> None:
    if shutil.which("systemd-run"):
        await asyncio.create_subprocess_exec(
            "systemd-run", "--on-active=3", "systemctl", "restart", unit,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    else:
        await asyncio.create_subprocess_exec(
            "sh", "-c", f"sleep 3 && systemctl restart {unit}",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    log.write(f"scheduled restart of {unit}\n")


@router.post("/update")
async def trigger_update(admin: dict = Depends(require_admin)):
    if not get_settings().self_update_enabled:
        raise HTTPException(
            status_code=403,
            detail="Self-update is disabled. Run ./install.sh --update as root on the server.",
        )
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        raise HTTPException(
            status_code=403,
            detail="Self-update requires root. Run ./install.sh --update as root on the server.",
        )
    global _update_running
    if not (REPO_ROOT / ".git").exists():
        raise HTTPException(status_code=400, detail="Not a git checkout — update manually")
    if _update_running:
        raise HTTPException(status_code=409, detail="An update is already running")
    _update_running = True
    asyncio.create_task(_do_update())
    return {"ok": True, "started": True, "message": "Update started — the server will restart when done. Watch data/update.log for progress."}


@router.get("/browser-mcp")
async def browser_mcp_status(admin: dict = Depends(require_admin)):
    return await browser_install.status()


@router.post("/browser-mcp/install")
async def browser_mcp_install(admin: dict = Depends(require_admin)):
    st = await browser_install.status()
    if st["installing"]:
        raise HTTPException(status_code=409, detail="Install already running")
    if st["running"] and st["registered"]:
        raise HTTPException(status_code=409, detail="Browser MCP already installed and running")
    asyncio.create_task(browser_install.install())
    return {"ok": True, "started": True}


class ExposeIn(BaseModel):
    enabled: bool


@router.post("/browser-mcp/expose")
async def browser_mcp_expose(body: ExposeIn, admin: dict = Depends(require_admin)):
    result = await browser_install.set_exposed(body.enabled)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "failed"))
    return result
