"""Prism browser MCP — browser_* tools over Streamable HTTP.

Self-contained alternative to the picoclaw-browser deployment: no
Keycloak, no OAuth flow, no ngrok. Auth is a single bearer token
(`BROWSER_MCP_TOKEN`) sent in the `Authorization: Bearer ...` header.
Query-string tokens are NOT accepted (they leak into access logs and
browser history). When unset the server refuses to bind to a non-loopback
address; the default bind is 127.0.0.1.

Browser backend: connects to a CDP endpoint (`CLOAK_CDP_URL`, e.g. the
cloak container on the docker host) when set, otherwise launches the
Chromium bundled with Playwright (`BROWSER_HEADLESS`, default true).

Environment:
    MCP_HOST / MCP_PORT     bind address (default 127.0.0.1:8812)
    BROWSER_MCP_TOKEN       bearer token Prism must send in the
                            Authorization header (required for non-loopback
                            binds; query-string tokens are rejected)
    BROWSER_DOWNLOAD_DIR    where screenshots/downloads are saved
                            (default ./downloads next to this file)
    CLOAK_CDP_URL           CDP endpoint; empty = local Chromium
    BROWSER_HEADLESS        "false" for a visible browser window (xvfb)
    CLOAK_START_URL         page opened on fresh tabs (default google.com)
    BROWSER_CALL_TIMEOUT    per-call seconds (default 30)
    MCP_ALLOWED_HOSTS       Host allowlist override (dns-rebinding guard)
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urljoin

import uvicorn
from mcp.server.fastmcp import FastMCP, Image
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("prism-browser")

# Optional .env next to this file (systemd EnvironmentFile also works).
_ENV_FILE = Path(__file__).resolve().with_name(".env")
try:
    for _raw in _ENV_FILE.read_text(encoding="utf-8").splitlines():
        _line = _raw.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        if _line.startswith("export "):
            _line = _line[7:].lstrip()
        _k, _, _v = _line.partition("=")
        _v = _v.strip()
        if len(_v) >= 2 and _v[0] == _v[-1] and _v[0] in "\"'":
            _v = _v[1:-1]
        if _k.strip():
            os.environ.setdefault(_k.strip(), _v)
except OSError:
    pass


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

HOST = os.getenv("MCP_HOST", "127.0.0.1")
_port_env = os.getenv("MCP_PORT")
PORT_CANDIDATES = [int(_port_env)] if _port_env else [8812]
PORT = PORT_CANDIDATES[0]

CDP_URL = os.getenv("CLOAK_CDP_URL", "").rstrip("/")
BROWSER_CALL_TIMEOUT = float(os.getenv("BROWSER_CALL_TIMEOUT", "30"))
BROWSER_TIMEOUT_MS = int(BROWSER_CALL_TIMEOUT * 1000)
BROWSER_PING_TIMEOUT = float(os.getenv("BROWSER_PING_TIMEOUT", "3"))
BROWSER_HEADLESS = os.getenv("BROWSER_HEADLESS", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
START_URL = os.getenv("CLOAK_START_URL", "https://www.google.com").strip()
BROWSER_MCP_TOKEN = os.getenv("BROWSER_MCP_TOKEN", "").strip()

DOWNLOAD_DIR = Path(
    os.getenv("BROWSER_DOWNLOAD_DIR", "").strip()
    or (Path(__file__).resolve().parent / "downloads")
).expanduser()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_HOSTS = [
    h.strip() for h in os.getenv(
        "MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*,[::1]:*",
    ).split(",") if h.strip()
]
ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv(
        "MCP_ALLOWED_ORIGINS",
        "http://localhost:*,http://127.0.0.1:*,https://localhost:*",
    ).split(",") if o.strip()
]

TRANSPORT_SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=ALLOWED_HOSTS,
    allowed_origins=ALLOWED_ORIGINS,
)


# ---------------------------------------------------------------------------
# FastMCP instance
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "prism-browser",
    host=HOST,
    port=PORT,
    streamable_http_path="/mcp",
    transport_security=TRANSPORT_SECURITY,
)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> Response:
    return JSONResponse({"status": "ok"})


class BearerAuthMiddleware:
    """Require ``Authorization: Bearer <token>`` on /mcp when configured.

    Query-string ``?token=`` values are deliberately ignored: URLs leak
    through access logs, proxies and browser history.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Never let bearer/token query parameters reach access logs or app code.
        if scope["type"] in ("http", "websocket"):
            qs = scope.get("query_string", b"")
            if qs:
                parts = qs.decode("latin-1", "ignore").split("&")
                kept = [p for p in parts
                        if not p.lower().startswith(("token=", "access_token=", "api_key=", "secret="))]
                scope["query_string"] = "&".join(kept).encode("latin-1")
        if (
            BROWSER_MCP_TOKEN
            and scope["type"] in ("http", "websocket")
            and scope.get("path", "").startswith("/mcp")
        ):
            auth = ""
            for k, v in scope.get("headers", []):
                if k.lower() == b"authorization":
                    auth = v.decode("latin-1").strip()
                    break
            parts = auth.split(None, 1)
            ok = (
                len(parts) == 2 and parts[0].lower() == "bearer"
                and hmac.compare_digest(parts[1].strip(), BROWSER_MCP_TOKEN)
            )
            if not ok:
                resp = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="prism-browser"'},
                )
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# Browser session
# ---------------------------------------------------------------------------

pw = None
browser = None
context = None
page = None


async def _reset_browser() -> None:
    """Drop cached Playwright/CDP state so the next call reconnects."""
    global pw, browser, context, page

    page = None
    context = None
    browser = None
    if pw is not None:
        try:
            await asyncio.wait_for(pw.stop(), timeout=5)
        except Exception:  # noqa: BLE001 - best-effort cleanup
            pass
    pw = None


async def get_page():
    global pw, browser, context, page

    if page is not None and not page.is_closed():
        # A cached Playwright Page can look open even after the CDP socket
        # has gone silent. Ping it before trusting it.
        try:
            await asyncio.wait_for(
                page.evaluate("1"), timeout=BROWSER_PING_TIMEOUT
            )
            return page
        except Exception:  # noqa: BLE001 - stale, fall through and reconnect
            await _reset_browser()

    await _reset_browser()

    pw = await async_playwright().start()
    try:
        if CDP_URL:
            try:
                browser = await pw.chromium.connect_over_cdp(
                    CDP_URL, timeout=BROWSER_TIMEOUT_MS,
                )
            except Exception:
                logger.warning(
                    "CDP connect to %s failed — falling back to local Chromium",
                    CDP_URL,
                )
                browser = await pw.chromium.launch(headless=BROWSER_HEADLESS)
        else:
            browser = await pw.chromium.launch(headless=BROWSER_HEADLESS)

        if browser.contexts:
            context = browser.contexts[0]
        else:
            context = await asyncio.wait_for(
                browser.new_context(), timeout=BROWSER_CALL_TIMEOUT
            )

        if context.pages:
            page = context.pages[0]
        else:
            page = await asyncio.wait_for(
                context.new_page(), timeout=BROWSER_CALL_TIMEOUT
            )

    except Exception:
        await _reset_browser()
        raise

    # A fresh page (new tab / blank) opens to the configured start URL.
    is_fresh = page.url in ("", "about:blank") or page.url.startswith(
        "chrome://new-tab-page"
    )
    if START_URL and is_fresh:
        try:
            await asyncio.wait_for(
                page.goto(START_URL, wait_until="domcontentloaded"),
                timeout=BROWSER_CALL_TIMEOUT,
            )
        except Exception:  # noqa: BLE001 - startup navigation is best-effort
            pass

    return page


async def _page_title(p) -> str:
    """Read a page title with a hard deadline instead of hanging forever."""
    return await asyncio.wait_for(
        p.title(), timeout=BROWSER_CALL_TIMEOUT
    )


# ---------------------------------------------------------------------------
# Tool decorator (logging wrapper; auth is handled at the transport)
# ---------------------------------------------------------------------------

F = TypeVar("F", bound=Callable[..., Awaitable[Any]])


def tool() -> Callable[[F], F]:
    def decorator(fn: F) -> F:
        @wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            name = getattr(fn, "__name__", "unknown")
            preview = ", ".join(
                [repr(arg)[:80] for arg in args]
                + [f"{key}={value!r}"[:120] for key, value in kwargs.items()]
            )
            logger.info("tool start: %s(%s)", name, preview)
            started = time.perf_counter()
            try:
                result = await fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - log then re-raise
                detail = str(exc).splitlines()
                logger.error(
                    "tool failed: %s after %.2fs: %s: %s",
                    name, time.perf_counter() - started,
                    type(exc).__name__,
                    (detail[0][:300] if detail else ""),
                )
                raise
            logger.info("tool done: %s in %.2fs", name, time.perf_counter() - started)
            return result

        return mcp.tool()(wrapper)  # type: ignore[return-value]

    return decorator


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Tools (all existing tools preserved)
# ---------------------------------------------------------------------------

@tool()
async def browser_navigate(url: str) -> str:
    """Navigate the current browser tab to a URL."""
    p = await get_page()

    await p.goto(
        url,
        wait_until="domcontentloaded",
        timeout=30000,
    )

    return f"TITLE: {await _page_title(p)}\nURL: {p.url}"


@tool()
async def browser_read() -> str:
    """Read visible text from the current webpage."""
    p = await get_page()

    return await p.locator("body").inner_text(
        timeout=10000
    )


@tool()
async def browser_click(selector: str) -> str:
    """Click an element using a CSS or Playwright selector."""
    p = await get_page()

    loc = p.locator(selector)
    count = await loc.count()

    # LLMs often guess CSS that no longer matches the live DOM (e.g. Amazon
    # rewrote its search-result markup).  Fall back to visible text, then
    # fail immediately with guidance instead of burning the click timeout.
    if count == 0:
        text_loc = p.get_by_text(selector, exact=False)
        if await text_loc.count() > 0:
            loc = text_loc
            count = await loc.count()

    if count == 0:
        raise ToolError(
            f'No element matched selector "{selector}" on {p.url}. '
            "Run browser_links (or browser_find) first, then pass a "
            "selector that exists on the current page."
        )

    visible = loc.filter(visible=True)
    target = visible.first if await visible.count() else loc.first

    url_before = p.url
    logger.info(
        "CLICK_START url=%s selector=%s", url_before, selector
    )

    last_error = ""
    clicked = False
    for extra in ({}, {"force": True}):
        try:
            await target.click(
                timeout=BROWSER_TIMEOUT_MS,
                no_wait_after=True,
                **extra,
            )
            clicked = True
            break
        except Exception as exc:  # noqa: BLE001 - try the next strategy
            last_error = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"

    if not clicked:
        # Last resort: fire the DOM click handler directly.  This bypasses
        # overlays/actionability checks that often block result links.
        try:
            await target.evaluate("el => el.click()")
            clicked = True
        except Exception as exc:  # noqa: BLE001
            raise ToolError(
                f'Could not click "{selector}" ({count} match(es)) on '
                f"{p.url}. {last_error} | DOM fallback: "
                f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
            ) from exc

    # A click may or may not navigate.  Poll briefly for a URL change, then
    # read the title without waiting for the whole document to finish loading
    # (Amazon product pages can take far longer than the caller's patience).
    deadline = time.monotonic() + min(BROWSER_CALL_TIMEOUT, 3)
    url_after_click = p.url
    logger.info(
        "CLICK_END url_before=%s url_after_click=%s changed=%s",
        url_before, url_after_click, url_after_click != url_before,
    )
    while p.url == url_before and time.monotonic() < deadline:
        await asyncio.sleep(0.1)

    title = ""
    title_deadline = time.monotonic() + min(BROWSER_CALL_TIMEOUT, 2.5)
    while time.monotonic() < title_deadline:
        try:
            candidate = await asyncio.wait_for(p.title(), timeout=0.75)
        except Exception:  # noqa: BLE001 - context destroyed mid-navigation
            candidate = ""
        if candidate.strip() and not candidate.startswith("Loading"):
            title = candidate
            break
        await asyncio.sleep(0.1)

    if not title:
        title = "(page still loading)"

    return (
        f"Clicked: {selector} ({count} match(es))\n"
        f"TITLE: {title}\nURL: {p.url}"
    )


@tool()
async def browser_type(selector: str, text: str) -> str:
    """Enter text into an input using a CSS selector."""
    p = await get_page()

    await p.locator(selector).fill(text)

    return f"Typed text into: {selector}"


@tool()
async def browser_wait(seconds: float = 2) -> str:
    """Wait for dynamic webpage content."""
    p = await get_page()

    await p.wait_for_timeout(
        int(seconds * 1000)
    )

    return f"Waited {seconds} seconds"


@tool()
async def browser_back() -> str:
    """Go back one page."""
    p = await get_page()

    try:
        await p.go_back(
            wait_until="domcontentloaded",
            timeout=5000,
        )
    except PlaywrightTimeoutError:  # noqa: BLE001 - navigation may still complete
        pass

    return f"TITLE: {await _page_title(p)}\nURL: {p.url}"


@tool()
async def browser_current() -> str:
    """Return the current page title and URL."""

    async def _read_current() -> str:
        p = await get_page()
        return f"TITLE: {await _page_title(p)}\nURL: {p.url}"

    try:
        return await asyncio.wait_for(
            _read_current(), timeout=BROWSER_CALL_TIMEOUT
        )
    except (asyncio.TimeoutError, PlaywrightTimeoutError) as exc:
        await _reset_browser()
        raise ToolError(
            "CloakBrowser did not answer within "
            f"{BROWSER_CALL_TIMEOUT:.0f}s. The CDP endpoint at {CDP_URL} "
            "is wedged or the cached DevTools connection went stale; it has "
            "been reset. Retry once, then restart 'cloak' if it persists."
        ) from exc


@tool()
async def browser_screenshot() -> list:
    """Take a full-page screenshot and return it as an image."""
    p = await get_page()

    path = DOWNLOAD_DIR / "screenshot.png"

    await p.screenshot(
        path=str(path),
        full_page=True,
    )

    return [f"Screenshot saved to {path}", Image(path=str(path))]


@tool()
async def browser_find(text: str) -> str:
    """Find visible elements containing the specified text."""
    p = await get_page()

    locator = p.get_by_text(
        text,
        exact=False,
    )

    count = await locator.count()

    if count == 0:
        return f'No visible elements found containing "{text}".'

    results = []

    for i in range(min(count, 20)):
        element = locator.nth(i)

        try:
            tag = await element.evaluate(
                "(el) => el.tagName"
            )

            content = (
                await element.inner_text()
            ).strip()

            if content:
                results.append(
                    f"{i + 1}. <{tag.lower()}> "
                    f"{content[:500]}"
                )
        except Exception:
            pass

    return "\n".join(results)




_SNAPSHOT_JS = r"""
() => {
  const INTERACTIVE = "input,textarea,select,button,a[href],[role=button],[role=link],[contenteditable=true]";
  const out = [];
  const seen = new Set();
  function esc(s) { return String(s).replace(/\\/g, "\\\\").replace(/"/g, '\\"').slice(0, 60); }
  function consider(el, root, depth) {
    if (seen.has(el) || out.length >= 100) return;
    seen.add(el);
    try {
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) return;
      const cs = getComputedStyle(el);
      if (cs.visibility === "hidden" || cs.display === "none") return;
      const type = (el.type || "").toLowerCase();
      if (type === "hidden") return;
      const tag = el.tagName.toLowerCase();
      const isInteractive = el.matches(INTERACTIVE);
      const clickable = cs.cursor === "pointer";
      if (!isInteractive && !clickable) return;
      const text = (el.innerText || el.value || el.placeholder || el.getAttribute("aria-label") || "").trim().replace(/\s+/g, " ").slice(0, 80);
      if ((tag === "a" || tag === "button" || tag === "div" || tag === "span") && !text && !el.getAttribute("aria-label")) return;
      let sel = "";
      if (el.id) sel = "#" + CSS.escape(el.id);
      else if (el.name) sel = tag + "[name=\"" + esc(el.name) + "\"]";
      else if (el.placeholder) sel = tag + "[placeholder=\"" + esc(el.placeholder) + "\"]";
      else {
        const label = el.getAttribute("aria-label") || "";
        if (label) sel = tag + "[aria-label=\"" + esc(label) + "\"]";
        else if (text && text.length <= 60) sel = tag + ":has-text(\"" + esc(text) + "\")";
        else sel = tag;
      }
      out.push({ tag, type, text, selector: sel });
    } catch (e) {}
  }
  function walk(root, depth) {
    if (depth > 4 || out.length >= 100) return;
    let all;
    try { all = root.querySelectorAll("*"); } catch (e) { return; }
    for (const el of all) {
      if (out.length >= 100) return;
      if (el.shadowRoot) { walk(el.shadowRoot, depth + 1); continue; }
      consider(el, root, depth);
    }
  }
  walk(document, 0);
  return out;
}
"""


@tool()
async def browser_snapshot() -> str:
    """List visible interactive elements (inputs, buttons, links, selects)
    with CSS selectors you can pass to browser_click/browser_type.
    Use this before clicking or typing — it shows what is actually on the page."""
    p = await get_page()
    try:
        items = await p.evaluate(_SNAPSHOT_JS)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"browser_snapshot failed: {exc}") from exc
    if not items:
        return "No interactive elements found on the page."
    lines = []
    for i, it in enumerate(items):
        t = it.get("type") or ""
        suffix = " type=" + t if t else ""
        lines.append(
            "%d. <%s%s> %s  =>  %s"
            % (i + 1, it["tag"], suffix, it["text"][:60], it["selector"])
        )
    return "\n".join(lines)


@tool()
async def browser_press(key: str) -> str:
    """Press a keyboard key."""
    p = await get_page()

    await p.keyboard.press(key)

    return f"Pressed key: {key}"


@tool()
async def browser_tabs() -> str:
    """List all open browser tabs."""
    await get_page()

    results = []

    for i, tab in enumerate(context.pages):
        try:
            title = await _page_title(tab)
        except Exception:
            title = ""

        results.append(
            f"{i}: {title} — {tab.url}"
        )

    return "\n".join(results)


@tool()
async def browser_new_tab(
    url: str = "about:blank",
) -> str:
    """Open a new browser tab."""
    global page

    await get_page()

    page = await context.new_page()

    if url != "about:blank":
        await page.goto(
            url,
            wait_until="domcontentloaded",
            timeout=30000,
        )

    return f"Opened new tab: {page.url}"


@tool()
async def browser_switch_tab(index: int) -> str:
    """Switch to an existing browser tab by index."""
    global page

    await get_page()

    pages = context.pages

    if index < 0 or index >= len(pages):
        return (
            f"Invalid tab index. "
            f"There are {len(pages)} tabs."
        )

    page = pages[index]

    return (
        f"Switched to tab {index}: "
        f"{page.url}"
    )


@tool()
async def browser_links() -> str:
    """List links on the current webpage."""
    p = await get_page()

    links = p.locator("a")
    count = await links.count()

    results = []

    for i in range(min(count, 100)):
        link = links.nth(i)

        try:
            text = (
                await link.inner_text()
            ).strip()

            href = await link.get_attribute(
                "href"
            )

            if href:
                href = urljoin(
                    p.url,
                    href,
                )

            if text or href:
                results.append(
                    f"{i + 1}. "
                    f"{text[:200]} -> {href}"
                )

        except Exception:
            pass

    return "\n".join(results)


@tool()
async def browser_wait_for(
    selector: str,
    timeout: int = 10000,
) -> str:
    """Wait until an element matching a CSS selector appears."""
    p = await get_page()

    try:
        await p.locator(selector).wait_for(
            state="visible",
            timeout=timeout,
        )

        return (
            f"Element appeared: {selector}"
        )

    except PlaywrightTimeoutError:
        return (
            f"Timed out waiting for: "
            f"{selector}"
        )


@tool()
async def browser_scroll(
    direction: str = "down",
    amount: int = 700,
) -> str:
    """Scroll the webpage up or down by a number of pixels."""
    p = await get_page()

    if direction.lower() == "up":
        amount = -abs(amount)
    else:
        amount = abs(amount)

    await p.mouse.wheel(
        0,
        amount,
    )

    return (
        f"Scrolled {direction} "
        f"{abs(amount)} pixels"
    )


@tool()
async def browser_select(
    selector: str,
    value: str,
) -> str:
    """Select an option from a HTML select element."""
    p = await get_page()

    selected = await p.locator(
        selector
    ).select_option(value)

    return (
        f"Selected {selected} "
        f"in {selector}"
    )


@tool()
async def browser_get_attribute(
    selector: str,
    attribute: str,
) -> str:
    """Get an HTML attribute from an element."""
    p = await get_page()

    value = await p.locator(
        selector
    ).first.get_attribute(attribute)

    if value is None:
        return (
            f"Attribute '{attribute}' "
            f"not found."
        )

    return value


@tool()
async def browser_download(
    selector: str,
) -> str:
    """
    Click a download link/button and save the
    downloaded file to the browser server's
    controlled downloads directory.

    The file is NOT allowed to choose an
    arbitrary filesystem path.
    """

    p = await get_page()

    try:
        async with p.expect_download(
            timeout=30000
        ) as download_info:

            await p.locator(
                selector
            ).click(timeout=10000)

        download = await download_info.value

        filename = (
            download.suggested_filename
            or "download"
        )

        destination = (
            DOWNLOAD_DIR / filename
        )

        await download.save_as(
            str(destination)
        )

        size = destination.stat().st_size

        return (
            f"Download complete.\n"
            f"Filename: {filename}\n"
            f"Size: {size} bytes\n"
            f"Server path: {destination}"
        )

    except PlaywrightTimeoutError:
        return (
            "Download timed out. "
            "The clicked element may not "
            "have triggered a browser download."
        )


@tool()
async def browser_links_all() -> str:
    """Return all links on the current webpage."""
    p = await get_page()
    links = p.locator("a")
    count = await links.count()
    results = []

    for i in range(count):
        try:
            link = links.nth(i)
            text = (await link.inner_text()).strip()
            href = await link.get_attribute("href")

            if href:
                href = urljoin(p.url, href)

            if text or href:
                results.append(f"{i + 1}. {text[:200]} -> {href}")
        except Exception:
            pass

    return "\n".join(results)


@tool()
async def browser_read_chunk(
    offset: int = 0,
    length: int = 20000,
) -> str:
    """Read visible page text in chunks."""
    p = await get_page()
    text = await p.locator("body").inner_text(timeout=10000)

    end = min(offset + length, len(text))

    return (
        f"TOTAL: {len(text)} characters\n"
        f"RANGE: {offset}-{end}\n\n"
        f"{text[offset:end]}"
    )


@tool()
async def browser_extract_links() -> str:
    """Extract useful links with text and URLs."""
    p = await get_page()

    data = await p.locator("a").evaluate_all("""
        els => els.map(a => ({
            text: (a.innerText || a.textContent || '').trim(),
            href: a.href
        })).filter(x => x.text || x.href)
    """)

    return str(data)


@tool()
async def browser_refresh() -> str:
    """Reload the current webpage without navigating away."""
    p = await get_page()

    await p.reload(
        wait_until="domcontentloaded",
        timeout=30000,
    )

    return f"TITLE: {await _page_title(p)}\nURL: {p.url}"


# JavaScript that is NOT allowed inside browser_evaluate (read-only mode).
_DANGEROUS_EVAL = (
    " = ", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", ">>>=", "&=", "|=", "^=",
    "++", "--",
    "delete ",
    "location",
    "fetch(",
    "XMLHttpRequest",
    "open(",
    "close()",
    "document.write",
    "eval(",
    "setTimeout",
    "setInterval",
    "new Function",
    "localStorage",
    "sessionStorage",
    "document.cookie",
    "sendBeacon",
    "indexedDB",
    "crypto.",
    "Notification",
    "serviceWorker",
    "navigator.clipboard",
    "prompt(",
    "confirm(",
    "alert(",
    "import(",
    "require(",
    "process.",
    "globalThis",
    "window.close",
    "window.open",
    "history.pushState",
    "history.replaceState",
    "postMessage",
    "console.",
)


@tool()
async def browser_evaluate(script: str) -> str:
    """
    Execute carefully restricted, read-only JavaScript in the current page.

    Intended for inspecting page state and extracting structured information.
    Navigation, DOM mutation, network access, storage, timers and other
    side-effecting operations are blocked.
    """
    lowered = script.lower()
    for token in _DANGEROUS_EVAL:
        if token.lower() in lowered:
            raise ToolError(
                f"browser_evaluate rejected potentially unsafe script: "
                f"contains '{token}'. Keep it read-only."
            )

    p = await get_page()

    try:
        result = await p.evaluate(script)
    except Exception as exc:  # noqa: BLE001 - surface JS errors clearly
        raise ToolError(
            f"browser_evaluate failed: {type(exc).__name__}: "
            f"{str(exc).splitlines()[0]}"
        ) from exc

    try:
        import json as _json

        return _json.dumps(result, default=str)
    except Exception:  # noqa: BLE001 - non-JSON-serialisable result
        return str(result)


@tool()
async def browser_fill(selector: str, text: str) -> str:
    """Set an input's value reliably (focus, clear, then fill)."""
    p = await get_page()

    loc = p.locator(selector)
    count = await loc.count()

    if count == 0:
        raise ToolError(
            f'No element matched selector "{selector}" on {p.url}. '
            "Run browser_links (or browser_find) first."
        )

    target = loc.first
    await target.focus()
    await target.fill("")  # clear first
    await target.fill(text)

    return f"Filled: {selector}"


@tool()
async def browser_hover(selector: str) -> str:
    """Hover over menus, tooltips and interactive elements."""
    p = await get_page()

    loc = p.locator(selector)
    count = await loc.count()

    if count == 0:
        raise ToolError(
            f'No element matched selector "{selector}" on {p.url}. '
            "Run browser_links (or browser_find) first."
        )

    visible = loc.filter(visible=True)
    target = visible.first if await visible.count() else loc.first

    await target.hover(timeout=BROWSER_TIMEOUT_MS)

    return f"Hovered: {selector} ({count} match(es))"


@tool()
async def browser_wait_for_navigation(
    timeout: int = 30000,
) -> str:
    """Return the current page title and URL after navigation.

    Best used after browser_click or browser_fill + submit to read the
    destination page.  If called before a navigation-triggering action
    (e.g. concurrently with browser_click), it returns the current page
    immediately rather than waiting — retry with browser_current once the
    click has completed.
    """
    p = await get_page()

    return f"TITLE: {await _page_title(p)}\nURL: {p.url}"


@tool()
async def browser_history() -> str:
    """Inspect recent navigation history (length, current URL, referrer)."""
    p = await get_page()

    info = await p.evaluate(
        """() => ({
            length: window.history.length,
            current: window.location.href,
            referrer: document.referrer,
            origin: window.location.origin,
            pathname: window.location.pathname,
        })"""
    )

    return (
        f"History length: {info['length']}\n"
        f"Current URL: {info['current']}\n"
        f"Referrer: {info['referrer'] or '(none)'}\n"
        f"Origin: {info['origin']}\n"
        f"Path: {info['pathname']}"
    )


@tool()
async def browser_upload(
    selector: str,
    file_path: str,
) -> str:
    """
    Upload a user-authorised file through a webpage's file input.

    `file_path` is a path on the MCP server host (e.g. /tmp/opencode/file.pdf).
    """
    p = await get_page()

    loc = p.locator(selector)
    count = await loc.count()

    if count == 0:
        raise ToolError(
            f'No file input matched selector "{selector}" on {p.url}. '
            "Run browser_links (or browser_find) first."
        )

    await loc.first.set_input_files(file_path)

    return f"Uploaded: {file_path} into {selector}"


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------

def build_app():
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware)
    return app


def _port_is_free(host: str, port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind((host, port))
        return True
    except OSError:
        return False


def _is_loopback(host: str) -> bool:
    return host.strip().lower() in ("127.0.0.1", "localhost", "::1", "[::1]")


def _select_port(host: str) -> int:
    for port in PORT_CANDIDATES:
        if _port_is_free(host, port):
            return port
    tried = ", ".join(str(p) for p in PORT_CANDIDATES)
    logger.error("No configured port is free on %s (tried: %s)", host, tried)
    raise SystemExit(2)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("MCP_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not BROWSER_MCP_TOKEN and not _is_loopback(HOST):
        logger.error("Refusing to bind browser MCP to %s without BROWSER_MCP_TOKEN", HOST)
        raise SystemExit(2)
    selected_port = _select_port(HOST)
    mcp.settings.port = selected_port
    logger.info("prism-browser MCP on http://%s:%s/mcp", HOST, selected_port)
    logger.info("CDP backend: %s", CDP_URL or "local chromium (headless=%s)", BROWSER_HEADLESS)
    logger.info("Auth: %s", "bearer token" if BROWSER_MCP_TOKEN else "OPEN (no token set)")
    uvicorn.run(
        build_app(),
        host=HOST,
        port=selected_port,
        log_level=os.getenv("MCP_LOG_LEVEL", "info").lower(),
        proxy_headers=True,
    )


if __name__ == "__main__":
    main()
