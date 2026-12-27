"""Telegram bot: long-polls getUpdates and answers commands from the
configured chat. Commands:

  /help, /start   — command list
  /status         — what the agent/browser is doing right now
  /tasks          — list scheduled tasks
  /ask <prompt>   — run a prompt (any plain text works too)
"""

import asyncio
import logging

import httpx

from ..config import get_settings
from ..security import redact_text
from . import agent_view, headless, scheduler, telegram

log = logging.getLogger(__name__)


def _clean(text: str) -> str:
    return redact_text(str(text), [get_settings().telegram_bot_token])

_offset: int | None = None
HELP = (
    "Prism bot commands:\n"
    "/status — what the agent is doing\n"
    "/tasks — scheduled tasks\n"
    "/ask <prompt> — run a task (or just type it)"
)


async def _status_text() -> str:
    parts = [f"Headless tasks running: {headless.running}"]
    parts.append(f"Human control: {'ON' if agent_view.intervention_active() else 'off'}")
    tid = agent_view.current_target_id()
    if tid:
        try:
            targets = await asyncio.to_thread(agent_view._targets)
            t = next((t for t in targets if t.get("id") == tid), None)
            parts.append(f"Browser: {(t or {}).get('url', '?')[:120]}")
        except Exception:  # noqa: BLE001
            parts.append("Browser: unknown")
    else:
        parts.append("Browser: idle")
    return "📊 Status\n\n" + "\n".join(parts)


async def _run_and_reply(prompt: str) -> None:
    await telegram.send_chat_action("typing")
    stop = asyncio.Event()

    async def _typing():
        while not stop.is_set():
            await telegram.send_chat_action("typing")
            await asyncio.sleep(4)

    typer = asyncio.create_task(_typing())
    try:
        _conv_id, result = await headless.run_prompt(prompt)
    except Exception as exc:  # noqa: BLE001
        result = f"⚠️ Failed: {exc}"
    finally:
        stop.set()
        typer.cancel()
    await telegram.send_message((result or "(empty response)")[:3800])


async def _handle(text: str) -> None:
    stripped = text.strip()
    low = stripped.lower()
    if low in ("/start", "/help"):
        await telegram.send_message(HELP)
    elif low == "/status":
        await telegram.send_message(await _status_text())
    elif low == "/tasks":
        await telegram.send_message(scheduler.list_text())
    elif low.startswith("/ask"):
        prompt = stripped[4:].strip()
        await _run_and_reply(prompt) if prompt else await telegram.send_message("Usage: /ask <prompt>")
    elif stripped.startswith("/"):
        await telegram.send_message("Unknown command — try /help")
    else:
        await _run_and_reply(stripped)


async def _poll_loop() -> None:
    global _offset
    s = get_settings()
    if not (s.telegram_enabled and s.telegram_bot_token):
        log.info("telegram bot disabled (TELEGRAM_ENABLED/BOT_TOKEN not set)")
        return
    base = f"https://api.telegram.org/bot{s.telegram_bot_token}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(f"{base}/getUpdates", params={"offset": -1, "limit": 1})
            result = r.json().get("result") or []
            _offset = (result[-1]["update_id"] + 1) if result else 0
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram bot init failed: %s", _clean(repr(exc)))
        _offset = 0
    log.info("telegram bot polling started (chat %s)", s.telegram_chat_id)
    while True:
        try:
            params = {"timeout": 25, "allowed_updates": '["message"]'}
            if _offset:
                params["offset"] = _offset
            async with httpx.AsyncClient(timeout=40) as client:
                r = await client.get(f"{base}/getUpdates", params=params)
            data = r.json()
            if not data.get("ok"):
                log.warning("getUpdates not ok: %s", _clean(str(data)[:200]))
                await asyncio.sleep(5)
                continue
            for upd in data.get("result") or []:
                _offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                if str(chat.get("id")) != str(s.telegram_chat_id):
                    continue
                text = (msg.get("text") or "").strip()
                if text:
                    await _handle(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("telegram poll error: %s", _clean(repr(exc)))
            await asyncio.sleep(5)


def start() -> asyncio.Task:
    return asyncio.create_task(_poll_loop())
