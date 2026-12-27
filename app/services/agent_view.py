"""Live view + input forwarding for the remote browser agent.

Captures viewport JPEGs of whichever page the MCP browser tools are
currently using (CloakBrowser via CDP), and forwards click/scroll/type
events back so the dashboard's agent-view panel can be used to take
over the agent's browser.

Performance notes:
- One persistent websocket per page target (sessions are reused across
  polls and input events instead of a handshake per request).
- The current target is sticky: once we know which page the agent is
  on we keep using it, only asking the MCP layer occasionally (the
  frontend sends ?fresh=1 every ~15s to resync).
"""

import asyncio
import base64
import json
import logging
import time
import urllib.request

import websockets

from ..config import get_settings
from ..settings_store import get_app_setting

log = logging.getLogger(__name__)

CAPTURE_TIMEOUT = 10.0
INPUT_TIMEOUT = 8.0
URL_HINT_TTL = 10.0
VIEWPORT_TTL = 2.0
_url_hint_cache: tuple[float, str | None] = (0.0, None)
_sessions: dict[str, dict] = {}
_sticky_target_id: str | None = None


def current_target_id() -> str | None:
    return _sticky_target_id


# ---------- human intervention ----------
#
# When the user takes control of the agent's browser from the dashboard,
# the chat tool loop pauses at the next tool-call boundary until the
# user releases control. The agent then continues from whatever state
# the human left the page in.

_intervention_active = False


def intervention_active() -> bool:
    return _intervention_active


def set_intervention(active: bool) -> None:
    global _intervention_active
    _intervention_active = active
    log.info("agent view intervention %s", "ON" if active else "OFF")


async def wait_if_intervening() -> bool:
    """Block while human intervention is active.

    Returns True if it actually waited. Cancelled if the chat request
    is aborted, so the loop never hangs past the user's stop button.
    """
    if not _intervention_active:
        return False
    waited = False
    while _intervention_active:
        waited = True
        await asyncio.sleep(0.25)
    return waited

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


def _cdp_base() -> str:
    """CDP endpoint for the browser agent (configured per deployment)."""
    return (get_app_setting("agent_view_cdp_url") or get_settings().agent_view_cdp_url
            or "http://127.0.0.1:9222").rstrip("/")


def _targets() -> list[dict]:
    with urllib.request.urlopen(f"{_cdp_base()}/json/list", timeout=5) as resp:
        return json.loads(resp.read())


async def _agent_page_url(force: bool = False) -> str | None:
    """Ask the MCP layer which page the agent is on (best effort, cached)."""
    global _url_hint_cache
    ts, hint = _url_hint_cache
    if not force and time.monotonic() - ts < URL_HINT_TTL:
        return hint
    try:
        from . import mcp_manager
        from ..auth import LEGACY_ADMIN
        res = await mcp_manager.call_tool("picoclaw__browser_current", {}, user=LEGACY_ADMIN)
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


async def _page_targets() -> list[dict]:
    try:
        targets = await asyncio.to_thread(_targets)
    except Exception as exc:  # noqa: BLE001
        log.debug("CDP target list failed: %r", exc)
        return []
    return [
        t for t in targets
        if t.get("type") == "page"
        and t.get("webSocketDebuggerUrl")
        and t.get("url", "").startswith(("http://", "https://"))
    ]


async def _current_target(fresh: bool = False) -> dict | None:
    """Pick the page the agent is using.

    Sticky fast-path: reuse the last known target id so we don't have to
    ask the MCP layer on every poll. `fresh` bypasses the sticky target
    and the URL-hint cache (used for periodic resync).
    """
    global _sticky_target_id
    pages = await _page_targets()
    if not pages:
        _sticky_target_id = None
        return None
    if not fresh and _sticky_target_id:
        for t in pages:
            if t.get("id") == _sticky_target_id:
                return t
        _sticky_target_id = None
    hint = await _agent_page_url(force=fresh)
    target = _pick_target(pages, hint)
    if target is not None:
        _sticky_target_id = target.get("id")
    return target


# ---------- persistent CDP sessions ----------


async def _send(sess: dict, payload: str) -> None:
    async with sess["send_lock"]:
        await sess["ws"].send(payload)


async def _session_reader(tid: str, sess: dict) -> None:
    try:
        async for raw in sess["ws"]:
            try:
                msg = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if msg.get("method") == "Page.screencastFrame":
                params = msg.get("params") or {}
                data = params.get("data")
                if data:
                    try:
                        sess["frame"] = (time.monotonic(), base64.b64decode(data))
                    except Exception:  # noqa: BLE001
                        pass
                sid = params.get("sessionId")
                if sid is not None:
                    sess["ack_mid"] = sess.get("ack_mid", 0) - 1
                    try:
                        await _send(sess, json.dumps({
                            "id": sess["ack_mid"],
                            "method": "Page.screencastFrameAck",
                            "params": {"sessionId": sid},
                        }))
                    except Exception:  # noqa: BLE001
                        pass
                continue
            rid = msg.get("id")
            fut = sess["pending"].pop(rid, None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
    except Exception as exc:  # noqa: BLE001
        log.debug("CDP session %s closed: %r", tid, exc)
    finally:
        sess["closed"] = True
        for fut in sess["pending"].values():
            if not fut.done():
                fut.set_exception(ConnectionError("CDP session closed"))
        sess["pending"].clear()
        _sessions.pop(tid, None)


async def _get_session(target: dict) -> tuple[str, dict]:
    tid = target.get("id") or target["webSocketDebuggerUrl"]
    sess = _sessions.get(tid)
    if sess is not None and not sess.get("closed"):
        return tid, sess
    ws = await websockets.connect(
        target["webSocketDebuggerUrl"],
        max_size=50 * 1024 * 1024,
        ping_interval=20,
    )
    sess = {
        "ws": ws, "pending": {}, "mid": 0, "closed": False,
        "send_lock": asyncio.Lock(),
        "viewport": None,  # (monotonic_ts, width, height)
        "screencast": False,
        "frame": None,  # (monotonic_ts, jpeg_bytes)
        "ack_mid": 0,
    }
    _sessions[tid] = sess
    sess["reader"] = asyncio.create_task(_session_reader(tid, sess))
    return tid, sess


async def _drop_session(tid: str) -> None:
    sess = _sessions.pop(tid, None)
    if sess is None:
        return
    sess["closed"] = True
    reader = sess.get("reader")
    if reader is not None:
        reader.cancel()
    try:
        await sess["ws"].close()
    except Exception:  # noqa: BLE001
        pass
    for fut in sess["pending"].values():
        if not fut.done():
            fut.set_exception(ConnectionError("CDP session dropped"))
    sess["pending"].clear()


async def _cdp(sess: dict, method: str, params: dict | None = None,
              timeout: float = INPUT_TIMEOUT) -> dict:
    loop = asyncio.get_running_loop()
    sess["mid"] += 1
    mid = sess["mid"]
    fut = loop.create_future()
    sess["pending"][mid] = fut
    await _send(sess, json.dumps({"id": mid, "method": method, "params": params or {}}))
    msg = await asyncio.wait_for(fut, timeout=timeout)
    return msg


async def _cdp_many(sess: dict, ops: list[tuple[str, dict]]) -> None:
    """Pipeline a batch of commands and wait for all responses."""
    loop = asyncio.get_running_loop()
    futs = []
    for method, params in ops:
        sess["mid"] += 1
        mid = sess["mid"]
        fut = loop.create_future()
        sess["pending"][mid] = fut
        futs.append(fut)
        await _send(sess, json.dumps({"id": mid, "method": method, "params": params}))
    await asyncio.wait_for(asyncio.gather(*futs), timeout=INPUT_TIMEOUT)


# Injected into the agent's page: draws a fake cursor that follows real
# mouse events (agent tool calls and dashboard clicks both go through
# the CDP Input domain, so the page sees them as genuine input).
_CURSOR_JS = r"""
(() => {
  if (window.__prismCursor) return;
  window.__prismCursor = true;
  const c = document.createElement('div');
  c.style.cssText = 'position:fixed;left:-60px;top:-60px;width:24px;height:24px;z-index:2147483647;pointer-events:none;transition:transform .08s;filter:drop-shadow(0 1px 2px rgba(0,0,0,.7));transform-origin:6px 2px;';
  c.innerHTML = '<svg viewBox="0 0 24 24" width="24" height="24" style="display:block"><path d="M6 2l14 9-6.5 1.5L10 19z" fill="#ff3b30" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/></svg>';
  (document.body || document.documentElement).appendChild(c);
  let tx = -100, ty = -100, x = -100, y = -100;
  const move = (e) => { tx = e.clientX; ty = e.clientY; };
  addEventListener('mousemove', move, true);
  addEventListener('mousedown', () => { c.style.transform = 'scale(1.45)'; }, true);
  addEventListener('mouseup', () => { c.style.transform = 'scale(1)'; }, true);
  const loop = () => {
    x += (tx - x) * 0.4; y += (ty - y) * 0.4;
    c.style.left = x + 'px'; c.style.top = y + 'px';
    requestAnimationFrame(loop);
  };
  loop();
})();
"""


async def _ensure_cursor(sess: dict) -> None:
    """Inject the visible cursor once per page session (survives
    navigations via addScriptToEvaluateOnNewDocument)."""
    if sess.get("cursor_injected"):
        return
    try:
        await _cdp(sess, "Page.addScriptToEvaluateOnNewDocument",
                   {"source": _CURSOR_JS}, timeout=5)
        await _cdp(sess, "Runtime.evaluate",
                   {"expression": _CURSOR_JS}, timeout=5)
        sess["cursor_injected"] = True
    except Exception as exc:  # noqa: BLE001
        log.debug("cursor inject failed: %r", exc)


async def _viewport(sess: dict) -> tuple[float, float] | None:
    cached = sess.get("viewport")
    if cached and time.monotonic() - cached[0] < VIEWPORT_TTL:
        return cached[1], cached[2]
    try:
        msg = await _cdp(sess, "Page.getLayoutMetrics")
        result = msg.get("result") or {}
        vp = result.get("cssLayoutViewport") or result.get("layoutViewport") or {}
        vw = float(vp.get("clientWidth") or vp.get("width") or 0)
        vh = float(vp.get("clientHeight") or vp.get("height") or 0)
        if not vw or not vh:
            return None
        sess["viewport"] = (time.monotonic(), vw, vh)
        return vw, vh
    except Exception as exc:  # noqa: BLE001
        log.debug("viewport lookup failed: %r", exc)
        return None


async def _stop_screencast(sess: dict) -> None:
    if not sess.get("screencast"):
        return
    sess["screencast"] = False
    sess["frame"] = None
    try:
        await _cdp(sess, "Page.stopScreencast", timeout=3)
    except Exception:  # noqa: BLE001
        pass


async def capture_view(fresh: bool = False) -> tuple[bytes, str] | None:
    """Return (jpeg_bytes, page_url) of the agent's current page, or None.

    Uses Page.startScreencast so frames are pushed by the browser only
    when the page actually changes; falls back to an on-demand
    Page.captureScreenshot for the first frame / static pages.
    """
    global _sticky_target_id
    for _attempt in range(2):
        target = await _current_target(fresh=fresh and _attempt == 0)
        if target is None:
            return None
        tid = target.get("id") or target["webSocketDebuggerUrl"]
        try:
            _, sess = await _get_session(target)
            # stop screencast on any other sessions (stale targets)
            for other_id, other in list(_sessions.items()):
                if other_id != tid and other.get("screencast"):
                    asyncio.create_task(_stop_screencast(other))
            await _ensure_cursor(sess)
            if not sess.get("screencast"):
                await _cdp(sess, "Page.startScreencast", {
                    "format": "jpeg", "quality": 60,
                    "maxWidth": 1280, "maxHeight": 800,
                    "everyNthFrame": 1,
                }, timeout=CAPTURE_TIMEOUT)
                sess["screencast"] = True
                sess["frame"] = None
            # wait briefly for a pushed frame, else capture on demand
            frame = sess.get("frame")
            if frame is None:
                deadline = asyncio.get_running_loop().time() + 0.8
                while frame is None:
                    if asyncio.get_running_loop().time() > deadline:
                        break
                    await asyncio.sleep(0.05)
                    frame = sess.get("frame")
            if frame is not None:
                _sticky_target_id = tid
                return frame[1], target.get("url", "")
            msg = await _cdp(sess, "Page.captureScreenshot", {
                "format": "jpeg", "quality": 55,
            }, timeout=CAPTURE_TIMEOUT)
            data = (msg.get("result") or {}).get("data")
            if not data:
                return None
            _sticky_target_id = tid
            return base64.b64decode(data), target.get("url", "")
        except Exception as exc:  # noqa: BLE001
            log.debug("CDP screenshot failed: %r", exc)
            await _drop_session(tid)
            _sticky_target_id = None
            await asyncio.sleep(0.2)
    return None


async def stop_view() -> None:
    """Stop screencast on all sessions (called when the panel closes)."""
    for sess in list(_sessions.values()):
        await _stop_screencast(sess)


async def frame_stream():
    """SSE generator: pushes the latest screencast frame whenever the
    agent's page changes. Server-side this is a ~10Hz check of the
    buffered frame, so it only emits on actual changes."""
    last_ts = 0.0
    last_fresh = 0.0
    last_send = 0.0
    last_frame_time = 0.0
    try:
        while True:
            now = time.monotonic()
            fresh = now - last_fresh > 15.0
            if fresh:
                last_fresh = now
            target = await _current_target(fresh=fresh)
            if target is None:
                yield ": no-target\n\n"
                await asyncio.sleep(1.0)
                continue
            tid = target.get("id") or target["webSocketDebuggerUrl"]
            try:
                _, sess = await _get_session(target)
                for other_id, other in list(_sessions.items()):
                    if other_id != tid and other.get("screencast"):
                        asyncio.create_task(_stop_screencast(other))
                if not sess.get("screencast"):
                    await _cdp(sess, "Page.startScreencast", {
                        "format": "jpeg", "quality": 60,
                        "maxWidth": 1280, "maxHeight": 800,
                        "everyNthFrame": 1,
                    }, timeout=CAPTURE_TIMEOUT)
                    sess["screencast"] = True
                    sess["frame"] = None
                await _ensure_cursor(sess)
            except Exception as exc:  # noqa: BLE001
                log.debug("stream setup failed: %r", exc)
                await asyncio.sleep(1.0)
                continue
            frame = sess.get("frame")
            if frame is not None and frame[0] != last_ts:
                last_ts = frame[0]
                last_frame_time = now
                last_send = now
                payload = json.dumps({
                    "url": target.get("url", ""),
                    "target": tid,
                    "img": base64.b64encode(frame[1]).decode("ascii"),
                })
                yield f"event: frame\ndata: {payload}\n\n"
            elif now - last_frame_time > 3.0:
                # Screencast can be throttled (e.g. background tab) — force
                # a fresh capture so the view can't go stale.
                data = None
                try:
                    msg = await _cdp(sess, "Page.captureScreenshot", {
                        "format": "jpeg", "quality": 55,
                    }, timeout=CAPTURE_TIMEOUT)
                    data = (msg.get("result") or {}).get("data")
                except Exception as exc:  # noqa: BLE001
                    log.debug("stream fallback capture failed: %r", exc)
                    await _drop_session(tid)
                last_frame_time = now
                if data:
                    last_send = now
                    payload = json.dumps({
                        "url": target.get("url", ""),
                        "target": tid,
                        "img": data,
                    })
                    yield f"event: frame\ndata: {payload}\n\n"
                await asyncio.sleep(1.0)
            elif now - last_send > 5.0:
                last_send = now
                yield ": ka\n\n"
            await asyncio.sleep(0.1)
    finally:
        await stop_view()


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


async def send_input(events: list[dict], target_id: str | None = None) -> bool:
    """Forward a batch of UI events to the agent's current page."""
    global _sticky_target_id
    if not events:
        return False
    target = None
    if target_id:
        for t in await _page_targets():
            if t.get("id") == target_id:
                target = t
                break
    if target is None:
        target = await _current_target()
    if target is None:
        return False
    tid = target.get("id") or target["webSocketDebuggerUrl"]
    try:
        _, sess = await _get_session(target)
        vw = vh = 0.0
        if any(e.get("kind") in ("click", "move", "wheel") for e in events):
            vp = await _viewport(sess)
            if vp is None:
                return False
            vw, vh = vp
        ops = _build_ops(events, vw, vh)
        if not ops:
            return True
        await _cdp_many(sess, ops)
        _sticky_target_id = tid
        return True
    except Exception as exc:  # noqa: BLE001
        log.debug("CDP input failed: %r", exc)
        await _drop_session(tid)
        return False
