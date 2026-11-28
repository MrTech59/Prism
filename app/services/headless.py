"""Run a chat prompt headlessly (no SSE client attached).

Used by the Telegram bot and the scheduler: creates a conversation,
saves the user message, consumes the normal streaming pipeline
(including MCP tool calls), and returns the final text.
"""

import json
import logging

from ..db import get_db
from ..routers.chat import ChatRequest, _resolve_conversation, _save_message, _stream_reply

log = logging.getLogger(__name__)

running = 0  # in-flight headless runs (for /status)


async def run_prompt(text: str, title: str | None = None) -> tuple[int, str]:
    """Run `text` as a user message with full tool support.

    Returns (conversation_id, final_reply_text). Notifications are
    suppressed inside the stream — callers deliver the result
    themselves (Telegram reply / scheduled-task message).
    """
    global running
    running += 1
    try:
        conv_id = _resolve_conversation(None)
        if title:
            with get_db() as conn:
                conn.execute(
                    "UPDATE conversations SET title = ? WHERE id = ?",
                    (title, conv_id),
                )
        _save_message(conv_id, "user", text)
        req = ChatRequest(message=text, stream=True, telegram_notify=False)
        full = ""
        error = None
        async for chunk in _stream_reply(req, conv_id):
            for line in chunk.splitlines():
                if not line.startswith("data:"):
                    continue
                try:
                    data = json.loads(line[5:].strip())
                except Exception:  # noqa: BLE001
                    continue
                if data.get("delta"):
                    full += data["delta"]
                elif data.get("error"):
                    error = data["error"]
        if error and not full:
            full = f"Error: {error}"
        return conv_id, full.strip()
    finally:
        running -= 1
