import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user, require_auth
from ..services import scheduler

router = APIRouter(prefix="/schedule", tags=["schedule"], dependencies=[Depends(require_auth)])

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _uid(user: dict) -> int | None:
    return None if user.get("role") == "admin" else user["id"]


class ScheduleIn(BaseModel):
    prompt: str = Field(min_length=1, max_length=2000)
    schedule_type: str  # "daily" | "interval"
    schedule_value: str  # "HH:MM" for daily, minutes for interval
    enabled: bool = True


def _validate(body: ScheduleIn) -> None:
    if body.schedule_type not in scheduler.VALID_TYPES:
        raise HTTPException(status_code=400, detail="schedule_type must be 'daily' or 'interval'")
    if body.schedule_type == "daily":
        if not _TIME_RE.match(body.schedule_value):
            raise HTTPException(status_code=400, detail="daily schedule_value must be HH:MM (24h)")
    else:
        try:
            mins = int(body.schedule_value)
        except ValueError:
            mins = 0
        if not 1 <= mins <= 10080:  # 1 min .. 1 week
            raise HTTPException(status_code=400, detail="interval must be 1-10080 minutes")


@router.get("")
def list_schedule(user: dict = Depends(current_user)):
    return {"tasks": scheduler.list_tasks(_uid(user))}


@router.post("")
def create_schedule(body: ScheduleIn, user: dict = Depends(current_user)):
    _validate(body)
    task_id = scheduler.create_task(
        body.prompt, body.schedule_type, body.schedule_value, _uid(user))
    if not body.enabled:
        scheduler.update_task(task_id, {"enabled": 0}, _uid(user))
    return {"ok": True, "id": task_id}


class SchedulePatch(BaseModel):
    prompt: str | None = Field(default=None, max_length=2000)
    schedule_type: str | None = None
    schedule_value: str | None = None
    enabled: bool | None = None


@router.patch("/{task_id}")
def patch_schedule(task_id: int, body: SchedulePatch, user: dict = Depends(current_user)):
    uid = _uid(user)
    fields = body.model_dump(exclude_none=True)
    if "enabled" in fields:
        fields["enabled"] = int(fields["enabled"])
    if "schedule_type" in fields or "schedule_value" in fields:
        st = fields.get("schedule_type") or _existing_type(task_id, uid)
        sv = fields.get("schedule_value") or _existing_value(task_id, uid)
        if st is None:
            raise HTTPException(status_code=404, detail="Task not found")
        _validate(ScheduleIn(prompt="x", schedule_type=st, schedule_value=sv))
    if "prompt" in fields:
        fields["prompt"] = fields["prompt"].strip()
        if not fields["prompt"]:
            raise HTTPException(status_code=400, detail="prompt cannot be empty")
        if len(fields["prompt"]) > 2000:
            raise HTTPException(status_code=400, detail="prompt is too long")
    if not scheduler.update_task(task_id, fields, uid):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ok": True}


def _existing_type(task_id: int, uid: int | None) -> str | None:
    task = next((t for t in scheduler.list_tasks(uid) if t["id"] == task_id), None)
    return task["schedule_type"] if task else None


def _existing_value(task_id: int, uid: int | None) -> str | None:
    task = next((t for t in scheduler.list_tasks(uid) if t["id"] == task_id), None)
    return task["schedule_value"] if task else None


@router.delete("/{task_id}")
def remove_schedule(task_id: int, user: dict = Depends(current_user)):
    if not scheduler.delete_task(task_id, _uid(user)):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"ok": True}
