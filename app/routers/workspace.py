"""Admin workspace file browser for the persistent /workspace on the
docker host (where run_code/run_shell write). Read-only.

Every remote command is built with quoted, validated paths; no user input
is interpolated into a shell string unquoted.
"""

import asyncio
import shlex

from fastapi import APIRouter, Depends, HTTPException, Query

from ..auth import require_admin
from ..config import get_settings
from ..security import redact_text, safe_relative_workspace_path, validate_ssh_host
from ..settings_store import get_app_setting

router = APIRouter(prefix="/workspace", tags=["workspace"], dependencies=[Depends(require_admin)])

WORKSPACE_HOST_DIR = "/opt/prism-workspace"
MAX_FILE = 200_000


def _host() -> str:
    return get_app_setting("code_exec_host") or get_settings().code_exec_host


def _backend() -> str:
    return get_app_setting("code_exec_backend") or "docker"


async def _ssh(remote: str, timeout: float = 15.0) -> tuple[int, str]:
    host = validate_ssh_host(_host())
    if not host or host in ("local", "localhost"):
        # Local backend: execute the same shell snippet locally against the
        # configured workspace path (admin-only, quoted arguments).
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", remote,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    else:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=accept-new",
            host, remote,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=504, detail="Workspace request timed out") from None
    return proc.returncode or 0, (out + err).decode("utf-8", "replace")


def _workspace_root() -> str:
    raw = get_app_setting("code_exec_workspace_root") or WORKSPACE_HOST_DIR
    if not raw.startswith("/") or ".." in raw.split("/") or not all(
            c.isalnum() or c in "._/-" for c in raw):
        raise HTTPException(status_code=500, detail="Workspace root is misconfigured")
    return raw.rstrip("/") or "/"


@router.get("/files")
async def list_files(path: str = Query(".")):
    """List files under a workspace subdirectory (relative path)."""
    if _backend() != "docker":
        raise HTTPException(status_code=400, detail="Workspace files require the docker backend")
    try:
        rel = safe_relative_workspace_path(path)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path") from None
    root = _workspace_root()
    target = f"{root}/{rel}".rstrip("/") if rel else root
    if target != root and not target.startswith(root + "/"):
        raise HTTPException(status_code=400, detail="Invalid path")
    cmd = (
        f"root=$(realpath -m {shlex.quote(root)}) && "
        f"target=$(realpath -m {shlex.quote(target)}) && "
        "case \"$target\" in \"$root\"|\"$root\"/*) ;; "
        "*) echo 'path escapes workspace' >&2; exit 1;; esac && "
        f"cd {shlex.quote(target)} 2>/dev/null && "
        "find . -maxdepth 3 -type f -printf '%s %p\\n' | sort -k2 | head -300"
    )
    code, out = await _ssh(cmd)
    if code != 0:
        raise HTTPException(status_code=404, detail="Directory not found or empty")
    files = []
    for line in out.strip().splitlines():
        parts = line.split(" ", 1)
        if len(parts) == 2:
            try:
                size = int(parts[0])
            except ValueError:
                continue
            files.append({"size": size, "path": parts[1].lstrip("./")})
    return {"path": rel or ".", "files": files}


@router.get("/file")
async def read_file(path: str = Query(...)):
    """Read a workspace file (text, capped at 200KB)."""
    if _backend() != "docker":
        raise HTTPException(status_code=400, detail="Workspace files require the docker backend")
    try:
        rel = safe_relative_workspace_path(path, allow_empty=False)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path") from None
    if any(part == ".." for part in rel.split("/")):
        raise HTTPException(status_code=400, detail="Invalid path")
    root = _workspace_root()
    target = f"{root}/{rel}"
    if not target.startswith(root + "/"):
        raise HTTPException(status_code=400, detail="Invalid path")
    cmd = (
        f"root=$(realpath -m {shlex.quote(root)}) && "
        f"target=$(realpath -m {shlex.quote(target)}) && "
        "case \"$target\" in \"$root\"/*) ;; "
        "*) echo 'path escapes workspace' >&2; exit 1;; esac && "
        f"head -c {MAX_FILE} -- {shlex.quote(target)}"
    )
    code, out = await _ssh(cmd)
    if code != 0:
        raise HTTPException(status_code=404, detail="File not found")
    return {"path": rel, "content": out[:MAX_FILE]}
