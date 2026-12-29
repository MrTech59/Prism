from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user, conversation_scope, require_auth
from ..db import get_db

router = APIRouter(prefix="/conversations", tags=["conversations"], dependencies=[Depends(require_auth)])


def _scoped(user: dict) -> tuple[str, list]:
    frag, params = conversation_scope(user)
    return ("WHERE " + frag) if frag else "", params


class ConversationOut(BaseModel):
    id: int
    title: str
    created_at: str
    updated_at: str
    project_id: int | None = None
    user_id: int | None = None
    template_id: int | None = None


class ConversationUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    template_id: int | None = None  # 0 clears the persona


@router.get("/search")
def search_messages(q: str = "", limit: int = 50, user: dict = Depends(current_user)):
    """Full-text search over message content, scoped to the caller."""
    q = q.strip()[:200]
    if len(q) < 2:
        return {"results": []}
    limit = max(1, min(limit, 200))
    frag, params = conversation_scope(user)
    pat = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    where = "m.content LIKE ? ESCAPE '\\'"
    args: list = [pat]
    if frag:
        where += " AND " + frag
        args += params
    with get_db() as conn:
        rows = conn.execute(
            "SELECT m.id AS message_id, m.conversation_id, c.title, m.role, "
            "m.content, m.created_at FROM messages m "
            "JOIN conversations c ON c.id = m.conversation_id "
            f"WHERE {where} ORDER BY m.id DESC LIMIT 300",
            args,
        ).fetchall()
    ql = q.lower()
    results = []
    for r in rows[:limit]:
        content = (r["content"] or "").replace("\n", " ")
        idx = content.lower().find(ql)
        if idx < 0:
            idx = 0
        start = max(0, idx - 60)
        snippet = content[start:start + 160]
        if start > 0:
            snippet = "…" + snippet
        if start + 160 < len(content):
            snippet += "…"
        results.append({
            "message_id": r["message_id"],
            "conversation_id": r["conversation_id"],
            "title": r["title"],
            "role": r["role"],
            "snippet": snippet,
            "created_at": r["created_at"],
        })
    return {"results": results}


@router.get("", response_model=list[ConversationOut])
def list_conversations(limit: int = 50, offset: int = 0, user: dict = Depends(current_user)):
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    where, params = _scoped(user)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT id, title, created_at, updated_at, project_id, user_id, template_id FROM conversations {where} "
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
            "SELECT id, title, created_at, updated_at, project_id, user_id, template_id FROM conversations WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    return dict(row)


def _get_owned(conversation_id: int, user: dict):
    frag, params = conversation_scope(user)
    clauses = [c for c in (frag, "id = ?") if c]
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at, project_id, user_id, template_id "
            f"FROM conversations WHERE {' AND '.join(clauses)}",
            (*params, conversation_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return dict(row)


@router.get("/{conversation_id}", response_model=ConversationOut)
def get_conversation(conversation_id: int, user: dict = Depends(current_user)):
    return _get_owned(conversation_id, user)


def _require_owner(row: dict, user: dict) -> None:
    """Shared-project conversations are read/chat for everyone but
    rename/delete stay with the owner (or admin)."""
    if user.get("role") != "admin" and row.get("user_id") != user.get("id"):
        raise HTTPException(status_code=403, detail="Only the owner can modify this chat")


@router.patch("/{conversation_id}", response_model=ConversationOut)
def rename_conversation(conversation_id: int, body: ConversationUpdate, user: dict = Depends(current_user)):
    row = _get_owned(conversation_id, user)
    _require_owner(row, user)
    sets, params = [], []
    if body.title is not None:
        title = body.title.strip()
        if not title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")
        sets.append("title = ?")
        params.append(title)
    if body.template_id is not None:
        tid = None if body.template_id == 0 else body.template_id
        if tid is not None:
            with get_db() as conn:
                t = conn.execute(
                    "SELECT user_id FROM prompt_templates WHERE id = ?", (tid,)
                ).fetchone()
            if t is None or (t["user_id"] is not None and user.get("role") != "admin"
                             and t["user_id"] != user.get("id")):
                raise HTTPException(status_code=400, detail="Template not found or not permitted")
        sets.append("template_id = ?")
        params.append(tid)
    if not sets:
        return row
    params.append(conversation_id)
    with get_db() as conn:
        conn.execute(
            f"UPDATE conversations SET {', '.join(sets)} WHERE id = ?", params
        )
    return _get_owned(conversation_id, user)


@router.get("/{conversation_id}/usage")
def conversation_usage(conversation_id: int, user: dict = Depends(current_user)):
    """Token totals for a single conversation, per model."""
    _get_owned(conversation_id, user)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT model, SUM(prompt_tokens) AS p, SUM(completion_tokens) AS c "
            "FROM conversation_usage WHERE conversation_id = ? GROUP BY model",
            (conversation_id,),
        ).fetchall()
    models = {r["model"]: {"prompt": int(r["p"]), "completion": int(r["c"])} for r in rows}
    total = sum(m["prompt"] + m["completion"] for m in models.values())
    return {"conversation_id": conversation_id, "total": total, "models": models}


@router.get("/{conversation_id}/export")
def export_conversation(conversation_id: int, user: dict = Depends(current_user)):
    """Download the conversation as Markdown."""
    from fastapi.responses import PlainTextResponse
    row = _get_owned(conversation_id, user)
    with get_db() as conn:
        msgs = conn.execute(
            "SELECT id, role, content, created_at FROM messages "
            "WHERE conversation_id = ? ORDER BY id", (conversation_id,),
        ).fetchall()
        att_rows = conn.execute(
            "SELECT ma.message_id, a.id AS att_id, a.filename, a.mime FROM message_attachments ma "
            "JOIN attachments a ON a.id = ma.attachment_id "
            "JOIN messages m ON m.id = ma.message_id "
            "WHERE m.conversation_id = ?", (conversation_id,),
        ).fetchall()
    atts: dict[int, list] = {}
    for a in att_rows:
        atts.setdefault(a["message_id"], []).append(a)
    lines = [f"# {row['title']}", "", f"_Exported from Prism · {row['created_at']}_", ""]
    for m in msgs:
        who = {"user": "**You**", "assistant": "**Prism**"}.get(m["role"], f"**{m['role']}**")
        lines.append(f"{who} · {m['created_at']}")
        lines.append("")
        lines.append(m["content"])
        for a in atts.get(m["id"], []):
            if a["mime"].startswith("image/"):
                lines.append(f"\n![{a['filename']}](/uploads/{a['att_id']}/file)")
            else:
                lines.append(f"\n📎 [{a['filename']}](/uploads/{a['att_id']}/file)")
        lines.append("")
        lines.append("---")
        lines.append("")
    fname = "".join(c if c.isalnum() or c in "-_ " else "" for c in row["title"])[:60].strip() or "chat"
    return PlainTextResponse(
        "\n".join(lines),
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{fname}.md"'},
    )


@router.delete("/all")
def delete_all_conversations(user: dict = Depends(current_user)):
    """Delete every conversation owned by the caller.

    Only the caller's own chats. Admin-created conversations are stored
    with user_id NULL (visible to admins only), so an admin's "my chats"
    are the NULL rows plus any rows tied to their account id. Regular
    users only ever own user_id = their id.
    """
    uid = user.get("id")
    with get_db() as conn:
        if user.get("role") == "admin":
            if uid is None:
                cur = conn.execute("DELETE FROM conversations WHERE user_id IS NULL")
            else:
                cur = conn.execute(
                    "DELETE FROM conversations WHERE user_id IS NULL OR user_id = ?", (uid,))
        else:
            cur = conn.execute("DELETE FROM conversations WHERE user_id = ?", (uid,))
        return {"ok": True, "deleted": cur.rowcount}


@router.delete("/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: int, user: dict = Depends(current_user)):
    row = _get_owned(conversation_id, user)
    _require_owner(row, user)
    with get_db() as conn:
        conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
