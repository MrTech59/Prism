import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..auth import require_auth
from ..config import get_settings
from ..db import get_db
from ..services import documents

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
def list_uploads(limit: int = 200):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, filename, mime, size FROM attachments ORDER BY id DESC LIMIT ?",
            (limit,),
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
async def upload_file(file: UploadFile):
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

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO attachments (filename, stored_name, mime, size) VALUES (?, ?, ?, ?)",
            (file.filename or stored_name, stored_name, file.content_type, len(data)),
        )
        att_id = cur.lastrowid

    return AttachmentOut(
        id=att_id,
        filename=file.filename or stored_name,
        mime=file.content_type,
        size=len(data),
        url=f"/uploads/{att_id}/file",
    )


@router.get("/{attachment_id}/file")
def get_file(attachment_id: int):
    with get_db() as conn:
        row = conn.execute(
            "SELECT stored_name, mime FROM attachments WHERE id = ?", (attachment_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    path = _upload_dir() / row["stored_name"]
    if not path.exists():
        raise HTTPException(status_code=404, detail="File missing on disk")
    return FileResponse(path, media_type=row["mime"])
