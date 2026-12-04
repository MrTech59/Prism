from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import current_user, require_auth, scope_clause
from ..db import get_db

router = APIRouter(prefix="/conversations", tags=["conversations"], dependencies=[Depends(require_auth)])


def _scoped(user: dict) -> tuple[str, list]:
    frag, params = scope_clause(user, "user_id")
    return ("WHERE " + frag) if frag else "", params


class ConversationOut(BaseModel):
    id: int
    title: str
    created_at: str
    updated_at: str
    project_id: int | None = None


class ConversationUpdate(BaseModel):
    title: str


@router.get("", response_model=list[ConversationOut])
def list_conversations(limit: int = 50, offset: int = 0, user: dict = Depends(current_user)):
    where, params = _scoped(user)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT id, title, created_at, updated_at, project_id FROM conversations {where} "
            "ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


@router.post("", response_model=ConversationOut, status_code=201)
def create_conversation(user: dict = Depends(current_user)):
    uid = None if user.get("role") == "admin" else user["id"]
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO conversations (title, user_id) VALUES ('New chat', ?)", (uid,))
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id FROM conversations WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    return dict(row)


def _get_owned(conversation_id: int, user: dict):
    frag, params = scope_clause(user, "user_id")
    clauses = [c for c in (frag, "id = ?") if c]
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id, user_id "
            f"FROM conversations WHERE {' AND '.join(clauses)}",
            (*params, conversation_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return dict(row)


@router.get("/{conversation_id}", response_model=ConversationOut)
def get_conversation(conversation_id: int, user: dict = Depends(current_user)):
    return _get_owned(conversation_id, user)


@router.patch("/{conversation_id}", response_model=ConversationOut)
def rename_conversation(conversation_id: int, body: ConversationUpdate, user: dict = Depends(current_user)):
    _get_owned(conversation_id, user)
    with get_db() as conn:
        conn.execute(
            "UPDATE conversations SET title = ? WHERE id = ?", (body.title, conversation_id)
        )
    return _get_owned(conversation_id, user)


@router.delete("/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: int, user: dict = Depends(current_user)):
    _get_owned(conversation_id, user)
    with get_db() as conn:
        conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
