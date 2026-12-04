"""Workspace file browser: list/read files in the persistent
/workspace dir on the docker host (where run_code/run_shell write).
Read-only — the agent creates files via the exec tools.
"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import require_admin
from ..settings_store import get_app_setting

router = APIRouter(prefix="/workspace", tags=["workspace"], dependencies=[Depends(require_admin)])

WORKSPACE_HOST_DIR = "/opt/prism-workspace"
MAX_FILE = 200_000


def _host() -> str:
    return get_app_setting("code_exec_host") or "root@192.168.3.137"


def _backend() -> str:
    return get_app_setting("code_exec_backend") or "local"


async def _ssh(remote: str, timeout: float = 15.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new",
        _host(), remote,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, (out + err).decode("utf-8", "replace")


@router.get("/files")
async def list_files(path: str = Query(".")):
    """List files under a workspace subdirectory (relative path)."""
    if _backend() != "docker":
        raise HTTPException(status_code=400, detail="Workspace files require the docker backend")
    rel = path.strip().lstrip("/")
    if ".." in rel.split("/"):
        raise HTTPException(status_code=400, detail="Invalid path")
    target = f"{WORKSPACE_HOST_DIR}/{rel}".rstrip("/")
    code, out = await _ssh(
        f"cd {target} 2>/dev/null && find . -maxdepth 3 -type f -printf '%s %p\\n' | sort -k2 | head -300"
    )
    if code != 0:
        raise HTTPException(status_code=404, detail="Directory not found or empty")
    files = []
    for line in out.strip().splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2:
            files.append({"size": int(parts[0]), "path": parts[1].lstrip("./")})
    return {"path": rel or ".", "files": files}


@router.get("/file")
async def read_file(path: str = Query(...)):
    """Read a workspace file (text, capped at 200KB)."""
    if _backend() != "docker":
        raise HTTPException(status_code=400, detail="Workspace files require the docker backend")
    rel = path.strip().lstrip("/")
    if ".." in rel.split("/") or not rel:
        raise HTTPException(status_code=400, detail="Invalid path")
    target = f"{WORKSPACE_HOST_DIR}/{rel}"
    code, out = await _ssh(f"head -c {MAX_FILE} '{target}'")
    if code != 0:
        raise HTTPException(status_code=404, detail="File not found")
    return {"path": rel, "content": out[:MAX_FILE]}
