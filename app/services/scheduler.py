"""Scheduled agent tasks: run a prompt on a daily time or every N
minutes, deliver the result to Telegram.

Times are interpreted in the server's local timezone.
"""

import asyncio
import logging
from datetime import datetime, timedelta

from ..db import get_db
from . import headless, telegram

log = logging.getLogger(__name__)

VALID_TYPES = {"daily", "interval"}


# ---------- CRUD ----------


def list_tasks() -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_tasks ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


def create_task(prompt: str, schedule_type: str, schedule_value: str) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO scheduled_tasks (prompt, schedule_type, schedule_value) VALUES (?, ?, ?)",
            (prompt, schedule_type, schedule_value),
        )
        return cur.lastrowid


def update_task(task_id: int, fields: dict) -> bool:
    allowed = {"prompt", "schedule_type", "schedule_value", "enabled"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return False
    sql = ", ".join(f"{k} = ?" for k in sets)
    with get_db() as conn:
        cur = conn.execute(
            f"UPDATE scheduled_tasks SET {sql} WHERE id = ?",
            (*sets.values(), task_id),
        )
        return cur.rowcount > 0


def delete_task(task_id: int) -> bool:
    with get_db() as conn:
        cur = conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0


def list_text() -> str:
    tasks = list_tasks()
    if not tasks:
        return "No scheduled tasks. Add one in Settings → General."
    lines = ["⏰ Scheduled tasks:"]
    for t in tasks:
        sched = t["schedule_value"] if t["schedule_type"] == "daily" else f"every {t['schedule_value']}m"
        state = "on" if t["enabled"] else "off"
        lines.append(f"#{t['id']} [{state}] {sched} — {t['prompt'][:60]}")
    return "\n".join(lines)


# ---------- runner ----------


def _due(task: dict, now: datetime) -> bool:
    last_raw = task.get("last_run")
    if task["schedule_type"] == "daily":
        if now.strftime("%H:%M") != task["schedule_value"]:
            return False
        return not last_raw or not last_raw.startswith(now.strftime("%Y-%m-%d"))
    try:
        mins = int(task["schedule_value"])
    except (TypeError, ValueError):
        return False
    if not last_raw:
        return True  # never run — fire on first check
    try:
        last = datetime.fromisoformat(last_raw)
    except ValueError:
        return True
    return now - last >= timedelta(minutes=mins)


async def _run_task(task: dict) -> None:
    prompt = task["prompt"]
    title = f"⏰ {prompt[:50]}"
    try:
        _conv_id, result = await headless.run_prompt(prompt, title=title)
        snippet = (result or "(empty response)")[:3500]
        await telegram.send_message(f"⏰ Scheduled task\n\n{prompt[:100]}\n\n{snippet}")
    except Exception as exc:  # noqa: BLE001
        log.warning("scheduled task %s failed: %r", task["id"], exc)
        await telegram.send_message(f"⚠️ Scheduled task failed\n\n{prompt[:100]}\n\n{exc}")


async def _check_due() -> None:
    now = datetime.now()
    with get_db() as conn:
        tasks = [dict(r) for r in conn.execute(
            "SELECT * FROM scheduled_tasks WHERE enabled = 1"
        ).fetchall()]
    for task in tasks:
        if not _due(task, now):
            continue
        with get_db() as conn:
            conn.execute(
                "UPDATE scheduled_tasks SET last_run = ? WHERE id = ?",
                (now.isoformat(), task["id"]),
            )
        await _run_task(task)


async def _runner() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await _check_due()
        except Exception as exc:  # noqa: BLE001
            log.warning("scheduler check failed: %r", exc)


def start() -> asyncio.Task:
    return asyncio.create_task(_runner())
