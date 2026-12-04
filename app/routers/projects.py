from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user, require_auth, scope_clause
from ..db import get_db

router = APIRouter(prefix="/projects", tags=["projects"], dependencies=[Depends(require_auth)])


def _uid(user: dict) -> int | None:
    return None if user.get("role") == "admin" else user["id"]


def _frag(user: dict, column: str = "user_id") -> tuple[str, list]:
    frag, params = scope_clause(user, column)
    return frag, params


@router.get("")
def list_projects(user: dict = Depends(current_user)):
    if user.get("role") == "admin":
        frag, params = "", []
    else:
        frag, params = "p.user_id = ? OR p.is_shared = 1", [user["id"]]
    where = f"WHERE {frag}" if frag else ""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT p.id, p.name, p.created_at, p.is_shared, p.user_id, "
            "(SELECT COUNT(*) FROM conversations c WHERE c.project_id = p.id) AS conversation_count "
            f"FROM projects p {where} ORDER BY p.name",
            params,
        ).fetchall()
    return {"projects": [dict(r) for r in rows]}


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@router.post("")
def create_project(body: ProjectIn, user: dict = Depends(current_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Name required")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO projects (name, user_id) VALUES (?, ?)", (name, _uid(user)))
        return {"ok": True, "id": cur.lastrowid}


def _owned_project(project_id: int, user: dict):
    """Owner-only lookup — shared projects are still owned by one user."""
    frag, params = _frag(user, "user_id")
    clauses = [c for c in (frag, "id = ?") if c]
    with get_db() as conn:
        row = conn.execute(
            f"SELECT id, user_id FROM projects WHERE {' AND '.join(clauses)}",
            (*params, project_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Project not found")
    return dict(row)


class ProjectPatch(BaseModel):
    is_shared: bool


@router.patch("/{project_id}")
def patch_project(project_id: int, body: ProjectPatch, user: dict = Depends(current_user)):
    row = _owned_project(project_id, user)
    if user.get("role") != "admin" and row.get("user_id") != user.get("id"):
        raise HTTPException(status_code=403, detail="Only the owner can change sharing")
    with get_db() as conn:
        conn.execute(
            "UPDATE projects SET is_shared = ? WHERE id = ?",
            (1 if body.is_shared else 0, project_id),
        )
    return {"ok": True}


@router.delete("/{project_id}")
def delete_project(project_id: int, user: dict = Depends(current_user)):
    _owned_project(project_id, user)
    with get_db() as conn:
        conn.execute("UPDATE conversations SET project_id = NULL WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    return {"ok": True}


class AssignIn(BaseModel):
    conversation_id: int
    project_id: int | None = None


@router.post("/assign")
def assign_conversation(body: AssignIn, user: dict = Depends(current_user)):
    uid = _uid(user)
    with get_db() as conn:
        # caller must own the conversation
        cfrag, cparams = _frag(user, "user_id")
        cclauses = [c for c in (cfrag, "id = ?") if c]
        conv = conn.execute(
            f"SELECT id FROM conversations WHERE {' AND '.join(cclauses)}",
            (*cparams, body.conversation_id),
        ).fetchone()
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if body.project_id is not None:
            if user.get("role") == "admin":
                pfrag, pparams = "", []
            else:
                pfrag, pparams = "user_id = ? OR is_shared = 1", [user["id"]]
            pclauses = [c for c in (pfrag, "id = ?") if c]
            proj = conn.execute(
                f"SELECT 1 FROM projects WHERE {' AND '.join(pclauses)}",
                (*pparams, body.project_id),
            ).fetchone()
            if not proj:
                raise HTTPException(status_code=404, detail="Project not found")
        conn.execute(
            "UPDATE conversations SET project_id = ? WHERE id = ?",
            (body.project_id, body.conversation_id),
        )
    return {"ok": True}
