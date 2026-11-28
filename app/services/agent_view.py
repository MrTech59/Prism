"""Live view of the remote browser agent (CloakBrowser via CDP).

Captures a viewport JPEG of whichever page the MCP browser tools are
currently using, so the dashboard can show a small "what is the agent
looking at" window.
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
URL_HINT_TTL = 5.0
_url_hint_cache: tuple[float, str | None] = (0.0, None)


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
    url_hint = await _agent_page_url()
    for _attempt in range(2):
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
        target = _pick_target(pages, url_hint)
        if target is None:
            return None
        data = await _screenshot(target)
        if data is not None:
            return data, target.get("url", "")
        # target may be stale — refetch and retry once
        await asyncio.sleep(0.3)
    return None
