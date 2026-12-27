import asyncio
import re

import httpx
import websockets
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..auth import require_admin
from ..services import mcp_manager
from ..settings_store import get_app_setting

router = APIRouter(prefix="/mcp", tags=["mcp"], dependencies=[Depends(require_admin)])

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


class ToolCallIn(BaseModel):
    name: str  # e.g. "picoclaw__browser_screenshot"
    arguments: dict = {}


@router.post("/call")
async def call_tool(body: ToolCallIn):
    """Directly invoke an MCP tool (used by the agent-view window)."""
    return await mcp_manager.call_tool(body.name, body.arguments)


@router.get("/agent-view")
async def agent_view(fresh: bool = False):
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
async def agent_view_stream():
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
async def agent_view_stop():
    """Stop the browser screencast when the panel is closed."""
    from ..services import agent_view as av
    await av.stop_view()
    return {"ok": True}


class InterveneIn(BaseModel):
    active: bool


@router.post("/agent-view/intervene")
async def agent_view_intervene(body: InterveneIn):
    """Toggle human control: pauses the chat tool loop at its next
    tool-call boundary while the user drives the agent's browser."""
    from ..services import agent_view as av
    av.set_intervention(body.active)
    return {"ok": True, "active": av.intervention_active()}


class AgentInputIn(BaseModel):
    events: list[dict]  # {kind: click|move|wheel|text|key, fx, fy, ...}
    target_id: str | None = None


@router.get("/agent-view/android/frame")
async def agent_view_android_frame():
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
async def agent_view_android_tap(body: AndroidTapIn):
    """Forward a tap (fractional coords) to the emulator."""
    from ..services import android
    x = max(0, min(android.SCREEN_W - 1, int(body.fx * android.SCREEN_W)))
    y = max(0, min(android.SCREEN_H - 1, int(body.fy * android.SCREEN_H)))
    out = await android.tap(x, y)
    return {"ok": True, "result": out}


@router.get("/agent-view/android-url")
async def agent_view_android_url(request: Request):
    """Return the noVNC iframe URL for the Android emulator pane.

    Admin-only (this router requires admin). The Caddy basic-auth
    credentials are embedded here so they never ship to non-admin clients.
    """
    host = request.headers.get("host", "localhost")
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    from ..services import android_view
    token = android_view.proxy_token()
    base = f"{scheme}://{host}/mcp/agent-view/android/{token}"
    return {
        "url": (
            f"{base}/vnc.html?autoconnect=true&resize=scale"
            f"&path=mcp/agent-view/android/{token}/websockify"
        )
    }


@router.post("/agent-view/input")
async def agent_view_input(body: AgentInputIn):
    """Forward click/scroll/typing events to the agent's browser page."""
    from ..services import agent_view as av
    ok = await av.send_input(body.events[:50], body.target_id)
    if not ok:
        raise HTTPException(status_code=503, detail="No browser view available")
    return {"ok": True}


# ---------- OAuth (for protected-resource MCP servers like picoclaw) ----------


class OAuthStartIn(BaseModel):
    origin: str  # e.g. https://192.168.3.178 — where /mcp/oauth/callback lives


@router.post("/servers/{name}/oauth/start")
async def oauth_start(name: str, body: OAuthStartIn):
    server = next((s for s in mcp_manager.load_servers() if s.get("name") == name), None)
    if server is None:
        raise HTTPException(status_code=404, detail="Server not found")
    if server.get("transport") != "http" or not server.get("url"):
        raise HTTPException(status_code=400, detail="OAuth only applies to http transport")
    try:
        url = await mcp_manager.oauth_begin(server, body.origin)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"authorize_url": url}


@router.get("/servers/{name}/oauth/status")
def oauth_status(name: str):
    return mcp_manager.oauth_status(name)


@router.delete("/servers/{name}/oauth")
def oauth_disconnect(name: str):
    mcp_manager.clear_oauth(name)
    return {"ok": True}


_OAUTH_DONE_HTML = """<!doctype html><html><body style="font-family:sans-serif;background:#111;color:#eee;display:flex;align-items:center;justify-content:center;height:100vh">
<div style="text-align:center"><h2>{title}</h2><p>{detail}</p><p style="color:#888">You can close this tab and return to Prism.</p></div></body></html>"""


# NOTE: this router has NO auth dependency — it's the redirect target
# from the identity provider, which won't have our bearer token.
public_router = APIRouter(prefix="/mcp", tags=["mcp"])


# ---------- Android emulator noVNC proxy (token-gated, iframe-friendly) ----------

_HOP_HEADERS = {"host", "authorization", "content-length", "connection", "transfer-encoding"}


@public_router.get("/agent-view/android/{token}/{path:path}")
async def android_view_http(token: str, path: str, request: Request):
    """Reverse-proxy noVNC static assets from the emulator container."""
    from ..services import android_view
    if not android_view.valid_token(token):
        raise HTTPException(status_code=404, detail="Not found")
    qs = request.url.query
    url = f"{android_view.upstream_http()}/{path}" + (f"?{qs}" if qs else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP_HEADERS}
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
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
        return HTMLResponse(_OAUTH_DONE_HTML.format(title="Authorization failed", detail=error), status_code=400)
    if not code or not state:
        return HTMLResponse(_OAUTH_DONE_HTML.format(title="Missing parameters", detail="code/state"), status_code=400)
    import json as _json
    for server in mcp_manager.load_servers():
        pending_raw = get_app_setting(f"mcp_oauth_{server['name']}__pending")
        if not pending_raw:
            continue
        try:
            if _json.loads(pending_raw).get("state") != state:
                continue
            await mcp_manager.oauth_complete(server["name"], code, state)
            return HTMLResponse(_OAUTH_DONE_HTML.format(title="Connected", detail=f"{server['name']} authorized successfully."))
        except Exception as exc:  # noqa: BLE001
            return HTMLResponse(_OAUTH_DONE_HTML.format(title="Token exchange failed", detail=str(exc)), status_code=502)
    return HTMLResponse(_OAUTH_DONE_HTML.format(title="Unknown state", detail="No pending flow matched."), status_code=400)
