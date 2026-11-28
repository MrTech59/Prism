from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_auth
from ..services import memory

router = APIRouter(prefix="/memory", tags=["memory"], dependencies=[Depends(require_auth)])


@router.get("")
def list_memories():
    return {"memories": memory.list_all()}


@router.delete("/{memory_id}")
def delete_memory(memory_id: int):
    if not memory.delete(memory_id):
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"ok": True}


class MemoryIn(BaseModel):
    content: str


@router.post("")
def add_memory(body: MemoryIn):
    if not body.content.strip():
        raise HTTPException(status_code=400, detail="Content required")
    mid = memory.save(body.content)
    return {"ok": True, "id": mid}
