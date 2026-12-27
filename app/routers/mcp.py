import asyncio
import json as _json
import urllib.parse

import httpx
import websockets
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..auth import current_user, require_admin
from ..db import get_db
from ..security import redact_exception, safe_html_escape
from ..services import mcp_manager
from ..settings_store import get_app_setting

router = APIRouter(prefix="/mcp", tags=["mcp"])

_NAME_RE = mcp_manager.NAME_RE


class McpServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    transport: str = "stdio"  # "stdio" | "http"
    enabled: bool = True
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    allow_local_network: bool = False
    tool_permissions: dict[str, str] = Field(default_factory=dict)


@router.get("/servers")
def list_servers(admin: dict = Depends(require_admin)):
    # Credentials (env/headers/OAuth) are never included.
    return {"servers": mcp_manager.list_servers_public()}


@router.post("/servers")
def add_server(body: McpServerIn, admin: dict = Depends(require_admin)):
    if not _NAME_RE.match(body.name):
        raise HTTPException(status_code=400, detail="Name must be 1-64 chars: letters, digits, _ or -")
    if body.transport == "stdio" and not body.command:
        raise HTTPException(status_code=400, detail="stdio transport requires 'command'")
    if body.transport == "http" and not body.url:
        raise HTTPException(status_code=400, detail="http transport requires 'url'")
    if body.transport not in ("stdio", "http"):
        raise HTTPException(status_code=400, detail="transport must be 'stdio' or 'http'")
    if len(body.args) > 100 or len(body.env) > 100 or len(body.headers) > 100:
        raise HTTPException(status_code=400, detail="Too many server configuration entries")
    server = body.model_dump()
    try:
        mcp_manager.upsert_server(server)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True}


@router.delete("/servers/{name}")
def remove_server(name: str, admin: dict = Depends(require_admin)):
    if not mcp_manager.delete_server(name):
        raise HTTPException(status_code=404, detail="Server not found")
    return {"ok": True}


# ---------- per-user permissions (admin only) ----------


class PermissionsIn(BaseModel):
    servers: dict[str, str] = Field(default_factory=dict)


@router.get("/permissions")
def list_permissions(admin: dict = Depends(require_admin)):
    return {"permissions": mcp_manager.load_permissions()}


@router.put("/permissions/{user_id}")
def set_permissions(user_id: int, body: PermissionsIn, admin: dict = Depends(require_admin)):
    with get_db() as conn:
        user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        grants = mcp_manager.set_user_permissions(user_id, body.servers)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"ok": True, "user_id": user_id, "servers": grants}


@router.delete("/permissions/{user_id}")
def clear_permissions(user_id: int, admin: dict = Depends(require_admin)):
    with get_db() as conn:
        user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    mcp_manager.set_user_permissions(user_id, {})
    return {"ok": True}


# ---------- tool discovery / invocation ----------


@router.get("/available")
def available_servers(user: dict = Depends(current_user)):
    """Servers the caller may use and their granted access level."""
    out = []
    for s in mcp_manager.load_servers():
        if not s.get("enabled", True):
            continue
        access = mcp_manager.server_access_for_user(user, s.get("name", ""))
        if access is None:
            continue
        view = mcp_manager.public_server_view(s)
        view["access"] = access
        out.append(view)
    return {"servers": out}


@router.get("/tools")
async def list_tools(admin: dict = Depends(require_admin)):
    """Live tool listing across all configured servers (connects briefly)."""
    return {"servers": await mcp_manager.list_tools_live()}


class ToolCallIn(BaseModel):
    name: str = Field(min_length=1, max_length=300)
    arguments: dict = Field(default_factory=dict)


@router.post("/call")
async def call_tool(body: ToolCallIn, user: dict = Depends(current_user)):
    """Invoke an MCP tool permitted for the caller."""
    result = await mcp_manager.call_tool(body.name, body.arguments, user=user)
    code = result.get("code")
    if code == "forbidden":
        raise HTTPException(status_code=403, detail=result.get("error") or "Forbidden")
    if code in ("unknown_server", "disabled"):
        raise HTTPException(status_code=404, detail=result.get("error") or "Not found")
    return result


@router.get("/agent-view")
async def agent_view(fresh: bool = False, admin: dict = Depends(require_admin)):
    """Live viewport JPEG of the remote browser agent's current page."""
    from ..services import agent_view as av
    result = await av.capture_view(fresh=fresh)
    if result is None:
        raise HTTPException(status_code=503, detail="No browser view available")
    jpeg, url = result
    return Response(
        content=jpeg, media_type="image/jpeg",
        headers={"X-Page-Url": url, "X-Target-Id": av.current_target_id() or ""},
    )


@router.get("/agent-view/stream")
async def agent_view_stream(admin: dict = Depends(require_admin)):
    """SSE stream of live browser frames (pushes only on change)."""
    from ..services import agent_view as av
    return StreamingResponse(
        av.frame_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post("/agent-view/stop")
async def agent_view_stop(admin: dict = Depends(require_admin)):
    """Stop the browser screencast when the panel is closed."""
    from ..services import agent_view as av
    await av.stop_view()
    return {"ok": True}


class InterveneIn(BaseModel):
    active: bool


@router.post("/agent-view/intervene")
async def agent_view_intervene(body: InterveneIn, admin: dict = Depends(require_admin)):
    """Toggle human control: pauses the chat tool loop at its next
    tool-call boundary while the user drives the agent's browser."""
    from ..services import agent_view as av
    av.set_intervention(body.active)
    return {"ok": True, "active": av.intervention_active()}


class AgentInputIn(BaseModel):
    events: list[dict] = Field(max_length=50)  # {kind: click|move|wheel|text|key, fx, fy, ...}
    target_id: str | None = None


@router.get("/agent-view/android/frame")
async def agent_view_android_frame(admin: dict = Depends(require_admin)):
    """Single JPEG frame of the emulator for the fill/cover viewer."""
    from ..services import android
    jpeg = await android.screenshot_jpeg()
    if isinstance(jpeg, str):
        raise HTTPException(status_code=503, detail=jpeg)
    return Response(content=jpeg, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


class AndroidTapIn(BaseModel):
    fx: float = Field(ge=0.0, le=1.0)
    fy: float = Field(ge=0.0, le=1.0)


@router.post("/agent-view/android/tap")
async def agent_view_android_tap(body: AndroidTapIn, admin: dict = Depends(require_admin)):
    """Forward a tap (fractional coords) to the emulator."""
    from ..services import android
    x = max(0, min(android.SCREEN_W - 1, int(body.fx * android.SCREEN_W)))
    y = max(0, min(android.SCREEN_H - 1, int(body.fy * android.SCREEN_H)))
    out = await android.tap(x, y)
    return {"ok": True, "result": out}


@router.get("/agent-view/android-url")
async def agent_view_android_url(request: Request, admin: dict = Depends(require_admin)):
    """Return the noVNC iframe URL for the Android emulator pane.

    Admin-only. The Caddy basic-auth credentials are embedded here so
    they never ship to non-admin clients.
    """
    host = request.headers.get("host", "") or (request.url.hostname or "localhost")
    if not _valid_host_header(host):
        host = request.url.hostname or "localhost"
    scheme = "https" if request.headers.get("x-forwarded-proto", "").lower() == "https" else "http"
    from ..services import android_view
    token = android_view.proxy_token()
    base = f"{scheme}://{host}/mcp/agent-view/android/{token}"
    return {
        "url": (
            f"{base}/vnc.html?autoconnect=true&resize=scale"
            f"&path=mcp/agent-view/android/{token}/websockify"
        )
    }


def _valid_host_header(host: str) -> bool:
    import re
    return bool(re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,253}", host or ""))


@router.post("/agent-view/input")
async def agent_view_input(body: AgentInputIn, user: dict = Depends(current_user)):
    """Forward click/scroll/typing events to the agent's browser page.

    Per-user MCP permissions decide whether a non-admin may control the
    shared browser; the default is admin-only.
    """
    if user.get("role") != "admin":
        # Tool-level permission check against the browser MCP server grant.
        grant = mcp_manager.server_access_for_user(user, "browser")
        if grant != "write":
            raise HTTPException(status_code=403, detail="Browser control requires MCP write access")
    from ..services import agent_view as av
    ok = await av.send_input(body.events[:50], body.target_id)
    if not ok:
        raise HTTPException(status_code=503, detail="No browser view available")
    return {"ok": True}


# ---------- OAuth (for protected-resource MCP servers) ----------


class OAuthStartIn(BaseModel):
    origin: str = Field(min_length=8, max_length=300)  # where /mcp/oauth/callback lives


def _validate_prism_origin(origin: str) -> str:
    parsed = urllib.parse.urlsplit((origin or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="origin must be an http(s) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise HTTPException(status_code=400, detail="origin must not contain credentials, query or fragment")
    if parsed.path not in ("", "/"):
        raise HTTPException(status_code=400, detail="origin must not include a path")
    host = parsed.hostname or ""
    if not host or any(c.isspace() for c in host):
        raise HTTPException(status_code=400, detail="Invalid origin hostname")
    return f"{parsed.scheme}://{parsed.netloc}"


@router.post("/servers/{name}/oauth/start")
async def oauth_start(name: str, body: OAuthStartIn, admin: dict = Depends(require_admin)):
    server = next((s for s in mcp_manager.load_servers() if s.get("name") == name), None)
    if server is None:
        raise HTTPException(status_code=404, detail="Server not found")
    if server.get("transport") != "http" or not server.get("url"):
        raise HTTPException(status_code=400, detail="OAuth only applies to http transport")
    origin = _validate_prism_origin(body.origin)
    try:
        url = await mcp_manager.oauth_begin(server, origin)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        from ..services import mcp_manager as _mgr
        msg = _mgr._safe_error(exc, server, "OAuth discovery failed")
        raise HTTPException(status_code=502, detail=msg) from None
    return {"authorize_url": url}


@router.get("/servers/{name}/oauth/status")
def oauth_status(name: str, admin: dict = Depends(require_admin)):
    return mcp_manager.oauth_status(name)


@router.delete("/servers/{name}/oauth")
def oauth_disconnect(name: str, admin: dict = Depends(require_admin)):
    mcp_manager.clear_oauth(name)
    return {"ok": True}


_OAUTH_DONE_HTML = """<!doctype html><html><body style="font-family:sans-serif;background:#111;color:#eee;display:flex;align-items:center;justify-content:center;height:100vh">
<div style="text-align:center"><h2>{title}</h2><p>{detail}</p><p style="color:#888">You can close this tab and return to Prism.</p></div></body></html>"""


# NOTE: this router has NO auth dependency — it's the redirect target
# from the identity provider, which won't have our bearer token.
public_router = APIRouter(prefix="/mcp", tags=["mcp"])


# ---------- Android emulator noVNC proxy (token-gated, iframe-friendly) ----------

_HOP_HEADERS = {"host", "authorization", "content-length", "connection", "transfer-encoding"}


def _hmac_compare(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(str(a), str(b))


def _safe_upstream_path(path: str) -> str:
    p = (path or "").lstrip("/")
    if ".." in p.split("/") or "\x00" in p or "\\" in p:
        raise HTTPException(status_code=400, detail="Invalid path")
    return p


@public_router.get("/agent-view/android/{token}/{path:path}")
async def android_view_http(token: str, path: str, request: Request):
    """Reverse-proxy noVNC static assets from the emulator container."""
    from ..services import android_view
    if not android_view.valid_token(token):
        raise HTTPException(status_code=404, detail="Not found")
    safe_path = _safe_upstream_path(path)
    qs = request.url.query
    url = f"{android_view.upstream_http()}/{safe_path}" + (f"?{qs}" if qs else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_HEADERS}
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        req = client.build_request(request.method, url, headers=headers)
        resp = await client.send(req)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type"),
            headers={"Cache-Control": "no-store"},
        )


@public_router.websocket("/agent-view/android/{token}/{path:path}")
async def android_view_ws(websocket: WebSocket, token: str, path: str):
    """WebSocket bridge to websockify for the noVNC session."""
    from ..services import android_view
    if not android_view.valid_token(token):
        await websocket.close(code=4404)
        return
    try:
        _safe_upstream_path(path)
    except HTTPException:
        await websocket.close(code=4400)
        return
    await websocket.accept()
    upstream = f"{android_view.upstream_ws()}/{path}"
    try:
        async with websockets.connect(upstream, max_size=None) as up:
            async def client_to_up():
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        data = msg.get("bytes") if msg.get("bytes") is not None else msg.get("text")
                        if data is None:
                            continue
                        await up.send(data)
                except (WebSocketDisconnect, Exception):  # noqa: BLE001
                    pass

            async def up_to_client():
                try:
                    async for data in up:
                        if isinstance(data, bytes):
                            await websocket.send_bytes(data)
                        else:
                            await websocket.send_text(data)
                except Exception:  # noqa: BLE001
                    pass

            t1 = asyncio.create_task(client_to_up())
            t2 = asyncio.create_task(up_to_client())
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
    except Exception:  # noqa: BLE001
        pass
    try:
        await websocket.close()
    except Exception:  # noqa: BLE001
        pass


@public_router.get("/oauth/callback", response_class=HTMLResponse)
async def oauth_callback(code: str | None = None, state: str | None = None, error: str | None = None):
    if error:
        detail = safe_html_escape(str(error)[:200])
        return HTMLResponse(_OAUTH_DONE_HTML.format(title="Authorization failed", detail=detail), status_code=400)
    if not code or not state or len(code) > 4096 or len(state) > 512:
        return HTMLResponse(_OAUTH_DONE_HTML.format(title="Missing parameters", detail="code/state"), status_code=400)
    for server in mcp_manager.load_servers():
        pending_raw = get_app_setting(f"mcp_oauth_{server['name']}__pending")
        if not pending_raw:
            continue
        try:
            pending = _json.loads(pending_raw)
        except Exception:  # noqa: BLE001
            continue
        expected = str(pending.get("state") or "")
        if not expected or not _hmac_compare(expected, state):
            continue
        try:
            await mcp_manager.oauth_complete(server["name"], code, state)
            safe_name = safe_html_escape(server["name"])
            return HTMLResponse(_OAUTH_DONE_HTML.format(
                title="Connected", detail=f"{safe_name} authorized successfully."))
        except Exception as exc:  # noqa: BLE001
            mcp_manager.log.warning("OAuth callback failed for %s: %s",
                                    server["name"], mcp_manager._safe_error(exc, server))
            return HTMLResponse(_OAUTH_DONE_HTML.format(
                title="Token exchange failed",
                detail="Could not complete authorization. Check the server configuration and try again."),
                status_code=502)
    return HTMLResponse(_OAUTH_DONE_HTML.format(title="Unknown state", detail="No pending flow matched."), status_code=400)
