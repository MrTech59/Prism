from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import current_user, require_auth
from ..services import memory

router = APIRouter(prefix="/memory", tags=["memory"], dependencies=[Depends(require_auth)])


def _uid(user: dict) -> int | None:
    # admin sees/manages all memories; users only their own
    return None if user.get("role") == "admin" else user["id"]


@router.get("")
def list_memories(user: dict = Depends(current_user)):
    return {"memories": memory.list_all(_uid(user))}


@router.delete("/{memory_id}")
def delete_memory(memory_id: int, user: dict = Depends(current_user)):
    if not memory.delete(memory_id, _uid(user)):
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"ok": True}


class MemoryIn(BaseModel):
    content: str = Field(max_length=4000)


@router.post("")
def add_memory(body: MemoryIn, user: dict = Depends(current_user)):
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="Content required")
    mid = memory.save(body.content, _uid(user))
    return {"ok": True, "id": mid}
