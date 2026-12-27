import asyncio
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..auth import current_user, require_auth
from ..config import get_settings
from ..db import get_db
from ..services import documents, rag

router = APIRouter(prefix="/uploads", tags=["uploads"], dependencies=[Depends(require_auth)])

ALLOWED_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
MAX_SIZE = 10 * 1024 * 1024  # 10 MB


class AttachmentOut(BaseModel):
    id: int
    filename: str
    mime: str
    size: int
    url: str


def _upload_dir() -> Path:
    path = Path(get_settings().upload_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


@router.get("", response_model=list[AttachmentOut])
def list_uploads(limit: int = 200, user: dict = Depends(current_user)):
    uid = None if user.get("role") == "admin" else user["id"]
    sql = "SELECT id, filename, mime, size FROM attachments"
    params: tuple = ()
    if uid is not None:
        sql += " WHERE user_id = ?"
        params = (uid,)
    with get_db() as conn:
        rows = conn.execute(
            sql + " ORDER BY id DESC LIMIT ?", (*params, limit),
        ).fetchall()
    return [
        AttachmentOut(
            id=r["id"],
            filename=r["filename"],
            mime=r["mime"],
            size=r["size"],
            url=f"/uploads/{r['id']}/file",
        )
        for r in rows
    ]


@router.post("", response_model=AttachmentOut, status_code=201)
async def upload_file(file: UploadFile, user: dict = Depends(current_user)):
    if file.content_type not in ALLOWED_MIMES and not documents.is_document(
        file.content_type, file.filename
    ):
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Allowed: images (png/jpg/webp/gif), text files, PDF",
        )
    data = await file.read()
    if len(data) > MAX_SIZE:
        raise HTTPException(status_code=400, detail="File exceeds 10 MB limit")
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    ext = Path(file.filename or "img").suffix or ".png"
    stored_name = f"{uuid.uuid4().hex}{ext}"
    (_upload_dir() / stored_name).write_bytes(data)

    uid = None if user.get("role") == "admin" else user["id"]
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO attachments (filename, stored_name, mime, size, user_id) VALUES (?, ?, ?, ?, ?)",
            (file.filename or stored_name, stored_name, file.content_type, len(data), uid),
        )
        att_id = cur.lastrowid

    if documents.is_document(file.content_type, file.filename) and rag.enabled():
        asyncio.create_task(rag.index_attachment_async(att_id))

    return AttachmentOut(
        id=att_id,
        filename=file.filename or stored_name,
        mime=file.content_type,
        size=len(data),
        url=f"/uploads/{att_id}/file",
    )


def _can_access_attachment(conn, attachment_id: int, user: dict) -> bool:
    """Owner, admin, or anyone whose conversation links this attachment."""
    if user.get("role") == "admin":
        return True
    uid = user["id"]
    row = conn.execute(
        "SELECT user_id FROM attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if not row:
        return False
    if row["user_id"] == uid:
        return True
    linked = conn.execute(
        "SELECT 1 FROM message_attachments ma "
        "JOIN messages m ON m.id = ma.message_id "
        "JOIN conversations c ON c.id = m.conversation_id "
        "WHERE ma.attachment_id = ? AND c.user_id = ? LIMIT 1",
        (attachment_id, uid),
    ).fetchone()
    return linked is not None


@router.get("/index-status")
def rag_index_status(user: dict = Depends(current_user)):
    return rag.index_status()


@router.get("/indexed")
def indexed_documents(user: dict = Depends(current_user)):
    return {"docs": rag.indexed_docs(user)}


@router.post("/index/{attachment_id}")
async def reindex_document(attachment_id: int, user: dict = Depends(current_user)):
    result = await rag.index_attachment_async(attachment_id)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("reason", "index failed"))
    return result


@router.delete("/index/{attachment_id}")
def unindex_document(attachment_id: int, user: dict = Depends(current_user)):
    if not rag.remove_from_index(attachment_id, user):
        raise HTTPException(status_code=404, detail="Attachment not found or not permitted")
    return {"ok": True}


@router.post("/reindex")
async def reindex_documents(user: dict = Depends(current_user)):
    """(Re)index all document attachments visible to this user, in background."""
    uid = None if user.get("role") == "admin" else user["id"]
    sql = "SELECT id FROM attachments WHERE mime NOT LIKE 'image/%'"
    params: tuple = ()
    if uid is not None:
        sql += " AND user_id = ?"
        params = (uid,)
    with get_db() as conn:
        ids = [r["id"] for r in conn.execute(sql, params).fetchall()]
    started = 0
    for att_id in ids:
        task = asyncio.create_task(rag.index_attachment_async(att_id))
        started += 1
        # yield control so indexing tasks actually start
        await asyncio.sleep(0)
        task.add_done_callback(lambda t: t.exception())
    return {"ok": True, "queued": started}


@router.get("/{attachment_id}/file")
def get_file(attachment_id: int, user: dict = Depends(current_user)):
    with get_db() as conn:
        if not _can_access_attachment(conn, attachment_id, user):
            raise HTTPException(status_code=404, detail="Attachment not found")
        row = conn.execute(
            "SELECT stored_name, mime FROM attachments WHERE id = ?", (attachment_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    path = _upload_dir() / row["stored_name"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="File missing on disk")
    return FileResponse(path, media_type=row["mime"])
