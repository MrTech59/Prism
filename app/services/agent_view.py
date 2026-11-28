"""Live view + input forwarding for the remote browser agent.

Captures viewport JPEGs of whichever page the MCP browser tools are
currently using (CloakBrowser via CDP), and forwards click/scroll/type
events back so the dashboard's agent-view panel can be used to take
over the agent's browser.
"""

import asyncio
import base64
import json
import logging
import time
import urllib.request

import websockets

log = logging.getLogger(__name__)

CDP_BASE = "http://192.168.3.137:9222"
CAPTURE_TIMEOUT = 10.0
INPUT_TIMEOUT = 8.0
URL_HINT_TTL = 5.0
_url_hint_cache: tuple[float, str | None] = (0.0, None)

# DOM key -> (windowsVirtualKeyCode, code)
_KEY_CODES = {
    "Enter": (13, "Enter"),
    "Backspace": (8, "Backspace"),
    "Tab": (9, "Tab"),
    "Escape": (27, "Escape"),
    "Delete": (46, "Delete"),
    "ArrowLeft": (37, "ArrowLeft"),
    "ArrowUp": (38, "ArrowUp"),
    "ArrowRight": (39, "ArrowRight"),
    "ArrowDown": (40, "ArrowDown"),
    "Home": (36, "Home"),
    "End": (35, "End"),
    "PageUp": (33, "PageUp"),
    "PageDown": (34, "PageDown"),
}


def _targets() -> list[dict]:
    with urllib.request.urlopen(f"{CDP_BASE}/json/list", timeout=5) as resp:
        return json.loads(resp.read())


async def _agent_page_url() -> str | None:
    """Ask the MCP layer which page the agent is on (best effort, cached)."""
    global _url_hint_cache
    ts, hint = _url_hint_cache
    if time.monotonic() - ts < URL_HINT_TTL:
        return hint
    try:
        from . import mcp_manager
        res = await mcp_manager.call_tool("picoclaw__browser_current", {})
        for line in (res.get("content") or "").splitlines():
            if line.startswith("URL:"):
                hint = line[4:].strip()
                break
    except Exception as exc:  # noqa: BLE001
        log.debug("browser_current lookup failed: %r", exc)
    _url_hint_cache = (time.monotonic(), hint)
    return hint


def _pick_target(pages: list[dict], url_hint: str | None) -> dict | None:
    if not pages:
        return None
    if url_hint:
        for t in pages:
            if t.get("url", "").startswith(url_hint) or url_hint.startswith(t.get("url", "")):
                return t
        # fall back to host+path prefix match
        hint_path = url_hint.split("?")[0].rstrip("/")
        for t in pages:
            if t.get("url", "").split("?")[0].rstrip("/") == hint_path:
                return t
    return pages[0]


async def _current_target() -> dict | None:
    try:
        targets = await asyncio.to_thread(_targets)
    except Exception as exc:  # noqa: BLE001
        log.debug("CDP target list failed: %r", exc)
        return None
    pages = [
        t for t in targets
        if t.get("type") == "page"
        and t.get("webSocketDebuggerUrl")
        and t.get("url", "").startswith(("http://", "https://"))
    ]
    return _pick_target(pages, await _agent_page_url())


async def _screenshot(target: dict) -> bytes | None:
    try:
        async with websockets.connect(
            target["webSocketDebuggerUrl"], max_size=20 * 1024 * 1024
        ) as ws:
            await ws.send(json.dumps({
                "id": 1,
                "method": "Page.captureScreenshot",
                "params": {"format": "jpeg", "quality": 55},
            }))
            deadline = asyncio.get_running_loop().time() + CAPTURE_TIMEOUT
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return None
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                msg = json.loads(raw)
                if msg.get("id") == 1:
                    if "result" not in msg:
                        return None
                    return base64.b64decode(msg["result"]["data"])
    except Exception as exc:  # noqa: BLE001
        log.debug("CDP screenshot failed: %r", exc)
        return None


async def capture_view() -> tuple[bytes, str] | None:
    """Return (jpeg_bytes, page_url) of the agent's current page, or None."""
    for _attempt in range(2):
        target = await _current_target()
        if target is None:
            return None
        data = await _screenshot(target)
        if data is not None:
            return data, target.get("url", "")
        # target may be stale — retry once with a fresh target list
        await asyncio.sleep(0.3)
    return None


# ---------- input forwarding ----------


def _build_ops(events: list[dict], vw: float, vh: float) -> list[tuple[str, dict]]:
    """Translate frontend events into CDP Input.* commands.

    Coordinates arrive as fractions (0..1) of the viewport so they are
    resolution/DPR independent.
    """
    ops: list[tuple[str, dict]] = []
    for ev in events:
        kind = ev.get("kind")
        fx, fy = ev.get("fx"), ev.get("fy")
        x = round((fx or 0) * vw)
        y = round((fy or 0) * vh)
        if kind == "click":
            count = int(ev.get("count") or 1)
            for t in ("mousePressed", "mouseReleased"):
                ops.append(("Input.dispatchMouseEvent", {
                    "type": t, "x": x, "y": y,
                    "button": "left", "clickCount": count,
                }))
        elif kind == "move":
            ops.append(("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}))
        elif kind == "wheel":
            ops.append(("Input.dispatchMouseEvent", {
                "type": "mouseWheel", "x": x, "y": y,
                "deltaX": float(ev.get("deltaX") or 0),
                "deltaY": float(ev.get("deltaY") or 0),
            }))
        elif kind == "text":
            text = ev.get("text") or ""
            if text:
                ops.append(("Input.insertText", {"text": text}))
        elif kind == "key":
            key = ev.get("key") or ""
            if key not in _KEY_CODES:
                continue
            code_id, code_name = _KEY_CODES[key]
            base = {
                "key": key, "code": code_name,
                "windowsVirtualKeyCode": code_id,
                "nativeVirtualKeyCode": code_id,
            }
            down_type = "keyDown" if key == "Enter" else "rawKeyDown"
            down = dict(base, type=down_type)
            if key == "Enter":
                down["text"] = "\r"
            ops.append(("Input.dispatchKeyEvent", down))
            ops.append(("Input.dispatchKeyEvent", dict(base, type="keyUp")))
    return ops


async def send_input(events: list[dict]) -> bool:
    """Forward a batch of UI events to the agent's current page."""
    if not events:
        return False
    target = await _current_target()
    if target is None:
        return False
    try:
        async with websockets.connect(
            target["webSocketDebuggerUrl"], max_size=20 * 1024 * 1024
        ) as ws:
            pending: dict[int, asyncio.Future] = {}
            mid = 0

            async def _reader() -> None:
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    rid = msg.get("id")
                    if rid in pending and not pending[rid].done():
                        pending[rid].set_result(msg)

            reader = asyncio.create_task(_reader())
            try:
                needs_viewport = any(
                    e.get("kind") in ("click", "move", "wheel") for e in events
                )
                vw = vh = 0.0
                if needs_viewport:
                    mid += 1
                    await ws.send(json.dumps({
                        "id": mid, "method": "Page.getLayoutMetrics",
                    }))
                    pending[mid] = asyncio.get_running_loop().create_future()
                    msg = await asyncio.wait_for(
                        pending[mid], timeout=INPUT_TIMEOUT
                    )
                    result = msg.get("result") or {}
                    vp = (result.get("cssLayoutViewport")
                          or result.get("layoutViewport") or {})
                    vw = float(vp.get("clientWidth") or vp.get("width") or 0)
                    vh = float(vp.get("clientHeight") or vp.get("height") or 0)
                    if not vw or not vh:
                        return False

                ops = _build_ops(events, vw, vh)
                if not ops:
                    return True
                for method, params in ops:
                    mid += 1
                    await ws.send(json.dumps({
                        "id": mid, "method": method, "params": params,
                    }))
                    pending[mid] = asyncio.get_running_loop().create_future()
                # wait for all commands to be processed before closing
                await asyncio.wait_for(
                    asyncio.gather(*pending.values()), timeout=INPUT_TIMEOUT
                )
                return True
            finally:
                reader.cancel()
    except Exception as exc:  # noqa: BLE001
        log.debug("CDP input failed: %r", exc)
        return False
