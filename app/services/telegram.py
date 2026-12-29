"""Telegram notifications via the Bot API.

Configured through env vars: TELEGRAM_ENABLED, TELEGRAM_BOT_TOKEN,
TELEGRAM_CHAT_ID. Used to ping the user when an agent task finishes
or fails so they don't have to watch the dashboard.
"""

import logging

import httpx

from ..config import get_settings
from ..security import redact_text

log = logging.getLogger(__name__)


def _clean(text: str) -> str:
    return redact_text(str(text), [get_settings().telegram_bot_token])


async def api_call(method: str, **params):
    """Raw Bot API call. Returns parsed JSON or None on failure."""
    s = get_settings()
    if not s.telegram_bot_token:
        return None
    url = f"https://api.telegram.org/bot{s.telegram_bot_token}/{method}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json=params)
        if resp.status_code != 200:
            log.warning("telegram %s failed: %s %s", method, resp.status_code, _clean(resp.text[:200]))
            return None
        return resp.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram %s failed: %s", method, _clean(repr(exc)))
        return None


async def send_chat_action(action: str = "typing") -> None:
    s = get_settings()
    if s.telegram_chat_id:
        await api_call("sendChatAction", chat_id=s.telegram_chat_id, action=action)


async def send_message(text: str) -> bool:
    """Send a Telegram message. Returns False (silently) when disabled
    or on any failure — notifications must never break chat."""
    s = get_settings()
    if not (s.telegram_enabled and s.telegram_bot_token and s.telegram_chat_id):
        return False
    url = f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, json={
                "chat_id": s.telegram_chat_id,
                "text": text[:4000],
                "disable_web_page_preview": True,
            })
        if resp.status_code != 200:
            log.warning("telegram send failed: %s %s", resp.status_code, _clean(resp.text[:200]))
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram send failed: %s", _clean(repr(exc)))
        return False
