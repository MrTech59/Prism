"""Token-gated reverse proxy for the Android emulator's noVNC endpoint.

The emulator's websockify/noVNC server lives on the docker host at
http://192.168.3.137:6080. Prism proxies it under /mcp/agent-view/android/
so the agent-view iframe stays same-origin (HTTPS, no mixed content) and
so access can be gated by a random token that only admin clients receive
via /mcp/agent-view/android-url.
"""

import secrets

from ..settings_store import get_app_setting, set_app_setting

UPSTREAM_HTTP = "http://192.168.3.137:6080"
UPSTREAM_WS = "ws://192.168.3.137:6080"
_TOKEN_KEY = "android_view_token"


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
