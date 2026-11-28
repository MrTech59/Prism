import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import require_auth
from ..services import mcp_manager

router = APIRouter(prefix="/mcp", tags=["mcp"], dependencies=[Depends(require_auth)])

_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class McpServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    transport: str = "stdio"  # "stdio" | "http"
    enabled: bool = True
    command: str | None = None
    args: list[str] = []
    env: dict[str, str] = {}
    url: str | None = None
    headers: dict[str, str] = {}


@router.get("/servers")
def list_servers():
    return {"servers": mcp_manager.load_servers()}


@router.post("/servers")
def add_server(body: McpServerIn):
    if not _NAME_RE.match(body.name):
        raise HTTPException(status_code=400, detail="Name must be 1-64 chars: letters, digits, _ or -")
    if body.transport == "stdio" and not body.command:
        raise HTTPException(status_code=400, detail="stdio transport requires 'command'")
    if body.transport == "http" and not body.url:
        raise HTTPException(status_code=400, detail="http transport requires 'url'")
    if body.transport not in ("stdio", "http"):
        raise HTTPException(status_code=400, detail="transport must be 'stdio' or 'http'")
    server = body.model_dump()
    mcp_manager.upsert_server(server)
    return {"ok": True}


@router.delete("/servers/{name}")
def remove_server(name: str):
    if not mcp_manager.delete_server(name):
        raise HTTPException(status_code=404, detail="Server not found")
    return {"ok": True}


@router.get("/tools")
async def list_tools():
    """Live tool listing across all configured servers (connects briefly)."""
    return {"servers": await mcp_manager.list_tools_live()}
