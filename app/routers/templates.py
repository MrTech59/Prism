"""Prompt templates (personas) — reusable system prompts assignable per conversation."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user, require_auth
from ..db import get_db

router = APIRouter(prefix="/templates", tags=["templates"], dependencies=[Depends(require_auth)])


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    system_prompt: str = Field(min_length=1, max_length=8000)


class TemplateOut(BaseModel):
    id: int
    name: str
    system_prompt: str
    global_: bool = False


def _row_to_out(r) -> dict:
    return {
        "id": r["id"],
        "name": r["name"],
        "system_prompt": r["system_prompt"],
        "global_": r["user_id"] is None,
    }


@router.get("")
def list_templates(user: dict = Depends(current_user)):
    uid = user.get("id")
    with get_db() as conn:
        if user.get("role") == "admin":
            rows = conn.execute(
                "SELECT * FROM prompt_templates ORDER BY user_id IS NOT NULL, name"
            ).fetchall()
        elif uid is None:
            rows = conn.execute(
                "SELECT * FROM prompt_templates WHERE user_id IS NULL ORDER BY name"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM prompt_templates WHERE user_id IS NULL OR user_id = ? ORDER BY name",
                (uid,),
            ).fetchall()
    return {"templates": [_row_to_out(r) for r in rows]}


@router.post("", status_code=201)
def create_template(body: TemplateIn, user: dict = Depends(current_user)):
    name = body.name.strip()
    system_prompt = body.system_prompt.strip()
    if not name or not system_prompt:
        raise HTTPException(status_code=400, detail="Name and system prompt are required")
    # admin-created templates are global (visible to everyone); users get private ones
    uid = None if user.get("role") == "admin" else user.get("id")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO prompt_templates (user_id, name, system_prompt) VALUES (?, ?, ?)",
            (uid, name, system_prompt),
        )
        tid = cur.lastrowid
        row = conn.execute("SELECT * FROM prompt_templates WHERE id = ?", (tid,)).fetchone()
    return _row_to_out(row)


def _can_modify(row, user: dict) -> bool:
    if user.get("role") == "admin":
        return True
    return row["user_id"] is not None and row["user_id"] == user.get("id")


@router.delete("/{template_id}")
def delete_template(template_id: int, user: dict = Depends(current_user)):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM prompt_templates WHERE id = ?", (template_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Template not found")
        if not _can_modify(row, user):
            raise HTTPException(status_code=403, detail="Only the owner can delete this template")
        conn.execute("DELETE FROM prompt_templates WHERE id = ?", (template_id,))
        conn.execute("UPDATE conversations SET template_id = NULL WHERE template_id = ?", (template_id,))
    return {"ok": True}
