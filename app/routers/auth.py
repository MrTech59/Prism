"""User accounts: register/login/logout + admin user management.

Registration is open by default (self-hosted); set the
`auth_registration_open` app setting to "0" to restrict sign-ups to
admins via POST /auth/users.
"""

import re
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import _bearer_token, current_user, hash_password, require_admin, verify_password
from ..db import get_db
from ..settings_store import get_app_setting

router = APIRouter(prefix="/auth", tags=["auth"])

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")


class CredentialsIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)


def _validate_credentials(username: str, password: str) -> tuple[str, str]:
    username = username.strip()
    if not _USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="Username must be 3-32 chars: letters, digits, _ . -")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    return username, password


def _issue_token(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    with get_db() as conn:
        conn.execute("INSERT INTO auth_tokens (token, user_id) VALUES (?, ?)", (token, user_id))
    return token


def _user_count() -> int:
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


@router.post("/register")
def register(body: CredentialsIn):
    username, password = _validate_credentials(body.username, body.password)
    registration_open = get_app_setting("auth_registration_open") != "0"
    if not registration_open and _user_count() > 0:
        raise HTTPException(status_code=403, detail="Registration is closed")
    role = "admin" if _user_count() == 0 else "user"
    with get_db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, pass_hash, role) VALUES (?, ?, ?)",
                (username, hash_password(password), role),
            )
        except Exception:  # noqa: BLE001 - UNIQUE constraint
            raise HTTPException(status_code=409, detail="Username already taken") from None
        user_id = cur.lastrowid
    return {"ok": True, "token": _issue_token(user_id),
            "user": {"id": user_id, "username": username, "role": role}}


@router.post("/login")
def login(body: CredentialsIn):
    username = body.username.strip()
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, username, role, pass_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    # constant-ish work either way; don't reveal which part failed
    if not row or not verify_password(body.password, row["pass_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return {"ok": True, "token": _issue_token(row["id"]),
            "user": {"id": row["id"], "username": row["username"], "role": row["role"]}}


class ChangePwIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=8, max_length=200)


@router.post("/change-password")
def change_password(body: ChangePwIn, request: Request,
                    user: dict = Depends(current_user)):
    if user.get("legacy"):
        raise HTTPException(
            status_code=400,
            detail="Token login has no password — sign in with an account to change it")
    with get_db() as conn:
        row = conn.execute(
            "SELECT pass_hash FROM users WHERE id = ?", (user["id"],)
        ).fetchone()
        if not row or not verify_password(body.current_password, row["pass_hash"]):
            raise HTTPException(status_code=401, detail="Current password is incorrect")
        conn.execute(
            "UPDATE users SET pass_hash = ? WHERE id = ?",
            (hash_password(body.new_password), user["id"]),
        )
        # revoke every other session for this user; keep the current one
        tok = _bearer_token(request)
        conn.execute(
            "DELETE FROM auth_tokens WHERE user_id = ? AND token != ?",
            (user["id"], tok or ""),
        )
    return {"ok": True}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    return {"user": user}


@router.post("/logout")
def logout(request: Request, user: dict = Depends(current_user)):
    # revoke the presented session token (legacy admin token isn't stored)
    tok = _bearer_token(request)
    if tok and not user.get("legacy"):
        with get_db() as conn:
            conn.execute("DELETE FROM auth_tokens WHERE token = ?", (tok,))
    return {"ok": True}


# ---------- admin user management ----------


class UserIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=200)
    role: str = "user"


@router.get("/users")
def list_users(admin: dict = Depends(require_admin)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, username, role, created_at FROM users ORDER BY id"
        ).fetchall()
    return {"users": [dict(r) for r in rows]}


@router.post("/users", status_code=201)
def create_user(body: UserIn, admin: dict = Depends(require_admin)):
    username, password = _validate_credentials(body.username, body.password)
    if body.role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="role must be 'admin' or 'user'")
    with get_db() as conn:
        try:
            cur = conn.execute(
                "INSERT INTO users (username, pass_hash, role) VALUES (?, ?, ?)",
                (username, hash_password(password), body.role),
            )
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=409, detail="Username already taken") from None
    return {"ok": True, "id": cur.lastrowid, "username": username, "role": body.role}


class ResetPwIn(BaseModel):
    password: str = Field(min_length=8, max_length=200)


@router.post("/users/{user_id}/reset-password")
def reset_password(user_id: int, body: ResetPwIn, request: Request,
                   admin: dict = Depends(require_admin)):
    """Admin-initiated password reset — no current password required."""
    with get_db() as conn:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "UPDATE users SET pass_hash = ? WHERE id = ?",
            (hash_password(body.password), user_id),
        )
        # revoke the target's sessions; keep the caller's token if they
        # reset their own password
        tok = _bearer_token(request)
        conn.execute(
            "DELETE FROM auth_tokens WHERE user_id = ? AND token != ?",
            (user_id, tok or ""),
        )
    return {"ok": True}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, admin: dict = Depends(require_admin)):
    if admin.get("id") is not None and admin["id"] == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    with get_db() as conn:
        target = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        admins = conn.execute(
            "SELECT COUNT(*) c FROM users WHERE role = 'admin'"
        ).fetchone()["c"]
        if target["role"] == "admin" and admins <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last admin")
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    return {"ok": True}
