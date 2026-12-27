import hashlib
import hmac
import re
import secrets
import threading

from fastapi import Depends, HTTPException, Request, status

from .config import get_settings
from .db import get_db
from .settings_store import get_app_setting

# Virtual admin for the legacy single-token credential (api_token app
# setting or API_TOKEN env). id=None means "see everything".
LEGACY_ADMIN = {"id": None, "username": "admin", "role": "admin", "legacy": True}

# Modern PBKDF2-HMAC-SHA256 parameters (OWASP 2023+). Legacy hashes created
# by older releases (200k iterations, "salt$hex") remain verifiable.
PBKDF2_ITERATIONS = 600_000
LEGACY_PBKDF2_ITERATIONS = 200_000

# Query-string bearer tokens are only accepted for this legacy download
# shape (the Android app's image loader); never for API/actions.
_QUERY_TOKEN_PATH_RE = re.compile(r"^/uploads/\d+/file$")
_registration_lock = threading.Lock()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = (stored or "").split("$")
        if len(parts) == 4 and parts[0] == "pbkdf2_sha256":
            iterations = int(parts[1])
            salt, hexdk = parts[2], parts[3]
        elif len(parts) == 2:
            iterations = LEGACY_PBKDF2_ITERATIONS
            salt, hexdk = parts
        else:
            return False
        if iterations < 10_000 or iterations > 5_000_000:
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), iterations)
        return hmac.compare_digest(dk.hex(), hexdk)
    except Exception:  # noqa: BLE001
        return False


def password_needs_rehash(stored: str) -> bool:
    """True when a legacy/weaker hash should be upgraded after login."""
    parts = (stored or "").split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return True
    try:
        return int(parts[1]) < PBKDF2_ITERATIONS
    except ValueError:
        return True


# Constant-work dummy hash so unknown usernames don't return noticeably faster.
_DUMMY_HASH = hash_password("prism-dummy-password-not-used")


def dummy_verify_password(password: str) -> None:
    verify_password(password or "x", _DUMMY_HASH)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_session_token() -> str:
    # 384 bits of entropy; the plaintext is returned once and only its hash stored.
    return secrets.token_urlsafe(48)


def session_ttl_hours() -> int:
    raw = get_app_setting("auth_session_ttl_hours")
    try:
        hours = int(raw) if raw is not None and raw != "" else int(get_settings().session_ttl_hours)
    except (TypeError, ValueError):
        hours = 168
    return max(1, min(hours, 24 * 365))


def _bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    # Compatibility for the Android attachment loader only.
    if request.method == "GET" and _QUERY_TOKEN_PATH_RE.match(request.url.path):
        return request.query_params.get("token")
    return None


def _legacy_token_ok(token: str | None) -> bool:
    if not token:
        return False
    settings = get_settings()
    expected = get_app_setting("api_token") or settings.api_token
    if not expected:
        return False
    return hmac.compare_digest(token, expected)


def current_user(request: Request) -> dict:
    """Resolve the bearer token to a user.

    Session tokens are stored as SHA-256 hashes with an expiry; the legacy
    API_TOKEN maps to the virtual admin (sees all data).
    """
    token = _bearer_token(request)
    if token and _legacy_token_ok(token):
        return LEGACY_ADMIN
    if token:
        with get_db() as conn:
            row = conn.execute(
                "SELECT u.id, u.username, u.role FROM auth_tokens t "
                "JOIN users u ON u.id = t.user_id "
                "WHERE t.token_hash = ? AND t.expires_at > datetime('now')",
                (hash_token(token),),
            ).fetchone()
            if row:
                try:
                    conn.execute(
                        "UPDATE auth_tokens SET last_used_at = datetime('now') "
                        "WHERE token_hash = ?", (hash_token(token),),
                    )
                except Exception:  # noqa: BLE001
                    pass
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
