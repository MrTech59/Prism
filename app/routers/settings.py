import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_auth
from ..config import get_settings
from ..services import nim
from ..settings_store import get_app_setting, set_app_setting

router = APIRouter(prefix="/settings", tags=["settings"], dependencies=[Depends(require_auth)])


class SettingsOut(BaseModel):
    primary_model: str
    secondary_model: str | None
    nim_key_set: bool
    code_exec_backend: str
    code_exec_image: str
    code_exec_network: str
    coding_mode: bool
    api_token_set: bool
    tracking_api_key_set: bool
    github_token_set: bool
    github_webhook_secret_set: bool
    audit_enabled: bool


class SettingsIn(BaseModel):
    primary_model: str | None = None
    secondary_model: str | None = None
    api_key: str | None = None  # empty string clears the custom key
    code_exec_backend: str | None = None  # "local" | "docker"
    code_exec_image: str | None = None
    code_exec_network: str | None = None  # "none" | "bridge"
    coding_mode: bool | None = None  # enable run_code/run_shell tools
    tracking_api_key: str | None = None  # lastscanned.com key, empty clears
    api_token: str | None = None  # dashboard password; empty leaves unchanged
    github_token: str | None = None  # GitHub PAT for private repos / API; empty leaves unchanged
    github_webhook_secret: str | None = None  # fallback HMAC secret; empty leaves unchanged
    audit_enabled: bool | None = None  # expose audit tools to the chat agent


@router.get("", response_model=SettingsOut)
def get_settings_view():
    settings = get_settings()
    sec_raw = get_app_setting("secondary_model")
    secondary = None if sec_raw == "" else (sec_raw or settings.nim_chat_model_secondary)
    return SettingsOut(
        primary_model=get_app_setting("primary_model") or settings.nim_chat_model,
        secondary_model=secondary,
        nim_key_set=bool(get_app_setting("nim_api_key")),
        code_exec_backend=get_app_setting("code_exec_backend") or "local",
        code_exec_image=get_app_setting("code_exec_image") or "prism-dev:latest",
        code_exec_network=get_app_setting("code_exec_network") or "none",
        coding_mode=get_app_setting("coding_mode") == "1",
        api_token_set=bool(get_app_setting("api_token")),
        tracking_api_key_set=bool(get_app_setting("tracking_api_key")),
        github_token_set=bool(get_app_setting("github_token")),
        github_webhook_secret_set=bool(get_app_setting("github_webhook_secret")),
        audit_enabled=get_app_setting("audit_enabled") != "0",
    )


@router.put("")
def update_settings(body: SettingsIn):
    if body.primary_model is not None:
        set_app_setting("primary_model", body.primary_model.strip())
    if body.secondary_model is not None:
        set_app_setting("secondary_model", body.secondary_model.strip())
    if body.api_key is not None:
        set_app_setting("nim_api_key", body.api_key.strip())
    if body.code_exec_backend is not None:
        backend = body.code_exec_backend.strip().lower()
        if backend not in ("local", "docker"):
            raise HTTPException(status_code=400, detail="code_exec_backend must be 'local' or 'docker'")
        set_app_setting("code_exec_backend", backend)
    if body.code_exec_image is not None:
        set_app_setting("code_exec_image", body.code_exec_image.strip())
    if body.code_exec_network is not None:
        net = body.code_exec_network.strip().lower()
        if net not in ("none", "bridge"):
            raise HTTPException(status_code=400, detail="code_exec_network must be 'none' or 'bridge'")
        set_app_setting("code_exec_network", net)
    if body.coding_mode is not None:
        set_app_setting("coding_mode", "1" if body.coding_mode else "0")
    if body.tracking_api_key is not None:
        set_app_setting("tracking_api_key", body.tracking_api_key.strip())
    if body.api_token is not None:
        # "" clears the override and falls back to the .env API_TOKEN
        set_app_setting("api_token", body.api_token.strip())
    if body.github_token is not None and body.github_token.strip():
        set_app_setting("github_token", body.github_token.strip())
    if body.github_webhook_secret is not None and body.github_webhook_secret.strip():
        set_app_setting("github_webhook_secret", body.github_webhook_secret.strip())
    if body.audit_enabled is not None:
        set_app_setting("audit_enabled", "1" if body.audit_enabled else "0")
    return {"ok": True}


_images_cache: tuple[float, list[str]] | None = None
_IMAGES_TTL = 60


@router.get("/docker-images")
async def docker_images():
    """List docker images available on the remote code-exec host."""
    global _images_cache
    now = time.time()
    if _images_cache and now - _images_cache[0] < _IMAGES_TTL:
        return {"images": _images_cache[1]}
    host = get_app_setting("code_exec_host") or "root@192.168.3.137"
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=accept-new",
            host, "docker images --format '{{.Repository}}:{{.Tag}}'",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), 20)
        if proc.returncode != 0:
            raise RuntimeError(err.decode("utf-8", "replace").strip() or f"ssh exit {proc.returncode}")
        images = sorted(
            line.strip() for line in out.decode("utf-8", "replace").splitlines() if line.strip()
        )
        _images_cache = (now, images)
        return {"images": images}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Failed to list docker images: {exc}") from exc


@router.get("/models/available")
async def available_models():
    """All models the configured NIM key can see."""
    try:
        models = await nim.list_models()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Failed to list NIM models: {exc}") from exc
    return {"models": sorted(m["id"] for m in models), "key_source": "custom" if get_app_setting("nim_api_key") else "env"}
