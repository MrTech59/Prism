"""Control the Android emulator running in the prism-android container
on the remote docker host, via adb.

The container exposes the emulator over adb inside itself; we reach it
with `docker exec prism-android adb ...` over the same SSH hop used by
code execution. Admin-only — the tools are only offered to admin users
in chat.py.
"""

import asyncio
import base64
import io
import re
import shlex
import uuid
from pathlib import Path

from PIL import Image

from ..config import get_settings
from ..db import get_db
from ..security import validate_ssh_host
from ..settings_store import get_app_setting
from . import coder

CONTAINER = "prism-android"
ADB_TIMEOUT = 30
SCREEN_TIMEOUT = 60
MAX_OUTPUT = 8000
SCREEN_W, SCREEN_H = 1080, 2400

# apk/install paths must live under the same roots the coding agent uses
ALLOWED_PREFIXES = coder.ALLOWED_PREFIXES


def _host() -> str:
    return get_app_setting("code_exec_host") or get_settings().code_exec_host


async def _ssh(remote: str, timeout: int = ADB_TIMEOUT) -> tuple[int, str]:
    try:
        host = validate_ssh_host(_host())
        if not host:
            return -1, "code_exec_host is not configured"
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=accept-new",
            host, remote,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            return -1, f"adb command timed out after {timeout}s"
        return proc.returncode or 0, out.decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return -1, f"ssh error: {exc}"


def _adb(*args: str) -> str:
    return "docker exec " + CONTAINER + " adb " + " ".join(shlex.quote(a) for a in args)


async def status() -> str:
    code, out = await _ssh(
        f"docker ps --filter name=^{CONTAINER}$ --format '{{{{.Status}}}}'; "
        + _adb("devices")
        + "; " + _adb("shell", "getprop", "sys.boot_completed")
        + "; " + _adb("shell", "getprop", "ro.product.model")
        + "; " + _adb("shell", "getprop", "ro.build.version.release")
    )
    return out.strip()[:MAX_OUTPUT] or "(no output)"


async def shell(command: str) -> str:
    command = (command or "").strip()
    if not command:
        return "empty command"
    code, out = await _ssh(_adb("shell", command), timeout=60)
    text = out.strip()[:MAX_OUTPUT]
    return f"exit {code}\n{text}" if code else text or "(no output)"


async def tap(x: int, y: int) -> str:
    return await _input(f"input tap {int(x)} {int(y)}")


async def swipe(x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> str:
    return await _input(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(duration_ms)}")


async def _input(cmd: str) -> str:
    code, out = await _ssh(_adb("shell", cmd))
    text = out.strip()
    return text or ("ok" if code == 0 else f"exit {code}: {text}")


# `input text` is fragile through three shell layers — restrict to a safe
# charset and encode spaces the way `input` expects.
# Quotes are excluded too: the command is re-parsed by the device shell.
_SAFE_TEXT = re.compile(r"[^A-Za-z0-9 .,!?/ @#%+=\-]")


async def input_text(text: str) -> str:
    cleaned = _SAFE_TEXT.sub("", text or "")[:500]
    if not cleaned:
        return "nothing typeable in that text"
    escaped = cleaned.replace(" ", "%s")
    code, out = await _ssh(_adb("shell", f"input text {shlex.quote(escaped)}"))
    text_out = out.strip()
    return text_out or ("ok" if code == 0 else f"exit {code}: {text_out}")


_KEY_ALIASES = {
    "back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "recents": "KEYCODE_APP_SWITCH",
    "menu": "KEYCODE_MENU", "search": "KEYCODE_SEARCH", "enter": "KEYCODE_ENTER",
    "del": "KEYCODE_DEL", "delete": "KEYCODE_FORWARD_DEL", "tab": "KEYCODE_TAB",
    "space": "KEYCODE_SPACE", "esc": "KEYCODE_ESCAPE", "escape": "KEYCODE_ESCAPE",
    "up": "KEYCODE_DPAD_UP", "down": "KEYCODE_DPAD_DOWN",
    "left": "KEYCODE_DPAD_LEFT", "right": "KEYCODE_DPAD_RIGHT",
    "center": "KEYCODE_DPAD_CENTER", "volume_up": "KEYCODE_VOLUME_UP",
    "volume_down": "KEYCODE_VOLUME_DOWN", "power": "KEYCODE_POWER",
    "camera": "KEYCODE_CAMERA", "call": "KEYCODE_CALL", "endcall": "KEYCODE_ENDCALL",
}


async def key(keycode: str) -> str:
    k = (keycode or "").strip()
    if not k:
        return "empty key"
    low = k.lower()
    if low in _KEY_ALIASES:
        k = _KEY_ALIASES[low]
    elif not k.upper().startswith("KEYCODE_") and not k.isdigit():
        k = "KEYCODE_" + k.upper()
    if not re.fullmatch(r"(?:KEYCODE_[A-Z0-9_]+|[0-9]+)", k):
        return "invalid keycode"
    return await _input(f"input keyevent {k}")


async def launch(package: str) -> str:
    pkg = (package or "").strip()
    if not re.match(r"^[A-Za-z0-9_.]+$", pkg):
        return "invalid package name"
    return await _input(f"monkey -p {pkg} -c android.intent.category.LAUNCHER 1")


async def screenshot_png() -> bytes | str:
    """Return raw PNG bytes from the emulator screen, or an error string."""
    remote = f"docker exec {CONTAINER} adb exec-out screencap -p | base64 -w0"
    code, out = await _ssh(remote, timeout=SCREEN_TIMEOUT)
    if code != 0:
        return f"screenshot failed: {out.strip()[:500]}"
    try:
        png = base64.b64decode(out.strip())
    except Exception:  # noqa: BLE001
        return "screenshot failed: bad base64 from device"
    if not png.startswith(b"\x89PNG"):
        return "screenshot failed: device did not return a PNG"
    return png


async def screenshot_jpeg() -> bytes | str:
    """JPEG frame for the live 'fill' viewer (~1 fps polling)."""
    png = await screenshot_png()
    if isinstance(png, str):
        return png
    try:
        img = Image.open(io.BytesIO(png)).convert("RGB")
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=70)
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        return f"screenshot encode failed: {exc}"


async def screenshot(user_id: int | None = None) -> str:
    """Capture the emulator screen, store it as an attachment, return URL."""
    png = await screenshot_png()
    if isinstance(png, str):
        return png

    stored = f"{uuid.uuid4().hex}.png"
    upload_dir = Path(get_settings().upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    (upload_dir / stored).write_bytes(png)
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO attachments (filename, stored_name, mime, size, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            ("android-screen.png", stored, "image/png", len(png), user_id),
        )
        att_id = cur.lastrowid
    return f"Screenshot saved: /uploads/{att_id}/file ({len(png)} bytes)"


def _apk_host_path(path: str) -> str:
    path = (path or "").strip()
    if not path.startswith("/") or ".." in path.split("/"):
        raise ValueError("apk_path must be an absolute path without '..'")
    for prefix in ALLOWED_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return path
    raise ValueError(
        "apk_path must be under " + ", ".join(ALLOWED_PREFIXES)
    )


async def install(apk_path: str) -> str:
    host_path = _apk_host_path(apk_path)
    remote = (
        f"docker cp {shlex.quote(host_path)} {CONTAINER}:/tmp/prism-app.apk "
        f"&& docker exec {CONTAINER} adb install -r /tmp/prism-app.apk"
    )
    code, out = await _ssh(remote, timeout=120)
    text = out.strip()[:MAX_OUTPUT]
    return text or ("ok" if code == 0 else f"exit {code}")


TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "android_status",
            "description": (
                "Check the Android emulator status: whether the container is "
                "running, adb device state, boot completion, model, and "
                "Android version. Call this first before other android tools."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_shell",
            "description": (
                "Run a shell command inside the Android emulator via adb "
                "(e.g. 'pm list packages', 'dumpsys battery', 'settings get "
                "system screen_brightness'). Output capped at 8000 chars."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run on the device"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_tap",
            "description": "Tap at screen coordinates (x, y in pixels).",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_swipe",
            "description": "Swipe from (x1,y1) to (x2,y2) over duration_ms milliseconds.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x1": {"type": "integer"}, "y1": {"type": "integer"},
                    "x2": {"type": "integer"}, "y2": {"type": "integer"},
                    "duration_ms": {"type": "integer", "description": "Swipe duration, default 300"},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_input",
            "description": "Type text into the currently focused field on the emulator.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_key",
            "description": (
                "Press a key: a KEYCODE_* name, a number, or an alias "
                "(back, home, recents, enter, del, tab, up/down/left/right, "
                "power, volume_up, volume_down)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keycode": {"type": "string"},
                },
                "required": ["keycode"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_launch",
            "description": "Launch an app by package name (e.g. 'com.android.settings').",
            "parameters": {
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                },
                "required": ["package"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_screenshot",
            "description": (
                "Capture the emulator screen and save it as an attachment. "
                "Returns a /uploads/ URL the user can open. Use after taps "
                "or launches to verify what is on screen."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "android_install",
            "description": (
                "Install an APK on the emulator. apk_path must be an absolute "
                "path on the docker host under /opt/prism-coder, "
                "/opt/prism-workspace, or /opt/prism-audit (e.g. an APK built "
                "by the coding agent)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "apk_path": {"type": "string"},
                },
                "required": ["apk_path"],
            },
        },
    },
]
