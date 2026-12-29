import asyncio
import re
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
MAX_ATTACHMENTS_PER_MESSAGE = 20
_IMAGE_EXT = {
    "image/png": ".png", "image/jpeg": ".jpg",
    "image/webp": ".webp", "image/gif": ".gif",
}
_TEXT_EXT = ".txt"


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


def _safe_filename(name: str | None) -> str:
    raw = (name or "").replace("\\", "/").split("/")[-1]
    raw = "".join(ch for ch in raw if ch.isprintable() and ch not in '<>"|?*')
    raw = raw.strip().strip(".")
    if not raw:
        raw = "file"
    return raw[:200]


def _detect_image(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _valid_pdf(data: bytes) -> bool:
    return data[:1024].lstrip().startswith(b"%PDF-")


def _valid_text(data: bytes) -> bool:
    if b"\x00" in data:
        return False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not text.strip():
        return False
    # reject binary-ish payloads disguised as text
    controls = sum(1 for ch in text if ord(ch) < 32 and ch not in "\n\r\t\f")
    if controls > max(2, len(text) // 100):
        return False
    return True


def _safe_stored_path(stored_name: str) -> Path | None:
    base = _upload_dir().resolve()
    try:
        path = (base / stored_name).resolve()
        path.relative_to(base)
    except (ValueError, OSError):
        return None
    return path


@router.get("", response_model=list[AttachmentOut])
def list_uploads(limit: int = 200, user: dict = Depends(current_user)):
    limit = max(1, min(limit, 500))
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
    filename = _safe_filename(file.filename)
    declared = (file.content_type or "").lower().split(";")[0].strip()
    data = await file.read(MAX_SIZE + 1)
    if len(data) > MAX_SIZE:
        raise HTTPException(status_code=400, detail="File exceeds 10 MB limit")
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")

    detected_image = _detect_image(data)
    if declared in ALLOWED_MIMES:
        if not detected_image or detected_image != declared:
            raise HTTPException(status_code=400, detail="Image contents do not match the declared type")
        mime = detected_image
    elif detected_image:
        mime = detected_image
    elif documents.is_pdf(declared, filename):
        if not _valid_pdf(data):
            raise HTTPException(status_code=400, detail="Invalid PDF file")
        mime = "application/pdf"
    elif documents.is_text(declared, filename):
        if not _valid_text(data):
            raise HTTPException(status_code=400, detail="Invalid or binary text file")
        mime = "text/plain"
    else:
        raise HTTPException(
            status_code=400,
            detail="Unsupported or invalid file type. Allowed: images (png/jpg/webp/gif), text files, PDF",
        )

    ext = _IMAGE_EXT.get(mime) or (".pdf" if mime == "application/pdf" else _TEXT_EXT)
    stored_name = f"{uuid.uuid4().hex}{ext}"
    target = _upload_dir() / stored_name
    target.write_bytes(data)

    uid = None if user.get("role") == "admin" else user["id"]
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO attachments (filename, stored_name, mime, size, user_id) VALUES (?, ?, ?, ?, ?)",
            (filename, stored_name, mime, len(data), uid),
        )
        att_id = cur.lastrowid

    if mime in ("application/pdf", "text/plain") and rag.enabled():
        asyncio.create_task(rag.index_attachment_async(att_id))

    return AttachmentOut(
        id=att_id,
        filename=filename,
        mime=mime,
        size=len(data),
        url=f"/uploads/{att_id}/file",
    )


def _can_access_attachment(conn, attachment_id: int, user: dict) -> bool:
    """Admin or the attachment owner only (strict file ownership)."""
    if user.get("role") == "admin":
        return True
    uid = user["id"]
    row = conn.execute(
        "SELECT user_id FROM attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if not row:
        return False
    return row["user_id"] == uid


@router.get("/index-status")
def rag_index_status(user: dict = Depends(current_user)):
    return rag.index_status(user)


@router.get("/indexed")
def indexed_documents(user: dict = Depends(current_user)):
    return {"docs": rag.indexed_docs(user)}


@router.post("/index/{attachment_id}")
async def reindex_document(attachment_id: int, user: dict = Depends(current_user)):
    with get_db() as conn:
        if not _can_access_attachment(conn, attachment_id, user):
            raise HTTPException(status_code=404, detail="Attachment not found")
        row = conn.execute(
            "SELECT filename, mime FROM attachments WHERE id = ?", (attachment_id,)
        ).fetchone()
    if row is None or not documents.is_document(row["mime"], row["filename"]):
        raise HTTPException(status_code=400, detail="Not a document")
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
            "SELECT stored_name, mime, filename FROM attachments WHERE id = ?", (attachment_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    path = _safe_stored_path(row["stored_name"])
    if path is None or not path.exists():
        raise HTTPException(status_code=404, detail="File missing on disk")
    mime = row["mime"]
    if mime in ALLOWED_MIMES:
        # Images are safe to render inline (magic bytes validated at upload).
        return FileResponse(path, media_type=mime,
                            headers={"Cache-Control": "private, no-store",
                                     "X-Content-Type-Options": "nosniff"})
    # Documents are forced to download as opaque bytes: never render uploaded
    # HTML/SVG/JS inline on the Prism origin.
    return FileResponse(
        path, media_type="application/octet-stream",
        filename=_safe_filename(row["filename"]),
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store",
                 "X-Content-Type-Options": "nosniff"},
    )
