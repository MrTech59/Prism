"""In-app notifications (scheduled task results, etc.)."""

from fastapi import APIRouter, Depends

from ..auth import current_user, require_auth
from ..db import get_db

router = APIRouter(
    prefix="/notifications", tags=["notifications"],
    dependencies=[Depends(require_auth)],
)


def _scope(user: dict) -> tuple[str, tuple]:
    """Admins see everything; users see only their own notifications."""
    if user.get("role") == "admin":
        return "", ()
    return " WHERE user_id = ?", (user.get("id"),)


@router.get("")
def list_notifications(limit: int = 20, user: dict = Depends(current_user)):
    frag, params = _scope(user)
    limit = max(1, min(limit, 100))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, kind, title, body, conversation_id, created_at, read"
            f" FROM notifications{frag} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
        unread = conn.execute(
            f"SELECT COUNT(*) AS c FROM notifications{frag}{' AND' if frag else ' WHERE'} read = 0",
            params,
        ).fetchone()["c"]
    return {
        "unread": unread,
        "items": [dict(r) for r in rows],
    }


@router.post("/read-all")
def mark_all_read(user: dict = Depends(current_user)):
    frag, params = _scope(user)
    with get_db() as conn:
        conn.execute(
            f"UPDATE notifications SET read = 1{frag}", params,
        )
    return {"ok": True}


@router.post("/{notification_id}/read")
def mark_read(notification_id: int, user: dict = Depends(current_user)):
    frag, params = _scope(user)
    with get_db() as conn:
        cur = conn.execute(
            f"UPDATE notifications SET read = 1 WHERE id = ?{frag.replace('WHERE', 'AND', 1)}",
            (notification_id, *params),
        )
    return {"ok": cur.rowcount > 0}
