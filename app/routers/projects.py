from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import require_auth
from ..db import get_db

router = APIRouter(prefix="/projects", tags=["projects"], dependencies=[Depends(require_auth)])


@router.get("")
def list_projects():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT p.id, p.name, p.created_at, "
            "(SELECT COUNT(*) FROM conversations c WHERE c.project_id = p.id) AS conversation_count "
            "FROM projects p ORDER BY p.name"
        ).fetchall()
    return {"projects": [dict(r) for r in rows]}


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@router.post("")
def create_project(body: ProjectIn):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name required")
    with get_db() as conn:
        cur = conn.execute("INSERT INTO projects (name) VALUES (?)", (name,))
        return {"ok": True, "id": cur.lastrowid}


@router.delete("/{project_id}")
def delete_project(project_id: int):
    with get_db() as conn:
        conn.execute("UPDATE conversations SET project_id = NULL WHERE project_id = ?", (project_id,))
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Project not found")
    return {"ok": True}


class AssignIn(BaseModel):
    conversation_id: int
    project_id: int | None = None


@router.post("/assign")
def assign_conversation(body: AssignIn):
    with get_db() as conn:
        if body.project_id is not None:
            exists = conn.execute("SELECT 1 FROM projects WHERE id = ?", (body.project_id,)).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="Project not found")
        cur = conn.execute(
            "UPDATE conversations SET project_id = ? WHERE id = ?",
            (body.project_id, body.conversation_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Conversation not found")
    return {"ok": True}
