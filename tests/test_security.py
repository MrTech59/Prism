"""Phase 1 security regression tests.

Covers: unauthenticated execution, admin-only tools, MCP permission bypass,
cross-user isolation, brute-force limits, registration controls, SSRF,
path traversal, container hardening, secret exposure, session lifecycle,
privilege escalation, upload validation, CORS/security headers.
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import sys
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

_tmp = tempfile.mkdtemp(prefix="prism-security-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_tmp) / 'test.db'}"
os.environ["UPLOAD_DIR"] = str(Path(_tmp) / "uploads")
os.environ["API_TOKEN"] = "legacy-admin-token"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import get_settings  # noqa: E402
get_settings.cache_clear()
from app.db import get_db, init_db  # noqa: E402
init_db()

from app.main import app  # noqa: E402
from app.security import (  # noqa: E402
    install_log_redaction,
    redact_text,
    safe_relative_workspace_path,
    validate_outbound_url,
)
from app.services import codeexec, coder, rate_limit, audit_scanners  # noqa: E402
from app.services import mcp_manager  # noqa: E402
from app.settings_store import set_app_setting  # noqa: E402

TABLES = (
    "message_attachments", "messages", "conversations", "projects",
    "memories", "scheduled_tasks", "attachments", "notifications",
    "prompt_templates", "doc_chunks", "registration_invites",
    "auth_tokens", "users", "token_usage", "conversation_usage",
    "audit_fixes", "audit_findings", "audit_scans", "audit_jobs",
    "audit_webhook_events", "audit_repos", "app_settings",
)


def _clean_db():
    with get_db() as conn:
        for t in TABLES:
            conn.execute(f"DELETE FROM {t}")


@pytest.fixture(autouse=True)
def clean_state():
    _clean_db()
    rate_limit.reset_all()
    yield
    rate_limit.reset_all()


def _client():
    return TestClient(app)


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _register(c, username, password="password123", **extra):
    return c.post("/auth/register", json={"username": username, "password": password, **extra})


def _admin(c, username="rootadmin"):
    r = _register(c, username)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["user"]["role"] == "admin"
    return d["user"]["id"], d["token"]


def _make_user(c, admin_token, username):
    r = c.post("/auth/users", headers=_h(admin_token), json={
        "username": username, "password": "password123", "role": "user"})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    r = c.post("/auth/login", json={"username": username, "password": "password123"})
    assert r.status_code == 200, r.text
    return uid, r.json()["token"]


# ---------------------------------------------------------------------------
# 1. Unauthenticated shell execution / secure execution defaults
# ---------------------------------------------------------------------------

def test_unauthenticated_execution_and_defaults():
    with _client() as c:
        assert c.post("/chat/completions", json={"message": "run shell"}).status_code == 401
        assert c.post("/mcp/call", json={"name": "run_shell", "arguments": {"command": "id"}}).status_code == 401
        assert c.get("/conversations").status_code == 401

    settings = codeexec._settings()
    assert settings[0] == "docker"
    assert settings[3] == "none"
    assert codeexec.local_execution_approved() is False

    # Direct tool calls without a user or by a regular user are denied.
    result = asyncio.run(codeexec.run_shell("id"))
    assert result.startswith("Permission denied")
    result = asyncio.run(codeexec.run_shell("id", user={"id": 2, "role": "user"}))
    assert result.startswith("Permission denied")
    result = asyncio.run(codeexec.run_code("print(1)", user={"id": 2, "role": "user"}))
    assert result.startswith("Permission denied")

    # Unapproved local backend is rejected even for admins.
    set_app_setting("code_exec_backend", "local")
    admin = {"id": 1, "role": "admin"}
    with pytest.raises(PermissionError):
        codeexec.check_exec_permission(admin)
    result = asyncio.run(codeexec.run_shell("id", user=admin))
    assert result.startswith("Permission denied")
    set_app_setting("code_exec_allow_local", "1")
    with pytest.raises(PermissionError):
        codeexec.check_exec_permission(admin)  # coding_mode is still off
    set_app_setting("coding_mode", "1")
    codeexec.check_exec_permission(admin)
    with pytest.raises(PermissionError):
        codeexec.check_exec_permission({"id": 2, "role": "user"})


# ---------------------------------------------------------------------------
# 2. Ordinary users cannot access admin-only tools/routes
# ---------------------------------------------------------------------------

def test_ordinary_users_cannot_access_admin_tools():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        user_id, user_tok = _make_user(c, admin_tok, "normie")

        for method, path, body in (
            ("get", "/mcp/servers", None),
            ("post", "/mcp/servers", {"name": "x", "transport": "stdio", "command": "true"}),
            ("get", "/mcp/tools", None),
            ("get", "/mcp/permissions", None),
            ("put", f"/mcp/permissions/{user_id}", {"servers": {}}),
            ("get", "/workspace/files", None),
            ("get", "/workspace/file?path=x", None),
            ("get", "/audit/repos", None),
            ("get", "/audit/findings", None),
            ("get", "/audit/jobs", None),
            ("get", "/audit/config", None),
            ("put", "/settings", {"coding_mode": True}),
            ("post", "/settings/browser-mcp/install", None),
            ("post", "/settings/update", None),
            ("get", "/auth/users", None),
            ("post", "/auth/users", {"username": "x2", "password": "password123"}),
            ("post", "/auth/invites", {}),
            ("get", "/auth/invites", None),
            ("post", f"/auth/users/{admin_id}/reset-password", {"password": "newpass123"}),
            ("post", f"/auth/users/{admin_id}/revoke-sessions", None),
            ("delete", f"/auth/users/{admin_id}", None),
            ("get", "/settings/docker-images", None),
            ("post", "/settings/models/rescan", None),
            ("get", "/settings/browser-mcp", None),
        ):
            kwargs = {"headers": _h(user_tok)}
            if body is not None:
                kwargs["json"] = body
            r = getattr(c, method)(path, **kwargs)
            assert r.status_code == 403, f"{method} {path} -> {r.status_code} {r.text}"

        # An ordinary user cannot run autonomous coding tools.
        result = asyncio.run(coder.delegate("do things", user={"id": user_id, "role": "user"}))
        assert result.startswith("Permission denied")
        set_app_setting("coding_mode", "1")
        assert codeexec.tools_available_for({"id": user_id, "role": "user"}) is False
        assert codeexec.tools_available_for({"id": admin_id, "role": "admin"}) is True

        # Admin still has access (and path validation still rejects traversal).
        assert c.get("/mcp/servers", headers=_h(admin_tok)).status_code == 200
        assert c.get("/workspace/files", params={"path": ".."},
                     headers=_h(admin_tok)).status_code == 400


# ---------------------------------------------------------------------------
# 3. MCP permissions, tool policies, redaction, SSRF
# ---------------------------------------------------------------------------

class FakeTool:
    def __init__(self, name, read_only=False):
        self.name = name
        self.description = f"{name} description"
        self.inputSchema = {"type": "object", "properties": {}}
        self.annotations = SimpleNamespace(readOnlyHint=read_only)


class FakeSession:
    def __init__(self):
        self.tools = [
            FakeTool("read_tool"),
            FakeTool("write_tool"),
            FakeTool("blocked_tool"),
            FakeTool("annotated_read", read_only=True),
            FakeTool("annotated_write", read_only=False),
        ]

    async def initialize(self):
        return None

    async def list_tools(self):
        return SimpleNamespace(tools=self.tools)

    async def call_tool(self, name, arguments):
        return SimpleNamespace(
            content=[SimpleNamespace(text=f"called {name}")],
            isError=False,
        )


def _save_fake_mcp_server():
    mcp_manager.save_servers([{
        "name": "fake",
        "transport": "http",
        "enabled": True,
        "url": "https://93.184.216.34/mcp",
        "allow_local_network": False,
        "headers": {"Authorization": "Bearer mcp-super-secret-header"},
        "env": {"MCP_ENV_SECRET": "mcp-super-secret-env"},
        "tool_permissions": {
            "read_tool": "read",
            "write_tool": "write",
            "blocked_tool": "blocked",
        },
    }])


@asynccontextmanager
async def _fake_connect(server):
    yield FakeSession()


def test_mcp_permission_bypass_and_tool_policies(monkeypatch):
    monkeypatch.setattr(mcp_manager, "_connect", _fake_connect)
    _save_fake_mcp_server()
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        user_id, user_tok = _make_user(c, admin_tok, "mcpuser")
        user = {"id": user_id, "role": "user", "username": "mcpuser"}
        admin = {"id": admin_id, "role": "admin", "username": "rootadmin"}

        # No grant: regular user denied; direct API also 403.
        res = asyncio.run(mcp_manager.call_tool("fake__read_tool", {}, user=user))
        assert res["ok"] is False and res.get("code") == "forbidden"
        r = c.post("/mcp/call", headers=_h(user_tok), json={"name": "fake__read_tool", "arguments": {}})
        assert r.status_code == 403

        # Admin grants read: read-only tools allowed, write tools denied.
        r = c.put(f"/mcp/permissions/{user_id}", headers=_h(admin_tok),
                  json={"servers": {"fake": "read"}})
        assert r.status_code == 200, r.text
        res = asyncio.run(mcp_manager.call_tool("fake__read_tool", {}, user=user))
        assert res["ok"] and "read_tool" in res["content"]
        res = asyncio.run(mcp_manager.call_tool("fake__annotated_read", {}, user=user))
        assert res["ok"]
        res = asyncio.run(mcp_manager.call_tool("fake__write_tool", {}, user=user))
        assert not res["ok"] and res.get("code") == "forbidden"
        res = asyncio.run(mcp_manager.call_tool("fake__annotated_write", {}, user=user))
        assert not res["ok"]
        # Admin is still blocked from explicitly blocked tools.
        res = asyncio.run(mcp_manager.call_tool("fake__blocked_tool", {}, user=admin))
        assert not res["ok"] and res.get("code") == "forbidden"

        # openai_tools with read grant only exposes read-classified tools.
        tools_read = asyncio.run(mcp_manager.openai_tools(user))
        names = {t["function"]["name"] for t in tools_read}
        assert "fake__read_tool" in names
        assert "fake__annotated_read" in names
        assert "fake__write_tool" not in names
        assert "fake__blocked_tool" not in names
        assert "fake__annotated_write" not in names

        # Admin grants write: write allowed, blocked still denied.
        c.put(f"/mcp/permissions/{user_id}", headers=_h(admin_tok),
              json={"servers": {"fake": "write"}})
        res = asyncio.run(mcp_manager.call_tool("fake__write_tool", {}, user=user))
        assert res["ok"]
        res = asyncio.run(mcp_manager.call_tool("fake__blocked_tool", {}, user=user))
        assert not res["ok"]

        # Tool names without a server separator cannot fall back to a server.
        res = asyncio.run(mcp_manager.call_tool("run_shell", {}, user=user))
        assert res["ok"] is False
        # Unknown/unpermitted server via API is rejected.
        r = c.post("/mcp/call", headers=_h(user_tok), json={"name": "other__x", "arguments": {}})
        assert r.status_code in (403, 404)


def test_mcp_credentials_never_returned_and_redacted(monkeypatch):
    _save_fake_mcp_server()
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        r = c.get("/mcp/servers", headers=_h(admin_tok))
        assert r.status_code == 200
        text = r.text
        assert "mcp-super-secret-header" not in text
        assert "mcp-super-secret-env" not in text
        assert "Bearer " not in text
        server = r.json()["servers"][0]
        assert server["has_headers"] is True
        assert "Authorization" in server["header_names"]
        assert server["has_env"] is True
        assert "MCP_ENV_SECRET" in server["env_keys"]

        # Stdio servers get a minimal env, never Prism's secrets.
        env = mcp_manager._minimal_stdio_env({"env": {"FOO": "bar"}})
        assert env.get("FOO") == "bar"
        assert "API_TOKEN" not in env
        assert "NIM_API_KEY" not in env
        assert "TELEGRAM_BOT_TOKEN" not in env

        # Errors redact configured credentials.
        server = mcp_manager.load_servers()[0]
        err = mcp_manager._safe_error(
            RuntimeError("Authorization: Bearer mcp-super-secret-header failed"), server)
        assert "mcp-super-secret-header" not in err
        assert "REDACTED" in err

        # Redaction helper + log filter.
        clean = redact_text("token=abc123&api_key=supersecret Authorization: Bearer xyzxyzxyzxyz")
        assert "abc123" not in clean and "supersecret" not in clean and "xyzxyzxyzxyz" not in clean
        install_log_redaction()


def test_mcp_url_ssrf_and_validation():
    with pytest.raises(ValueError):
        validate_outbound_url("http://127.0.0.1/mcp")
    with pytest.raises(ValueError):
        validate_outbound_url("http://localhost:8812/mcp")
    with pytest.raises(ValueError):
        validate_outbound_url("http://10.0.0.5/mcp")
    with pytest.raises(ValueError):
        validate_outbound_url("http://169.254.169.254/latest/meta-data", allow_private=True)
    with pytest.raises(ValueError):
        validate_outbound_url("http://metadata.google.internal/", allow_private=True)
    with pytest.raises(ValueError):
        validate_outbound_url("ftp://93.184.216.34/mcp")
    with pytest.raises(ValueError):
        validate_outbound_url("http://user:pass@93.184.216.34/mcp")
    assert validate_outbound_url("https://93.184.216.34/mcp") == "https://93.184.216.34/mcp"
    assert validate_outbound_url("http://127.0.0.1:8812/mcp", allow_private=True)

    with _client() as c:
        admin_id, admin_tok = _admin(c)
        for body, expected in (
            ({"name": "local", "transport": "http", "url": "http://127.0.0.1:8812/mcp"}, 400),
            ({"name": "meta", "transport": "http", "url": "http://169.254.169.254/latest/meta-data",
              "allow_local_network": True}, 400),
            ({"name": "bad", "transport": "http", "url": "ftp://93.184.216.34/mcp"}, 400),
        ):
            r = c.post("/mcp/servers", headers=_h(admin_tok), json=body)
            assert r.status_code == expected, r.text
        ok = c.post("/mcp/servers", headers=_h(admin_tok), json={
            "name": "localok", "transport": "http",
            "url": "http://127.0.0.1:8812/mcp", "allow_local_network": True})
        assert ok.status_code == 200, ok.text

        # OAuth start rejects hostile callback origins before any network I/O.
        r = c.post("/mcp/servers/localok/oauth/start", headers=_h(admin_tok),
                   json={"origin": "javascript:alert(1)"})
        assert r.status_code == 400
        r = c.post("/mcp/servers/localok/oauth/start", headers=_h(admin_tok),
                   json={"origin": "https://user:pass@example.com"})
        assert r.status_code == 400


def test_mcp_oauth_callback_escapes_error():
    with _client() as c:
        r = c.get("/mcp/oauth/callback", params={"error": "<script>alert(1)</script>"})
        assert r.status_code == 400
        assert "<script>" not in r.text
        assert "&lt;script&gt;" in r.text


# ---------------------------------------------------------------------------
# 4-7. Cross-user isolation
# ---------------------------------------------------------------------------

def test_cross_user_conversation_isolation():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        a_id, a_tok = _make_user(c, admin_tok, "alice")
        b_id, b_tok = _make_user(c, admin_tok, "bob")
        cid = c.post("/conversations", headers=_h(a_tok)).json()["id"]
        with get_db() as conn:
            mid = conn.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'alice secret')",
                (cid,)).lastrowid
        for method, path, body in (
            ("get", f"/conversations/{cid}", None),
            ("patch", f"/conversations/{cid}", {"title": "pwn"}),
            ("delete", f"/conversations/{cid}", None),
            ("get", f"/chat/{cid}/messages", None),
            ("get", f"/conversations/{cid}/usage", None),
            ("get", f"/conversations/{cid}/export", None),
            ("post", f"/chat/{cid}/regenerate", {}),
            ("post", f"/chat/{cid}/fork", {"message_id": mid}),
            ("post", "/chat/completions", {"conversation_id": cid, "message": "hi"}),
        ):
            kwargs = {"headers": _h(b_tok)}
            if body is not None:
                kwargs["json"] = body
            r = getattr(c, method)(path, **kwargs)
            assert r.status_code in (403, 404), f"{method} {path} -> {r.status_code}"
        assert "alice secret" not in c.get("/conversations/search",
                                          params={"q": "alice secret"},
                                          headers=_h(b_tok)).text
        # Owner can still access.
        assert c.get(f"/conversations/{cid}", headers=_h(a_tok)).status_code == 200


def _upload_png(c, token, filename="pic.png"):
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    return c.post("/uploads", headers=_h(token),
                  files={"file": (filename, data, "image/png")})


def test_cross_user_file_access_and_upload_validation():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        a_id, a_tok = _make_user(c, admin_tok, "filealice")
        b_id, b_tok = _make_user(c, admin_tok, "filebob")

        up = _upload_png(c, a_tok)
        assert up.status_code == 201, up.text
        att_id = up.json()["id"]
        assert c.get(f"/uploads/{att_id}/file", headers=_h(a_tok)).status_code == 200
        assert c.get(f"/uploads/{att_id}/file", headers=_h(b_tok)).status_code == 404
        assert c.get(f"/uploads/{att_id}/file", params={"token": b_tok}).status_code == 404
        assert c.get(f"/uploads/{att_id}/file", params={"token": a_tok}).status_code == 200
        # Query-string tokens are not accepted for normal API calls.
        assert c.get("/conversations", params={"token": a_tok}).status_code == 401
        assert c.post(f"/uploads/index/{att_id}", headers=_h(b_tok)).status_code == 404
        assert c.delete(f"/uploads/index/{att_id}", headers=_h(b_tok)).status_code == 404
        assert all(x["id"] != att_id for x in c.get("/uploads", headers=_h(b_tok)).json())
        # B cannot attach A's file to a chat.
        r = c.post("/chat/completions", headers=_h(b_tok),
                   json={"message": "hi", "attachments": [att_id]})
        assert r.status_code == 404

        # Upload validation: fake image rejected; text served as attachment, not rendered.
        fake = c.post("/uploads", headers=_h(a_tok),
                      files={"file": ("evil.png", b"<script>alert(1)</script>", "image/png")})
        assert fake.status_code == 400
        html = c.post("/uploads", headers=_h(a_tok),
                      files={"file": ("../../evil.html", b"<script>alert(1)</script>", "text/html")})
        assert html.status_code == 201, html.text
        body = html.json()
        assert body["filename"] == "evil.html"
        assert body["mime"] == "text/plain"
        with get_db() as conn:
            stored = conn.execute("SELECT stored_name FROM attachments WHERE id = ?",
                                  (body["id"],)).fetchone()["stored_name"]
        assert ".." not in stored and "/" not in stored and stored.endswith(".txt")
        r = c.get(f"/uploads/{body['id']}/file", headers=_h(a_tok))
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/octet-stream")
        assert "attachment" in r.headers.get("content-disposition", "")
        assert r.headers["x-content-type-options"] == "nosniff"

        # Empty/binary text rejected.
        r = c.post("/uploads", headers=_h(a_tok),
                   files={"file": ("x.txt", b"\x00\x01binary\x00", "text/plain")})
        assert r.status_code == 400


def test_cross_user_memory_and_schedule_isolation():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        a_id, a_tok = _make_user(c, admin_tok, "memalice")
        b_id, b_tok = _make_user(c, admin_tok, "membob")
        c.post("/memory", headers=_h(a_tok), json={"content": "alice likes tea"})
        mems = c.get("/memory", headers=_h(a_tok)).json()["memories"]
        assert len(mems) == 1
        assert c.get("/memory", headers=_h(b_tok)).json()["memories"] == []
        assert c.delete(f"/memory/{mems[0]['id']}", headers=_h(b_tok)).status_code == 404

        tid = c.post("/schedule", headers=_h(a_tok), json={
            "prompt": "alice task", "schedule_type": "interval", "schedule_value": "60"}).json()["id"]
        assert c.get("/schedule", headers=_h(b_tok)).json()["tasks"] == []
        assert c.patch(f"/schedule/{tid}", headers=_h(b_tok),
                       json={"enabled": False}).status_code == 404
        assert c.delete(f"/schedule/{tid}", headers=_h(b_tok)).status_code == 404
        assert c.patch(f"/schedule/{tid}", headers=_h(a_tok),
                       json={"enabled": False}).status_code == 200


# ---------------------------------------------------------------------------
# 8-9. Brute-force protection and registration controls
# ---------------------------------------------------------------------------

def test_login_bruteforce_rate_limit():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        _make_user(c, admin_tok, "victim")
        for _ in range(5):
            r = c.post("/auth/login", json={"username": "victim", "password": "wrongpass1"})
            assert r.status_code == 401
        r = c.post("/auth/login", json={"username": "victim", "password": "wrongpass1"})
        assert r.status_code == 429
        assert "retry-after" in r.headers
        # Lockout also stops a correct password until the window expires.
        r = c.post("/auth/login", json={"username": "victim", "password": "password123"})
        assert r.status_code == 429
        rate_limit.reset_all()
        r = c.post("/auth/login", json={"username": "victim", "password": "password123"})
        assert r.status_code == 200


def test_registration_controls_and_invites():
    with _client() as c:
        # First account is always allowed, even when registration is closed.
        set_app_setting("auth_registration_mode", "closed")
        first = _register(c, "firstadmin")
        assert first.status_code == 200 and first.json()["user"]["role"] == "admin"
        admin_tok = first.json()["token"]
        r = _register(c, "second", role="admin")
        assert r.status_code == 403

        # Invite-only mode requires a valid single-use admin invitation.
        r = c.put("/settings", headers=_h(admin_tok), json={"registration_mode": "invite"})
        assert r.status_code == 200
        assert c.get("/settings", headers=_h(admin_tok)).json()["registration_open"] is False
        assert _register(c, "nocode").status_code == 403
        assert _register(c, "badcode", invite_code="nope").status_code == 403
        inv = c.post("/auth/invites", headers=_h(admin_tok), json={"expires_hours": 24})
        assert inv.status_code == 201
        code = inv.json()["code"]
        assert c.get("/auth/invites", headers=_h(admin_tok)).text.find(code) == -1
        r = _register(c, "invited", invite_code=code, role="admin")
        assert r.status_code == 200, r.text
        assert r.json()["user"]["role"] == "user"  # role injection ignored
        assert _register(c, "reuse", invite_code=code).status_code == 403

        # Revoked invite cannot be used.
        inv2 = c.post("/auth/invites", headers=_h(admin_tok), json={}).json()
        assert c.delete(f"/auth/invites/{inv2['id']}", headers=_h(admin_tok)).status_code == 200
        assert _register(c, "revoked", invite_code=inv2["code"]).status_code == 403

        # Open mode and legacy auth_registration_open=0 mapping.
        c.put("/settings", headers=_h(admin_tok), json={"registration_open": True})
        assert _register(c, "openuser").status_code == 200
        with get_db() as conn:
            conn.execute("DELETE FROM app_settings WHERE key = 'auth_registration_mode'")
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('auth_registration_open', '0') "
                "ON CONFLICT(key) DO UPDATE SET value = '0'"
            )
        assert _register(c, "legacyclosed").status_code == 403


def test_registration_role_escalation_ignored():
    with _client() as c:
        admin = _register(c, "boss", role="admin").json()
        assert admin["user"]["role"] == "admin"
        r = _register(c, "sneaky", role="admin")
        assert r.status_code == 200
        assert r.json()["user"]["role"] == "user"
        tok = r.json()["token"]
        assert c.get("/auth/me", headers=_h(tok)).json()["user"]["role"] == "user"
        assert c.get("/auth/users", headers=_h(tok)).status_code == 403


# ---------------------------------------------------------------------------
# 10-11. SSRF, path traversal, workspace/container hardening
# ---------------------------------------------------------------------------

def test_path_traversal_rejections():
    for bad in ("../etc/passwd", "foo/../../etc", "/%2e%2e/x", "a\\..\\b"):
        with pytest.raises(ValueError):
            safe_relative_workspace_path(bad)
    assert safe_relative_workspace_path("/etc/passwd") == "etc/passwd"

    with _client() as c:
        admin_id, admin_tok = _admin(c)
        r = c.get("/workspace/file", params={"path": "../../etc/passwd"}, headers=_h(admin_tok))
        assert r.status_code == 400
        r = c.get("/workspace/files", params={"path": "../.."}, headers=_h(admin_tok))
        assert r.status_code == 400
        r = c.get("/workspace/file", params={"path": "/etc/passwd"}, headers=_h(admin_tok))
        # absolute-looking paths are normalized beneath the workspace root,
        # never resolved against the host root
        assert r.status_code in (200, 404)

    # Coder absolute path injection and traversal are rejected.
    for bad in ("/opt/prism-coder/x; rm -rf /", "/opt/prism-coder/../etc",
                "/opt/prism-coder/-x --privileged", "/etc"):
        with pytest.raises(ValueError):
            coder._host_dir(bad)
    with pytest.raises(ValueError):
        codeexec.validate_workspace_root("../workspace")
    with pytest.raises(ValueError):
        codeexec.validate_image_ref("img; rm -rf /")


def test_container_hardening_flags():
    with get_db():
        pass
    assert codeexec._container_user() == "1000:1000"
    set_app_setting("code_exec_user", "0:0")
    assert codeexec._container_user() == "1000:1000"  # root is never accepted

    cmd = codeexec._docker_cmd("prism-dev:latest", "none", "bash -s")
    for flag in ("--cap-drop ALL", "--security-opt no-new-privileges",
                 "--pids-limit 256", "--memory 1g", "--cpus 1",
                 "--user 1000:1000", "--network none", "/workspace"):
        assert flag in cmd, flag
    assert "docker.sock" not in cmd
    assert "--privileged" not in cmd

    argv = codeexec._docker_argv("/opt/prism-workspace", "1000:1000",
                                 "prism-dev:latest", "none", ["bash", "-s"])
    volumes = [argv[i + 1] for i, v in enumerate(argv) if v == "--volume"]
    assert volumes == ["/opt/prism-workspace:/workspace:rw"]
    assert argv[argv.index("--user") + 1] == "1000:1000"

    # Per-user workspaces keep regular accounts out of the shared root.
    ws = codeexec._workspace_for_user({"id": 42, "role": "user"})
    assert ws == "/opt/prism-workspace/users/42"

    coder_argv = coder._coder_docker_argv(
        "/opt/prism-coder/proj", "prism-dev:latest", "vllm", "model-x", "dGFzaw==")
    joined = " ".join(coder_argv)
    for flag in ("--cap-drop ALL", "--security-opt no-new-privileges",
                 "--user 1000:1000", "--memory 3g", "--cpus 1.5",
                 "--pids-limit 512", "/work"):
        assert flag in joined, flag
    assert "docker.sock" not in joined
    assert "--privileged" not in joined
    volumes = [coder_argv[i + 1] for i, v in enumerate(coder_argv) if v == "--volume"]
    assert volumes == ["/opt/prism-coder/proj:/work:rw"]

    audit = audit_scanners._docker_argv("/src/repo", "/out/job", "none", "echo hi")
    joined = " ".join(audit)
    assert "--user 1000:1000" in joined and "--cap-drop ALL" in joined
    assert "--pids-limit 256" in joined and "--user 1000:1000" in joined
    assert "docker.sock" not in joined


# ---------------------------------------------------------------------------
# 12. Upload/file security & API headers/CORS (part of API hardening)
# ---------------------------------------------------------------------------

def test_security_headers_and_explicit_cors():
    with _client() as c:
        r = c.get("/health")
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "SAMEORIGIN"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert "content-security-policy" in r.headers
        assert r.headers.get("access-control-allow-origin") != "*"

        evil = c.options("/auth/login", headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        })
        assert evil.headers.get("access-control-allow-origin") != "https://evil.example"
        allowed = c.options("/auth/login", headers={
            "Origin": "http://localhost:8080",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        })
        assert allowed.headers.get("access-control-allow-origin") == "http://localhost:8080"


# ---------------------------------------------------------------------------
# 13. Secrets not exposed in API responses/errors/logs
# ---------------------------------------------------------------------------

def test_settings_do_not_expose_secrets_and_approval_gate():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        user_id, user_tok = _make_user(c, admin_tok, "settingsuser")
        # Secure defaults.
        s = c.get("/settings", headers=_h(admin_tok)).json()
        assert s["code_exec_backend"] == "docker"
        assert s["code_exec_network"] == "none"
        assert s["coding_mode"] is False
        assert s["unrestricted_execution_approved"] is False
        # Non-admin does not see host/config details that aren't needed.
        s_user = c.get("/settings", headers=_h(user_tok)).json()
        assert s_user["code_exec_host"] is None

        # Local execution needs explicit approval.
        r = c.put("/settings", headers=_h(admin_tok), json={"code_exec_backend": "local"})
        assert r.status_code == 400
        r = c.put("/settings", headers=_h(admin_tok),
                  json={"code_exec_backend": "local", "approve_unrestricted_execution": True})
        assert r.status_code == 200, r.text
        s = c.get("/settings", headers=_h(admin_tok)).json()
        assert s["code_exec_backend"] == "local" and s["unrestricted_execution_approved"] is True
        # Switching back to Docker clears approval.
        r = c.put("/settings", headers=_h(admin_tok), json={"code_exec_backend": "docker"})
        assert r.status_code == 200
        s = c.get("/settings", headers=_h(admin_tok)).json()
        assert s["unrestricted_execution_approved"] is False
        assert c.put("/settings", headers=_h(admin_tok),
                     json={"code_exec_backend": "local"}).status_code == 400

        # Secret fields are write-only and never echoed.
        r = c.put("/settings", headers=_h(admin_tok),
                  json={"api_token": "super-secret-api-token-123",
                        "github_token": "ghp_abcdefghijklmnopqrstuvwxyz0123",
                        "api_key": "nvapi-secret-key-value"})
        assert r.status_code == 200, r.text
        s_text = c.get("/settings", headers=_h(admin_tok)).text
        for secret in ("super-secret-api-token-123", "ghp_abcdefghijklmnopqrstuvwxyz0123",
                       "nvapi-secret-key-value"):
            assert secret not in s_text
        assert c.put("/settings", headers=_h(admin_tok),
                     json={"api_token": "short"}).status_code == 400

        # Validation errors do not echo raw password values.
        r = c.post("/auth/register", json={"username": "validuser", "password": "short"})
        assert r.status_code == 400 and "short" not in r.text.lower()
        r = c.post("/auth/login", json={"username": "x", "password": 123})
        assert r.status_code == 422
        assert "123" not in r.text


def test_unhandled_errors_do_not_leak_details(monkeypatch):
    import app.routers.settings as settings_mod
    monkeypatch.setattr(settings_mod, "_git_version",
                        lambda: (_ for _ in ()).throw(RuntimeError("super-secret-internal-detail")))
    with TestClient(app, raise_server_exceptions=False) as c:
        admin_id, admin_tok = _admin(c)
        r = c.get("/settings", headers=_h(admin_tok))
        assert r.status_code == 500
        assert "super-secret-internal-detail" not in r.text
        assert r.json()["detail"] == "Internal server error"


def test_log_redaction_filter(caplog):
    install_log_redaction()
    log = logging.getLogger("uvicorn.error")
    with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
        log.error("request failed Authorization: Bearer supersecret-token-abcdef token=querysecret123")
    assert "supersecret-token-abcdef" not in caplog.text
    assert "querysecret123" not in caplog.text
    assert "REDACTED" in caplog.text


# ---------------------------------------------------------------------------
# 14. Session lifecycle / token storage
# ---------------------------------------------------------------------------

def test_legacy_plaintext_tokens_migrate_to_hashes():
    """Existing plaintext auth_tokens rows survive the schema upgrade."""
    raw_token = "legacy-account-session-token"
    with get_db() as conn:
        conn.execute("DROP TABLE auth_tokens")
        conn.execute("""
            CREATE TABLE auth_tokens (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        cur = conn.execute(
            "INSERT INTO users (username, pass_hash, role) VALUES ('legacyuser', 'x$y', 'user')")
        conn.execute(
            "INSERT INTO auth_tokens (token, user_id) VALUES (?, ?)",
            (raw_token, cur.lastrowid))
    from app.db import init_db
    init_db()
    with get_db() as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(auth_tokens)")]
        assert "token_hash" in cols and "expires_at" in cols
        rows = conn.execute("SELECT * FROM auth_tokens").fetchall()
        assert len(rows) == 1
        assert rows[0]["token_hash"] == hashlib.sha256(raw_token.encode()).hexdigest()
        assert raw_token not in str(dict(rows[0]))
    with _client() as c:
        r = c.get("/auth/me", headers=_h(raw_token))
        assert r.status_code == 200 and r.json()["user"]["username"] == "legacyuser"
        assert c.post("/auth/logout", headers=_h(raw_token)).status_code == 200
        assert c.get("/auth/me", headers=_h(raw_token)).status_code == 401


def test_session_storage_expiry_and_revocation():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        user_id, user_tok = _make_user(c, admin_tok, "sessuser")
        with get_db() as conn:
            rows = conn.execute("SELECT * FROM auth_tokens WHERE user_id = ?", (user_id,)).fetchall()
            assert rows
            assert all(r["token_hash"] != user_tok for r in rows)
            assert any(r["token_hash"] == hashlib.sha256(user_tok.encode()).hexdigest() for r in rows)
            assert all(user_tok not in str(dict(r)) for r in rows)
            assert rows[0]["expires_at"]

        # Multiple sessions, list/revoke.
        tok2 = c.post("/auth/login", json={"username": "sessuser", "password": "password123"}).json()["token"]
        sessions = c.get("/auth/sessions", headers=_h(user_tok)).json()["sessions"]
        assert len(sessions) == 2
        assert sum(1 for s in sessions if s["current"]) == 1
        other = next(s for s in sessions if not s["current"])
        assert c.delete(f"/auth/sessions/{other['id']}", headers=_h(user_tok)).status_code == 200
        assert c.get("/auth/me", headers=_h(tok2)).status_code == 401
        assert c.get("/auth/me", headers=_h(user_tok)).status_code == 200

        # Logout revokes the presented token.
        assert c.post("/auth/logout", headers=_h(user_tok)).status_code == 200
        assert c.get("/auth/me", headers=_h(user_tok)).status_code == 401

        # Password change revokes all other sessions, keeps current.
        tok1 = c.post("/auth/login", json={"username": "sessuser", "password": "password123"}).json()["token"]
        tok2 = c.post("/auth/login", json={"username": "sessuser", "password": "password123"}).json()["token"]
        r = c.post("/auth/change-password", headers=_h(tok1), json={
            "current_password": "password123", "new_password": "newpass123"})
        assert r.status_code == 200
        assert c.get("/auth/me", headers=_h(tok2)).status_code == 401
        assert c.get("/auth/me", headers=_h(tok1)).status_code == 200

        # Admin can revoke a user's sessions; reset password does too.
        tok3 = c.post("/auth/login", json={"username": "sessuser", "password": "newpass123"}).json()["token"]
        assert c.post(f"/auth/users/{user_id}/revoke-sessions",
                      headers=_h(admin_tok)).status_code == 200
        assert c.get("/auth/me", headers=_h(tok3)).status_code == 401
        tok4 = c.post("/auth/login", json={"username": "sessuser", "password": "newpass123"}).json()["token"]
        assert c.post(f"/auth/users/{user_id}/reset-password", headers=_h(admin_tok),
                      json={"password": "resetpass123"}).status_code == 200
        assert c.get("/auth/me", headers=_h(tok4)).status_code == 401

        # Expired sessions are rejected.
        tok5 = c.post("/auth/login", json={"username": "sessuser", "password": "resetpass123"}).json()["token"]
        with get_db() as conn:
            conn.execute("UPDATE auth_tokens SET expires_at = datetime('now', '-1 hour') "
                         "WHERE token_hash = ?", (hashlib.sha256(tok5.encode()).hexdigest(),))
        assert c.get("/auth/me", headers=_h(tok5)).status_code == 401

        # The old default legacy token "changeme" is not accepted.
        assert c.get("/conversations", headers=_h("changeme")).status_code == 401
        assert c.get("/conversations", headers=_h("legacy-admin-token")).status_code == 200


# ---------------------------------------------------------------------------
# 15. Administrator privilege escalation / last-admin protection
# ---------------------------------------------------------------------------

def test_admin_privilege_escalation_blocked():
    with _client() as c:
        admin_id, admin_tok = _admin(c)
        user_id, user_tok = _make_user(c, admin_tok, "lowpriv")

        # No endpoint lets a user grant themselves admin or touch other accounts.
        assert c.put("/settings", headers=_h(user_tok),
                     json={"registration_mode": "open"}).status_code == 403
        assert c.post("/auth/users", headers=_h(user_tok),
                      json={"username": "eviladmin", "password": "password123", "role": "admin"}).status_code == 403
        assert c.post(f"/auth/users/{user_id}/reset-password", headers=_h(user_tok),
                      json={"password": "hijacked123"}).status_code == 403
        assert c.delete(f"/auth/users/{admin_id}", headers=_h(user_tok)).status_code == 403
        assert c.get("/auth/me", headers=_h(user_tok)).json()["user"]["role"] == "user"

        # Cannot delete self or the last admin.
        assert c.delete(f"/auth/users/{admin_id}", headers=_h(admin_tok)).status_code == 400
        assert c.delete(f"/auth/users/{admin_id}", headers=_h("legacy-admin-token")).status_code == 400
        # Second admin can be created by an admin, then removed by the first;
        # the first remains protected as the last admin.
        r = c.post("/auth/users", headers=_h(admin_tok), json={
            "username": "admin2", "password": "password123", "role": "admin"})
        assert r.status_code == 201
        admin2_id = r.json()["id"]
        assert c.delete(f"/auth/users/{admin2_id}", headers=_h(admin_tok)).status_code == 200
        assert c.delete(f"/auth/users/{admin_id}", headers=_h("legacy-admin-token")).status_code == 400


# ---------------------------------------------------------------------------
# Browser MCP header-only authentication
# ---------------------------------------------------------------------------

def test_browser_mcp_requires_authorization_header_not_query_token(monkeypatch):
    import importlib
    import sys
    import types
    # browser_mcp/server.py imports Playwright; stub it so this pure ASGI auth
    # test runs without the optional browser dependency.
    if "browser_mcp.server" not in sys.modules:
        pw_pkg = types.ModuleType("playwright")
        pw_api = types.ModuleType("playwright.async_api")
        pw_api.async_playwright = lambda: None
        pw_api.TimeoutError = Exception
        pw_pkg.async_api = pw_api
        monkeypatch.setitem(sys.modules, "playwright", pw_pkg)
        monkeypatch.setitem(sys.modules, "playwright.async_api", pw_api)
    server = importlib.import_module("browser_mcp.server")
    monkeypatch.setattr(server, "BROWSER_MCP_TOKEN", "browser-secret-token")

    async def _call(headers, query):
        downstream = []
        sent = []

        async def app(scope, receive, send):
            downstream.append(scope)

        async def receive():
            return {"type": "http.request"}

        async def send(message):
            sent.append(message)

        mw = server.BearerAuthMiddleware(app)
        scope = {
            "type": "http", "method": "POST", "path": "/mcp",
            "headers": headers, "query_string": query,
        }
        await mw(scope, receive, send)
        return downstream, sent, scope

    # Query-string token is ignored and stripped before logging/app code.
    downstream, sent, scope = asyncio.run(_call([], b"token=browser-secret-token"))
    assert downstream == []
    assert sent and sent[0]["status"] == 401
    assert scope["query_string"] == b""

    # Wrong / missing header rejected; valid Bearer header accepted (any case).
    downstream, sent, _ = asyncio.run(_call(
        [(b"authorization", b"Bearer wrong-token")], b""))
    assert downstream == [] and sent[0]["status"] == 401
    downstream, sent, _ = asyncio.run(_call(
        [(b"authorization", b"bearer browser-secret-token")], b"token=ignored"))
    assert len(downstream) == 1 and sent == []


# ---------------------------------------------------------------------------
# Installer / systemd static security regression
# ---------------------------------------------------------------------------

def test_installer_and_systemd_run_unprivileged():
    root = Path(__file__).resolve().parent.parent
    ai_unit = (root / "systemd" / "ai-server.service").read_text(encoding="utf-8")
    browser_unit = (root / "systemd" / "prism-browser.service").read_text(encoding="utf-8")
    assert "User=prism" in ai_unit and "User=root" not in ai_unit
    assert "NoNewPrivileges=true" in ai_unit
    assert "ProtectSystem=strict" in ai_unit
    assert "User=prism-browser" in browser_unit and "User=root" not in browser_unit
    install = (root / "install.sh").read_text(encoding="utf-8")
    assert '"coding_mode": "0"' in install
    assert '"code_exec_backend": "docker"' in install
    assert '"code_exec_network": "none"' in install
    assert "useradd --system" in install
    assert 'Password  : ${TOKEN_VAL}' not in install
    assert "AUTH_REGISTRATION_MODE=invite" in (root / ".env.example").read_text(encoding="utf-8")
