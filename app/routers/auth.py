"""User accounts: register/login/logout + admin user management.

Registration modes (app setting ``auth_registration_mode`` or env
``AUTH_REGISTRATION_MODE``):
  - open    — anyone may self-register
  - invite  — registration requires a single-use admin invitation code
  - closed  — only admins may create accounts

The very first account is always allowed and becomes the initial admin,
regardless of mode. Existing deployments that set the legacy
``auth_registration_open`` ("1"/"0") setting keep working.
"""

import hashlib
import json
import math
import re
import secrets
import sqlite3
import time

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..auth import (
    _bearer_token,
    current_user,
    dummy_verify_password,
    hash_password,
    hash_token,
    new_session_token,
    password_needs_rehash,
    require_admin,
    session_ttl_hours,
    verify_password,
    _registration_lock,
)
from ..config import get_settings
from ..db import get_db
from ..services import rate_limit
from ..settings_store import get_app_setting

router = APIRouter(prefix="/auth", tags=["auth"])

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_VALID_MODES = {"open", "invite", "closed"}


class CredentialsIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=200)
    invite_code: str | None = Field(default=None, max_length=200)
    invite: str | None = Field(default=None, max_length=200)  # alias for invite_code


def _validate_credentials(username: str, password: str) -> tuple[str, str]:
    username = username.strip()
    if not _USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="Username must be 3-32 chars: letters, digits, _ . -")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if len(password) > 200:
        raise HTTPException(status_code=400, detail="Password must be at most 200 characters")
    return username, password


def _registration_mode() -> str:
    """Resolve effective registration mode (DB setting -> legacy -> env)."""
    mode = get_app_setting("auth_registration_mode")
    if mode in _VALID_MODES:
        return mode
    legacy = get_app_setting("auth_registration_open")
    if legacy is not None:
        return "open" if legacy == "1" else "closed"
    mode = (get_settings().auth_registration_mode or "open").strip().lower()
    return mode if mode in _VALID_MODES else "closed"


def _issue_token(user_id: int) -> str:
    token = new_session_token()
    hours = session_ttl_hours()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO auth_tokens (token_hash, user_id, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (hash_token(token), user_id, f"+{hours} hours"),
        )
    return token


def _user_count() -> int:
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _throttle_config() -> tuple[int, int, int]:
    s = get_settings()
    return (max(1, int(s.login_max_attempts)),
            max(10, int(s.login_window_seconds)),
            max(1, int(s.login_ip_max_attempts)))


def _too_many_attempts(retry_after: float) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="Too many login attempts. Try again later.",
        headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
    )


@router.post("/register")
def register(body: CredentialsIn):
    username, password = _validate_credentials(body.username, body.password)
    pass_hash = hash_password(password)
    mode = _registration_mode()
    code = (body.invite_code or body.invite or "").strip()

    with _registration_lock:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
            invite_id = None
            if count == 0:
                role = "admin"
            else:
                role = "user"
                if mode == "closed":
                    raise HTTPException(status_code=403, detail="Registration is closed")
                if mode == "invite":
                    if not code:
                        raise HTTPException(status_code=403, detail="An invitation code is required")
                    row = conn.execute(
                        "SELECT id FROM registration_invites "
                        "WHERE code_hash = ? AND used_at IS NULL AND revoked_at IS NULL "
                        "AND expires_at > datetime('now')",
                        (hash_token(code),),
                    ).fetchone()
                    if row is None:
                        raise HTTPException(status_code=403, detail="Invalid or expired invitation code")
                    invite_id = row["id"]
            try:
                cur = conn.execute(
                    "INSERT INTO users (username, pass_hash, role) VALUES (?, ?, ?)",
                    (username, pass_hash, role),
                )
            except sqlite3.IntegrityError:
                raise HTTPException(status_code=409, detail="Username already taken") from None
            user_id = cur.lastrowid
            if invite_id is not None:
                cur2 = conn.execute(
                    "UPDATE registration_invites SET used_at = datetime('now'), used_by = ? "
                    "WHERE id = ? AND used_at IS NULL AND revoked_at IS NULL",
                    (user_id, invite_id),
                )
                if cur2.rowcount != 1:
                    raise HTTPException(status_code=403, detail="Invalid or expired invitation code")
    return {"ok": True, "token": _issue_token(user_id),
            "user": {"id": user_id, "username": username, "role": role}}


@router.post("/login")
def login(body: CredentialsIn, request: Request):
    username = body.username.strip()
    ip = _client_ip(request)
    max_attempts, window, ip_max = _throttle_config()
    retry = rate_limit.login_blocked(ip, username, max_attempts=max_attempts,
                                    window_seconds=window, ip_max_attempts=ip_max)
    if retry > 0:
        raise _too_many_attempts(retry)

    with get_db() as conn:
        row = conn.execute(
            "SELECT id, username, role, pass_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    if row is None:
        dummy_verify_password(body.password)
        ok = False
    else:
        ok = verify_password(body.password, row["pass_hash"])
    if not ok:
        # Record the failure; the threshold attempt still gets the generic 401,
        # subsequent attempts are rejected with 429 until the window expires.
        rate_limit.record_login_failure(ip, username, max_attempts=max_attempts,
                                         window_seconds=window, lockout_seconds=window,
                                         ip_max_attempts=ip_max)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    rate_limit.clear_login_failures(ip, username)
    if password_needs_rehash(row["pass_hash"]):
        with get_db() as conn:
            conn.execute("UPDATE users SET pass_hash = ? WHERE id = ?",
                         (hash_password(body.password), row["id"]))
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
        current_hash = hash_token(tok) if tok else ""
        conn.execute(
            "DELETE FROM auth_tokens WHERE user_id = ? AND token_hash != ?",
            (user["id"], current_hash),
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
            conn.execute("DELETE FROM auth_tokens WHERE token_hash = ?", (hash_token(tok),))
    return {"ok": True}


# ---------- QR device pairing ----------

_PAIR_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L
_PAIR_TTL_MINUTES = 10


def _new_pair_code() -> str:
    raw = "".join(secrets.choice(_PAIR_CHARS) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def _pair_base_url(request: Request) -> str:
    configured = (get_app_setting("audit_public_url") or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


@router.get("/pair-qr")
def pair_qr(request: Request, user: dict = Depends(current_user),
            user_id: int | None = None):
    """SVG QR encoding {url, one-time pairing code} for the Android app.

    ``user_id`` targets another account and requires admin — used by the
    user-management "pair" button so an admin can enroll a device for a
    user without that user's web session.
    """
    target_id = user.get("id")
    if user_id is not None:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Admin only")
        with get_db() as conn:
            exists = conn.execute("SELECT id FROM users WHERE id = ?",
                                  (user_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="User not found")
        target_id = user_id
    if target_id is None:
        raise HTTPException(status_code=400,
                            detail="Pairing requires a user account (not the legacy admin token)")
    code = _new_pair_code()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO pairing_codes (code_hash, user_id, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (hash_token(code), target_id, f"+{_PAIR_TTL_MINUTES} minutes"),
        )
    payload = json.dumps({
        "type": "prism-pair", "v": 1,
        "url": _pair_base_url(request), "code": code,
    }, separators=(",", ":"))
    qr = qrcode.QRCode(border=2, box_size=8, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    return Response(content=img.to_string(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


class PairIn(BaseModel):
    code: str = Field(min_length=4, max_length=32)


@router.post("/pair")
def pair(body: PairIn):
    """Exchange a one-time QR pairing code for a session token."""
    code = body.code.strip().upper()
    with get_db() as conn:
        row = conn.execute(
            "SELECT pc.id, pc.user_id, u.username, u.role FROM pairing_codes pc "
            "JOIN users u ON u.id = pc.user_id "
            "WHERE pc.code_hash = ? AND pc.used_at IS NULL "
            "AND pc.expires_at > datetime('now')",
            (hash_token(code),),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=403, detail="Invalid or expired pairing code")
        conn.execute("UPDATE pairing_codes SET used_at = datetime('now') WHERE id = ?",
                     (row["id"],))
    return {"ok": True, "token": _issue_token(row["user_id"]),
            "user": {"id": row["user_id"], "username": row["username"], "role": row["role"]}}


# ---------- QR login approval ("Prism Defender") ----------

_LOGIN_REQ_TTL_SECONDS = 300


def _login_req_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _sweep_login_requests(conn) -> None:
    conn.execute("DELETE FROM login_requests WHERE expires_at <= datetime('now')")


@router.post("/login-requests")
def create_login_request():
    """Start a QR login approval. Returns id+secret for polling."""
    rid = secrets.token_urlsafe(16)
    secret = secrets.token_urlsafe(24)
    with get_db() as conn:
        _sweep_login_requests(conn)
        conn.execute(
            "INSERT INTO login_requests (id, secret_hash, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (rid, _login_req_hash(secret), f"+{_LOGIN_REQ_TTL_SECONDS} seconds"),
        )
    return {"id": rid, "secret": secret, "expires_in": _LOGIN_REQ_TTL_SECONDS}


@router.get("/login-qr/{rid}")
def login_qr(rid: str):
    """SVG QR the phone scans to approve this login request."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT status FROM login_requests WHERE id = ? AND expires_at > datetime('now')",
            (rid,),
        ).fetchone()
    if not row or row["status"] != "pending":
        raise HTTPException(status_code=404, detail="Login request not found or expired")
    payload = json.dumps({"type": "prism-login", "v": 1, "id": rid},
                         separators=(",", ":"))
    qr = qrcode.QRCode(border=2, box_size=8, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    return Response(content=img.to_string(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


class LoginPollIn(BaseModel):
    id: str = Field(min_length=8, max_length=64)
    secret: str = Field(min_length=8, max_length=64)


@router.post("/login-requests/poll")
def poll_login_request(body: LoginPollIn):
    """Web page polls this until the phone approves/denies."""
    with get_db() as conn:
        _sweep_login_requests(conn)
        row = conn.execute(
            "SELECT status, session_token, approver_id FROM login_requests "
            "WHERE id = ? AND secret_hash = ?",
            (body.id, _login_req_hash(body.secret)),
        ).fetchone()
    if not row:
        return {"status": "expired"}
    out = {"status": row["status"]}
    if row["status"] == "approved":
        token = row["session_token"]
        if not token and row["approver_id"]:
            # lazily issue the session token on first poll (avoids nested db conns)
            token = _issue_token(row["approver_id"])
            with get_db() as conn:
                conn.execute(
                    "UPDATE login_requests SET session_token = ? WHERE id = ?",
                    (token, body.id),
                )
        approver = None
        with get_db() as conn:
            u = conn.execute("SELECT username, role FROM users WHERE id = ?",
                             (row["approver_id"],)).fetchone()
        if u:
            approver = {"username": u["username"], "role": u["role"]}
        out["token"] = token
        out["user"] = approver
    return out


@router.get("/login-requests/pending")
def pending_login_requests(user: dict = Depends(current_user)):
    """Pending login approvals visible to the signed-in defender."""
    with get_db() as conn:
        _sweep_login_requests(conn)
        rows = conn.execute(
            "SELECT id, created_at FROM login_requests "
            "WHERE status = 'pending' AND expires_at > datetime('now') "
            "ORDER BY created_at DESC LIMIT 50",
        ).fetchall()
    return {"requests": [{"id": r["id"], "created_at": r["created_at"]} for r in rows]}


def _decide_login_request(rid: str, approve: bool, user: dict) -> dict:
    if user.get("id") is None:
        raise HTTPException(status_code=400,
                            detail="Approval requires a user account")
    with get_db() as conn:
        _sweep_login_requests(conn)
        row = conn.execute(
            "SELECT status FROM login_requests WHERE id = ? AND expires_at > datetime('now')",
            (rid,),
        ).fetchone()
        if not row or row["status"] != "pending":
            raise HTTPException(status_code=409, detail="Request already decided or expired")
        if approve:
            conn.execute(
                "UPDATE login_requests SET status = 'approved', approver_id = ?, "
                "decided_at = datetime('now') WHERE id = ?",
                (user["id"], rid),
            )
        else:
            conn.execute(
                "UPDATE login_requests SET status = 'denied', approver_id = ?, "
                "decided_at = datetime('now') WHERE id = ?",
                (user["id"], rid),
            )
    return {"ok": True, "status": "approved" if approve else "denied"}


@router.post("/login-requests/{rid}/approve")
def approve_login_request(rid: str, user: dict = Depends(current_user)):
    return _decide_login_request(rid, True, user)


@router.post("/login-requests/{rid}/deny")
def deny_login_request(rid: str, user: dict = Depends(current_user)):
    return _decide_login_request(rid, False, user)


# ---------- session lifecycle ----------


@router.get("/sessions")
def list_sessions(request: Request, user: dict = Depends(current_user)):
    if user.get("legacy"):
        return {"sessions": []}
    tok = _bearer_token(request)
    current_hash = hash_token(tok) if tok else ""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, created_at, expires_at, last_used_at FROM auth_tokens "
            "WHERE user_id = ? ORDER BY id DESC",
            (user["id"],),
        ).fetchall()
    # token_hash is never returned; only whether the row is the current token.
    out = []
    for r in rows:
        # Re-query hash server-side to identify the current row without exposing it.
        out.append({
            "id": r["id"], "created_at": r["created_at"],
            "expires_at": r["expires_at"], "last_used_at": r["last_used_at"],
        })
    with get_db() as conn:
        cur = conn.execute(
            "SELECT id FROM auth_tokens WHERE token_hash = ?", (current_hash,)
        ).fetchone()
    current_id = cur["id"] if cur else None
    for s in out:
        s["current"] = s["id"] == current_id
    return {"sessions": out}


@router.delete("/sessions/{session_id}")
def revoke_session(session_id: int, request: Request, user: dict = Depends(current_user)):
    if user.get("legacy"):
        raise HTTPException(status_code=400, detail="Token login has no sessions")
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM auth_tokens WHERE id = ? AND user_id = ?",
            (session_id, user["id"]),
        )
    if cur.rowcount == 0:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"ok": True}


@router.post("/sessions/revoke-all")
def revoke_other_sessions(request: Request, user: dict = Depends(current_user)):
    if user.get("legacy"):
        raise HTTPException(status_code=400, detail="Token login has no sessions")
    tok = _bearer_token(request)
    current_hash = hash_token(tok) if tok else ""
    with get_db() as conn:
        cur = conn.execute(
            "DELETE FROM auth_tokens WHERE user_id = ? AND token_hash != ?",
            (user["id"], current_hash),
        )
    return {"ok": True, "revoked": cur.rowcount}


# ---------- admin invitations ----------


class InviteIn(BaseModel):
    expires_hours: int = Field(default=72, ge=1, le=720)


@router.post("/invites", status_code=201)
def create_invite(body: InviteIn, admin: dict = Depends(require_admin)):
    code = secrets.token_urlsafe(32)
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO registration_invites (code_hash, created_by, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (hash_token(code), admin.get("id"), f"+{body.expires_hours} hours"),
        )
        row = conn.execute(
            "SELECT id, created_at, expires_at FROM registration_invites WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    # The plaintext code is shown exactly once, at creation.
    return {"ok": True, "id": row["id"], "code": code, "invite_code": code,
            "created_at": row["created_at"], "expires_at": row["expires_at"]}


@router.get("/invites")
def list_invites(admin: dict = Depends(require_admin)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT i.id, i.created_at, i.expires_at, i.used_at, i.revoked_at, "
            "i.created_by, cu.username AS created_by_name, i.used_by, uu.username AS used_by_name "
            "FROM registration_invites i "
            "LEFT JOIN users cu ON cu.id = i.created_by "
            "LEFT JOIN users uu ON uu.id = i.used_by ORDER BY i.id DESC"
        ).fetchall()
    return {"invites": [dict(r) for r in rows]}


@router.delete("/invites/{invite_id}")
def revoke_invite(invite_id: int, admin: dict = Depends(require_admin)):
    with get_db() as conn:
        row = conn.execute(
            "SELECT used_at, revoked_at FROM registration_invites WHERE id = ?",
            (invite_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Invitation not found")
        if row["used_at"]:
            raise HTTPException(status_code=409, detail="Invitation already used")
        if row["revoked_at"]:
            return {"ok": True}
        conn.execute(
            "UPDATE registration_invites SET revoked_at = datetime('now') WHERE id = ?",
            (invite_id,),
        )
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
        except sqlite3.IntegrityError:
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
        current_hash = hash_token(tok) if tok else ""
        conn.execute(
            "DELETE FROM auth_tokens WHERE user_id = ? AND token_hash != ?",
            (user_id, current_hash),
        )
    return {"ok": True}


@router.post("/users/{user_id}/revoke-sessions")
def revoke_user_sessions(user_id: int, request: Request, admin: dict = Depends(require_admin)):
    with get_db() as conn:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        tok = _bearer_token(request)
        current_hash = hash_token(tok) if tok else ""
        cur = conn.execute(
            "DELETE FROM auth_tokens WHERE user_id = ? AND token_hash != ?",
            (user_id, current_hash),
        )
    return {"ok": True, "revoked": cur.rowcount}


@router.delete("/users/{user_id}")
def delete_user(user_id: int, admin: dict = Depends(require_admin)):
    if admin.get("id") is not None and admin["id"] == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    files_to_remove: list[str] = []
    with get_db() as conn:
        target = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="User not found")
        admins = conn.execute(
            "SELECT COUNT(*) c FROM users WHERE role = 'admin'"
        ).fetchone()["c"]
        if target["role"] == "admin" and admins <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last admin")
        files_to_remove = [r["stored_name"] for r in conn.execute(
            "SELECT stored_name FROM attachments WHERE user_id = ?", (user_id,)
        ).fetchall()]
        conv_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM conversations WHERE user_id = ?", (user_id,)
        ).fetchall()]
        if conv_ids:
            placeholders = ",".join("?" * len(conv_ids))
            conn.execute(f"DELETE FROM conversation_usage WHERE conversation_id IN ({placeholders})", conv_ids)
        conn.execute("DELETE FROM conversations WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE conversations SET project_id = NULL WHERE project_id IN "
            "(SELECT id FROM projects WHERE user_id = ?)", (user_id,),
        )
        conn.execute("DELETE FROM projects WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM memories WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM scheduled_tasks WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM notifications WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM prompt_templates WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM doc_chunks WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM attachments WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM token_usage WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM auth_tokens WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM registration_invites WHERE created_by = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    # Remove attachment bytes after the DB commit succeeds.
    if files_to_remove:
        try:
            from pathlib import Path
            upload_dir = Path(get_settings().upload_dir)
            for stored in files_to_remove:
                try:
                    p = (upload_dir / stored).resolve()
                    p.relative_to(upload_dir.resolve())
                    p.unlink(missing_ok=True)
                except (OSError, ValueError):
                    continue
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True}


# ---------- QR device pairing ----------

_PAIR_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no 0/O/1/I/L
_PAIR_TTL_MINUTES = 10


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def _new_pair_code() -> str:
    raw = "".join(secrets.choice(_PAIR_CHARS) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def _pair_base_url(request: Request) -> str:
    configured = (get_app_setting("audit_public_url") or "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")


@router.get("/pair-qr")
def pair_qr(request: Request, user: dict = Depends(current_user),
            user_id: int | None = None):
    """SVG QR encoding {url, one-time pairing code} for the Android app.

    ``user_id`` targets another account and requires admin — used by the
    user-management "pair" button so an admin can enroll a device for a
    user without that user's web session.
    """
    target_id = user.get("id")
    if user_id is not None:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Admin only")
        with get_db() as conn:
            exists = conn.execute("SELECT id FROM users WHERE id = ?",
                                  (user_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="User not found")
        target_id = user_id
    if target_id is None:
        raise HTTPException(status_code=400,
                            detail="Pairing requires a user account (not the legacy admin token)")
    code = _new_pair_code()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO pairing_codes (code_hash, user_id, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (_code_hash(code), target_id, f"+{_PAIR_TTL_MINUTES} minutes"),
        )
    payload = json.dumps({
        "type": "prism-pair", "v": 1,
        "url": _pair_base_url(request), "code": code,
    }, separators=(",", ":"))
    qr = qrcode.QRCode(border=2, box_size=8, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    return Response(content=img.to_string(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


class PairIn(BaseModel):
    code: str = Field(min_length=4, max_length=32)


@router.post("/pair")
def pair(body: PairIn):
    """Exchange a one-time QR pairing code for a session token."""
    code = body.code.strip().upper()
    with get_db() as conn:
        row = conn.execute(
            "SELECT pc.id, pc.user_id, u.username, u.role FROM pairing_codes pc "
            "JOIN users u ON u.id = pc.user_id "
            "WHERE pc.code_hash = ? AND pc.used_at IS NULL "
            "AND pc.expires_at > datetime('now')",
            (_code_hash(code),),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=403, detail="Invalid or expired pairing code")
        conn.execute("UPDATE pairing_codes SET used_at = datetime('now') WHERE id = ?",
                     (row["id"],))
    return {"ok": True, "token": _issue_token(row["user_id"]),
            "user": {"id": row["user_id"], "username": row["username"], "role": row["role"]}}


# ---------- QR login approval ("Prism Defender") ----------

_LOGIN_REQ_TTL_SECONDS = 300


def _login_req_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _sweep_login_requests(conn) -> None:
    conn.execute("DELETE FROM login_requests WHERE expires_at <= datetime('now')")


@router.post("/login-requests")
def create_login_request():
    """Start a QR login approval. Returns id+secret for polling."""
    rid = secrets.token_urlsafe(16)
    secret = secrets.token_urlsafe(24)
    with get_db() as conn:
        _sweep_login_requests(conn)
        conn.execute(
            "INSERT INTO login_requests (id, secret_hash, expires_at) "
            "VALUES (?, ?, datetime('now', ?))",
            (rid, _login_req_hash(secret), f"+{_LOGIN_REQ_TTL_SECONDS} seconds"),
        )
    return {"id": rid, "secret": secret, "expires_in": _LOGIN_REQ_TTL_SECONDS}


@router.get("/login-qr/{rid}")
def login_qr(rid: str):
    """SVG QR the phone scans to approve this login request."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT status FROM login_requests WHERE id = ? AND expires_at > datetime('now')",
            (rid,),
        ).fetchone()
    if not row or row["status"] != "pending":
        raise HTTPException(status_code=404, detail="Login request not found or expired")
    payload = json.dumps({"type": "prism-login", "v": 1, "id": rid},
                         separators=(",", ":"))
    qr = qrcode.QRCode(border=2, box_size=8, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    return Response(content=img.to_string(), media_type="image/svg+xml",
                    headers={"Cache-Control": "no-store"})


class LoginPollIn(BaseModel):
    id: str = Field(min_length=8, max_length=64)
    secret: str = Field(min_length=8, max_length=64)


@router.post("/login-requests/poll")
def poll_login_request(body: LoginPollIn):
    """Web page polls this until the phone approves/denies."""
    with get_db() as conn:
        _sweep_login_requests(conn)
        row = conn.execute(
            "SELECT status, session_token, approver_id FROM login_requests "
            "WHERE id = ? AND secret_hash = ?",
            (body.id, _login_req_hash(body.secret)),
        ).fetchone()
    if not row:
        return {"status": "expired"}
    out = {"status": row["status"]}
    if row["status"] == "approved":
        token = row["session_token"]
        if not token and row["approver_id"]:
            # lazily issue the session token on first poll (avoids nested db conns)
            token = _issue_token(row["approver_id"])
            with get_db() as conn:
                conn.execute(
                    "UPDATE login_requests SET session_token = ? WHERE id = ?",
                    (token, body.id),
                )
        approver = None
        with get_db() as conn:
            u = conn.execute("SELECT username, role FROM users WHERE id = ?",
                             (row["approver_id"],)).fetchone()
        if u:
            approver = {"username": u["username"], "role": u["role"]}
        out["token"] = token
        out["user"] = approver
    return out


@router.get("/login-requests/pending")
def pending_login_requests(user: dict = Depends(current_user)):
    """Pending login approvals visible to the signed-in defender."""
    with get_db() as conn:
        _sweep_login_requests(conn)
        rows = conn.execute(
            "SELECT id, created_at FROM login_requests "
            "WHERE status = 'pending' AND expires_at > datetime('now') "
            "ORDER BY created_at DESC LIMIT 50",
        ).fetchall()
    return {"requests": [{"id": r["id"], "created_at": r["created_at"]} for r in rows]}


def _decide_login_request(rid: str, approve: bool, user: dict) -> dict:
    if user.get("id") is None:
        raise HTTPException(status_code=400,
                            detail="Approval requires a user account")
    with get_db() as conn:
        _sweep_login_requests(conn)
        row = conn.execute(
            "SELECT status FROM login_requests WHERE id = ? AND expires_at > datetime('now')",
            (rid,),
        ).fetchone()
        if not row or row["status"] != "pending":
            raise HTTPException(status_code=409, detail="Request already decided or expired")
        if approve:
            conn.execute(
                "UPDATE login_requests SET status = 'approved', approver_id = ?, "
                "decided_at = datetime('now') WHERE id = ?",
                (user["id"], rid),
            )
        else:
            conn.execute(
                "UPDATE login_requests SET status = 'denied', approver_id = ?, "
                "decided_at = datetime('now') WHERE id = ?",
                (user["id"], rid),
            )
    return {"ok": True, "status": "approved" if approve else "denied"}


@router.post("/login-requests/{rid}/approve")
def approve_login_request(rid: str, user: dict = Depends(current_user)):
    return _decide_login_request(rid, True, user)


@router.post("/login-requests/{rid}/deny")
def deny_login_request(rid: str, user: dict = Depends(current_user)):
    return _decide_login_request(rid, False, user)


