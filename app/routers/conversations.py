from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_auth
from ..db import get_db

router = APIRouter(prefix="/conversations", tags=["conversations"], dependencies=[Depends(require_auth)])


class ConversationOut(BaseModel):
    id: int
    title: str
    created_at: str
    updated_at: str
    project_id: int | None = None


class ConversationUpdate(BaseModel):
    title: str


@router.get("", response_model=list[ConversationOut])
def list_conversations(limit: int = 50, offset: int = 0):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id FROM conversations "
            "ORDER BY updated_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


@router.post("", response_model=ConversationOut, status_code=201)
def create_conversation():
    with get_db() as conn:
        cur = conn.execute("INSERT INTO conversations (title) VALUES ('New chat')")
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id FROM conversations WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    return dict(row)


@router.get("/{conversation_id}", response_model=ConversationOut)
def get_conversation(conversation_id: int):
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return dict(row)


@router.patch("/{conversation_id}", response_model=ConversationOut)
def rename_conversation(conversation_id: int, body: ConversationUpdate):
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE conversations SET title = ? WHERE id = ?", (body.title, conversation_id)
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Conversation not found")
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id FROM conversations WHERE id = ?",
            (conversation_id,),
        ).fetchone()
    return dict(row)


@router.delete("/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: int):
    with get_db() as conn:
        cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Conversation not found")
