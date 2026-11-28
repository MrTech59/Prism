"""Telegram notifications via the Bot API.

Configured through env vars: TELEGRAM_ENABLED, TELEGRAM_BOT_TOKEN,
TELEGRAM_CHAT_ID. Used to ping the user when an agent task finishes
or fails so they don't have to watch the dashboard.
"""

import logging

import httpx

from ..config import get_settings

log = logging.getLogger(__name__)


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
            log.warning("telegram send failed: %s %s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram send failed: %r", exc)
        return False
