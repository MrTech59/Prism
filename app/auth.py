import hashlib
import hmac
import secrets

from fastapi import Depends, HTTPException, Request, status

from .config import get_settings
from .db import get_db
from .settings_store import get_app_setting

# Virtual admin for the legacy single-token credential (api_token app
# setting or API_TOKEN env). id=None means "see everything".
LEGACY_ADMIN = {"id": None, "username": "admin", "role": "admin", "legacy": True}


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hexdk = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000)
        return hmac.compare_digest(dk.hex(), hexdk)
    except Exception:  # noqa: BLE001
        return False


def _bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:]
    return request.query_params.get("token")


def _legacy_token_ok(token: str | None) -> bool:
    if not token:
        return False
    settings = get_settings()
    expected = get_app_setting("api_token") or settings.api_token
    return bool(expected) and hmac.compare_digest(token, expected)


def current_user(request: Request) -> dict:
    """Resolve the bearer token to a user.

    User session tokens map to users-table rows; the legacy api_token
    maps to the virtual admin (sees all data).
    """
    token = _bearer_token(request)
    if token and _legacy_token_ok(token):
        return LEGACY_ADMIN
    if token:
        with get_db() as conn:
            row = conn.execute(
                "SELECT u.id, u.username, u.role FROM auth_tokens t "
                "JOIN users u ON u.id = t.user_id WHERE t.token = ?",
                (token,),
            ).fetchone()
        if row:
            return {"id": row["id"], "username": row["username"],
                    "role": row["role"], "legacy": False}
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def require_auth(request: Request) -> None:
    current_user(request)


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def scope_clause(user: dict, column: str = "user_id") -> tuple[str, list]:
    """SQL fragment + params restricting rows to what `user` may see.

    Admins (incl. the legacy token) see everything; regular users see
    only rows they own (user_id = their id). Legacy NULL rows are
    admin-only.
    """
    if user.get("role") == "admin":
        return "", []
    return f"{column} = ?", [user["id"]]


def owns(row_user_id, user: dict) -> bool:
    return user.get("role") == "admin" or row_user_id == user.get("id")


def conversation_scope(user: dict) -> tuple[str, list]:
    """Visibility scope for conversations.

    Regular users see their own chats plus chats filed under shared
    projects. Admins see everything.
    """
    if user.get("role") == "admin":
        return "", []
    return ("(user_id = ? OR project_id IN "
            "(SELECT id FROM projects WHERE is_shared = 1))"), [user["id"]]
