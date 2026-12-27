"""Token-gated reverse proxy for the Android emulator's noVNC endpoint.

The emulator's websockify/noVNC server lives on the docker host (configured
with the android_view_url app setting or ANDROID_VIEW_URL, defaulting to
http://127.0.0.1:6080). Prism proxies it under /mcp/agent-view/android/ so
the agent-view iframe stays same-origin (HTTPS, no mixed content) and so
access can be gated by a random token that only admin clients receive
via /mcp/agent-view/android-url.
"""

import secrets

from ..config import get_settings
from ..settings_store import get_app_setting, set_app_setting

_TOKEN_KEY = "android_view_token"


def upstream_http() -> str:
    configured = get_app_setting("android_view_url") or get_settings().android_view_url
    return (configured or "http://127.0.0.1:6080").rstrip("/")


def upstream_ws() -> str:
    base = upstream_http()
    return ("wss://" if base.startswith("https://") else "ws://") + base.split("://", 1)[1]


def proxy_token() -> str:
    """Return the shared proxy token, creating it on first use."""
    token = get_app_setting(_TOKEN_KEY)
    if not token:
        token = secrets.token_urlsafe(24)
        set_app_setting(_TOKEN_KEY, token)
    return token


def valid_token(token: str) -> bool:
    expected = get_app_setting(_TOKEN_KEY)
    return bool(expected) and secrets.compare_digest(token, expected)
