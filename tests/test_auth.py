"""Tests for multi-user accounts: registration, login, scoping, admin gating.

Run: python -m pytest tests/test_auth.py -v
"""

import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="prism-auth-test-")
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

TABLES = ("conversations", "projects", "memories", "scheduled_tasks",
          "attachments", "users", "auth_tokens", "registration_invites",
          "audit_fixes", "audit_findings", "audit_jobs", "audit_repos",
          "notifications", "prompt_templates", "token_usage", "conversation_usage",
          "pairing_codes", "login_requests")


def _clean():
    with get_db() as conn:
        for t in TABLES:
            conn.execute(f"DELETE FROM {t}")
        # These legacy tests exercise open registration; production installs
        # seed invite-only via .env.example.
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('auth_registration_mode', 'open') "
            "ON CONFLICT(key) DO UPDATE SET value = 'open'"
        )


def _client():
    return TestClient(app)


def _register(c, username, password="password123"):
    r = c.post("/auth/register", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def test_first_user_is_admin():
    _clean()
    with _client() as c:
        d = _register(c, "firstadmin")
        assert d["user"]["role"] == "admin"
        r = c.get("/auth/me", headers=_h(d["token"]))
        assert r.json()["user"]["username"] == "firstadmin"


def test_second_user_is_regular():
    _clean()
    with _client() as c:
        _register(c, "boss")
        d = _register(c, "regular")
        assert d["user"]["role"] == "user"


def test_login_and_bad_password():
    _clean()
    with _client() as c:
        _register(c, "alice")
        ok = c.post("/auth/login", json={"username": "alice", "password": "password123"})
        assert ok.status_code == 200 and ok.json()["token"]
        bad = c.post("/auth/login", json={"username": "alice", "password": "wrongpass1"})
        assert bad.status_code == 401
        missing = c.post("/auth/login", json={"username": "nobody", "password": "password123"})
        assert missing.status_code == 401


def test_logout_revokes_token():
    _clean()
    with _client() as c:
        d = _register(c, "carol")
        tok = d["token"]
        assert c.post("/auth/logout", headers=_h(tok)).status_code == 200
        assert c.get("/auth/me", headers=_h(tok)).status_code == 401


def test_legacy_token_is_admin():
    _clean()
    with _client() as c:
        r = c.get("/conversations", headers=_h("legacy-admin-token"))
        assert r.status_code == 200
        r = c.get("/audit/repos", headers=_h("legacy-admin-token"))
        assert r.status_code == 200  # admin can access admin routes


def test_conversation_isolation():
    _clean()
    with _client() as c:
        a = _register(c, "usera")["token"]
        b = _register(c, "userb")["token"]
        conv = c.post("/conversations", headers=_h(a)).json()
        cid = conv["id"]
        # B cannot see or touch A's conversation
        assert all(x["id"] != cid for x in c.get("/conversations", headers=_h(b)).json())
        assert c.get(f"/conversations/{cid}", headers=_h(b)).status_code == 404
        assert c.patch(f"/conversations/{cid}", headers=_h(b),
                       json={"title": "hax"}).status_code == 404
        assert c.delete(f"/conversations/{cid}", headers=_h(b)).status_code == 404
        assert c.get(f"/chat/{cid}/messages", headers=_h(b)).status_code == 404
        # A still can
        assert c.get(f"/conversations/{cid}", headers=_h(a)).status_code == 200


def test_admin_sees_all_conversations():
    _clean()
    with _client() as c:
        a = _register(c, "usera")["token"]
        cid = c.post("/conversations", headers=_h(a)).json()["id"]
        admin = _register(c, "theboss")["token"]  # first user? no — usera was first
        # theboss is 'user' role here; use legacy token for admin check
        r = c.get("/conversations", headers=_h("legacy-admin-token"))
        assert any(x["id"] == cid for x in r.json())


def test_memory_isolation():
    _clean()
    with _client() as c:
        a = _register(c, "usera")["token"]
        b = _register(c, "userb")["token"]
        c.post("/memory", headers=_h(a), json={"content": "alice likes tea"})
        mems_a = c.get("/memory", headers=_h(a)).json()["memories"]
        mems_b = c.get("/memory", headers=_h(b)).json()["memories"]
        assert len(mems_a) == 1 and "tea" in mems_a[0]["content"]
        assert mems_b == []
        # B cannot delete A's memory
        mid = mems_a[0]["id"]
        assert c.delete(f"/memory/{mid}", headers=_h(b)).status_code == 404


def test_projects_isolation():
    _clean()
    with _client() as c:
        a = _register(c, "usera")["token"]
        b = _register(c, "userb")["token"]
        pid = c.post("/projects", headers=_h(a), json={"name": "secret"}).json()["id"]
        projs_b = c.get("/projects", headers=_h(b)).json()["projects"]
        assert projs_b == []
        assert c.delete(f"/projects/{pid}", headers=_h(b)).status_code == 404


def test_schedule_isolation():
    _clean()
    with _client() as c:
        a = _register(c, "usera")["token"]
        b = _register(c, "userb")["token"]
        tid = c.post("/schedule", headers=_h(a), json={
            "prompt": "check stuff", "schedule_type": "interval",
            "schedule_value": "60"}).json()["id"]
        assert c.get("/schedule", headers=_h(b)).json()["tasks"] == []
        assert c.delete(f"/schedule/{tid}", headers=_h(b)).status_code == 404


def test_admin_routes_forbidden_for_users():
    _clean()
    with _client() as c:
        u = _register(c, "pleb")["token"]  # first user -> admin actually; make second
        u2 = _register(c, "pleb2")["token"]
        for path in ("/mcp/servers", "/workspace/files", "/audit/repos",
                     "/audit/findings", "/audit/jobs", "/auth/users"):
            assert c.get(path, headers=_h(u2)).status_code == 403, path
        # audit mutations stay admin-only as well
        assert c.post("/audit/repos", headers=_h(u2),
                      json={"repo_url": "https://github.com/a/b"}).status_code == 403
        assert c.post("/audit/fix-batch?repo_id=1", headers=_h(u2)).status_code == 403
        assert c.post("/audit/findings/1/issue", headers=_h(u2)).status_code == 403
        # settings PUT forbidden, GET allowed
        assert c.put("/settings", headers=_h(u2),
                     json={"primary_model": "x"}).status_code == 403
        assert c.get("/settings", headers=_h(u2)).status_code == 200


def test_duplicate_username_rejected():
    _clean()
    with _client() as c:
        _register(c, "dupe")
        r = c.post("/auth/register", json={"username": "dupe", "password": "password123"})
        assert r.status_code == 409


def test_weak_password_rejected():
    _clean()
    with _client() as c:
        r = c.post("/auth/register", json={"username": "weak", "password": "short"})
        assert r.status_code == 400


def test_chat_completions_requires_auth():
    _clean()
    with _client() as c:
        assert c.post("/chat/completions", json={"message": "hi"}).status_code == 401


def _add_message(conv_id: int, role: str, content: str):
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (?, ?, ?)",
            (conv_id, role, content))
        return cur.lastrowid


def test_conversation_search_scoped_and_snippeted():
    _clean()
    with _client() as c:
        a = _register(c, "searcha")["token"]  # admin (first user)
        b = _register(c, "searchb")["token"]  # regular user
        ca = c.post("/conversations", headers=_h(a)).json()["id"]
        cb = c.post("/conversations", headers=_h(b)).json()["id"]
        _add_message(ca, "user", "my needle in a haystack of text")
        _add_message(cb, "user", "needle but in B's private chat")

        # regular user sees only their own match
        rb = c.get("/conversations/search", params={"q": "needle"}, headers=_h(b)).json()
        assert len(rb["results"]) == 1
        r = rb["results"][0]
        assert r["conversation_id"] == cb and "needle" in r["snippet"]

        # admin (account token) sees both
        ra = c.get("/conversations/search", params={"q": "needle"}, headers=_h(a)).json()
        assert len(ra["results"]) == 2

        # too-short query returns nothing
        assert c.get("/conversations/search", params={"q": "n"},
                     headers=_h(a)).json()["results"] == []


def test_fix_endpoints_404_and_lifecycle():
    _clean()
    with _client() as c:
        tok = _register(c, "fixadmin")["token"]
        assert c.post("/audit/findings/999/fix", headers=_h(tok)).status_code == 404
        assert c.get("/audit/fixes/999", headers=_h(tok)).status_code == 404
        # non-admin cannot trigger fixes
        _register(c, "fixuser")
        u2 = c.post("/auth/login", json={"username": "fixuser", "password": "password123"}).json()["token"]
        assert c.post("/audit/findings/1/fix", headers=_h(u2)).status_code == 403


def test_fork_conversation():
    _clean()
    with _client() as c:
        tok = _register(c, "forker")["token"]
        cid = c.post("/conversations", headers=_h(tok)).json()["id"]
        m1 = _add_message(cid, "user", "first question")
        _add_message(cid, "assistant", "first answer")
        m3 = _add_message(cid, "user", "second question")

        r = c.post(f"/chat/{cid}/fork", headers=_h(tok),
                   json={"message_id": m1}).json()
        new_id = r["id"]
        msgs = c.get(f"/chat/{new_id}/messages", headers=_h(tok)).json()
        assert len(msgs) == 1 and msgs[0]["content"] == "first question"
        # forking at the last message copies everything
        r2 = c.post(f"/chat/{cid}/fork", headers=_h(tok),
                    json={"message_id": m3}).json()
        assert len(c.get(f"/chat/{r2['id']}/messages", headers=_h(tok)).json()) == 3
        # message from another conv can't be forked
        other = c.post("/conversations", headers=_h(tok)).json()["id"]
        mo = _add_message(other, "user", "unrelated")
        assert c.post(f"/chat/{cid}/fork", headers=_h(tok),
                      json={"message_id": mo}).status_code == 404


def test_shared_project_visibility():
    _clean()
    with _client() as c:
        a = _register(c, "ownerA")["token"]  # admin? first user is admin — use second
        _register(c, "ownerB")
        b_tok = c.post("/auth/login", json={"username": "ownerB", "password": "password123"}).json()["token"]
        # B creates a project and shares it
        pid = c.post("/projects", headers=_h(b_tok), json={"name": "team"}).json()["id"]
        assert c.patch(f"/projects/{pid}", headers=_h(b_tok),
                       json={"is_shared": True}).status_code == 200
        cid = c.post("/conversations", headers=_h(b_tok)).json()["id"]
        assert c.post("/projects/assign", headers=_h(b_tok),
                      json={"conversation_id": cid, "project_id": pid}).status_code == 200

        # A (admin) sees it; a regular third user sees it too
        _register(c, "viewerC")
        c_tok = c.post("/auth/login", json={"username": "viewerC", "password": "password123"}).json()["token"]
        convs = c.get("/conversations", headers=_h(c_tok)).json()
        assert any(x["id"] == cid for x in convs)
        projs = c.get("/projects", headers=_h(c_tok)).json()["projects"]
        assert any(p["id"] == pid and p["is_shared"] for p in projs)
        # C can read messages but cannot delete the chat or the project
        assert c.get(f"/chat/{cid}/messages", headers=_h(c_tok)).status_code == 200
        assert c.delete(f"/conversations/{cid}", headers=_h(c_tok)).status_code == 403
        assert c.delete(f"/projects/{pid}", headers=_h(c_tok)).status_code == 404
        # unshare hides it again
        assert c.patch(f"/projects/{pid}", headers=_h(b_tok),
                       json={"is_shared": False}).status_code == 200
        convs2 = c.get("/conversations", headers=_h(c_tok)).json()
        assert all(x["id"] != cid for x in convs2)


def test_change_password():
    _clean()
    with _client() as c:
        d = _register(c, "pwuser")
        tok = d["token"]
        # wrong current password rejected
        r = c.post("/auth/change-password", headers=_h(tok), json={
            "current_password": "wrongpass1", "new_password": "newpass123"})
        assert r.status_code == 401
        # weak new password rejected
        r = c.post("/auth/change-password", headers=_h(tok), json={
            "current_password": "password123", "new_password": "short"})
        assert r.status_code == 422
        # success: old password stops working, new works, session survives
        r = c.post("/auth/change-password", headers=_h(tok), json={
            "current_password": "password123", "new_password": "newpass123"})
        assert r.status_code == 200
        assert c.get("/auth/me", headers=_h(tok)).status_code == 200
        assert c.post("/auth/login", json={"username": "pwuser", "password": "password123"}).status_code == 401
        assert c.post("/auth/login", json={"username": "pwuser", "password": "newpass123"}).status_code == 200
        # legacy token cannot change password
        r = c.post("/auth/change-password", headers=_h("legacy-admin-token"), json={
            "current_password": "x" * 10, "new_password": "newpass123"})
        assert r.status_code == 400


def test_admin_reset_password():
    _clean()
    with _client() as c:
        admin = _register(c, "resetadmin")
        user = _register(c, "resetuser")
        uid = user["user"]["id"]
        # non-admin cannot reset
        r = c.post(f"/auth/users/{uid}/reset-password", headers=_h(user["token"]),
                   json={"password": "newpass456"})
        assert r.status_code == 403
        # weak password rejected
        r = c.post(f"/auth/users/{uid}/reset-password", headers=_h(admin["token"]),
                   json={"password": "short"})
        assert r.status_code == 422
        # success: old password dead, target sessions revoked, new works
        r = c.post(f"/auth/users/{uid}/reset-password", headers=_h(admin["token"]),
                   json={"password": "newpass456"})
        assert r.status_code == 200
        assert c.get("/auth/me", headers=_h(user["token"])).status_code == 401
        assert c.post("/auth/login", json={"username": "resetuser", "password": "password123"}).status_code == 401
        assert c.post("/auth/login", json={"username": "resetuser", "password": "newpass456"}).status_code == 200
        # unknown user 404
        r = c.post("/auth/users/9999/reset-password", headers=_h(admin["token"]),
                   json={"password": "newpass456"})
        assert r.status_code == 404


def test_delete_all_conversations_scoped():
    _clean()
    with _client() as c:
        a = _register(c, "delall-a")
        b = _register(c, "delall-b")
        for _ in range(2):
            assert c.post("/conversations", headers=_h(a["token"]), json={}).status_code == 201
        assert c.post("/conversations", headers=_h(b["token"]), json={}).status_code == 201
        r = c.request("DELETE", "/conversations/all", headers=_h(a["token"]))
        assert r.status_code == 200 and r.json()["deleted"] == 2
        # admin sees everything: only b's chat should remain
        mine = c.get("/conversations", headers=_h(a["token"])).json()
        theirs = c.get("/conversations", headers=_h(b["token"])).json()
        assert len(mine) == 1 and len(theirs) == 1


def test_available_models_filters_dead(monkeypatch):
    import app.services.nim as nim_mod
    from app.settings_store import set_app_setting

    async def fake_list():
        return [{"id": "good/model"}, {"id": "dead/model"}]

    monkeypatch.setattr(nim_mod, "list_models", fake_list)
    set_app_setting("nim_dead_models", '["dead/model"]')
    try:
        with _client() as c:
            r = c.get("/settings/models/available", headers=_h("legacy-admin-token"))
            assert r.status_code == 200
            body = r.json()
            assert body["models"] == ["good/model"]
            assert body["dead_models"] == ["dead/model"]
    finally:
        set_app_setting("nim_dead_models", "[]")


def test_qr_pairing_flow():
    from app.auth import hash_token

    _clean()
    with _client() as c:
        d = _register(c, "pairuser")
        uid = d["user"]["id"]

        # QR endpoint requires auth and returns SVG
        assert c.get("/auth/pair-qr").status_code == 401
        r = c.get("/auth/pair-qr", headers=_h(d["token"]))
        assert r.status_code == 200
        assert "svg" in r.headers["content-type"]
        assert r.text.lstrip().startswith("<")

        # seed a known code directly (QR payload itself isn't readable)
        with get_db() as conn:
            conn.execute(
                "INSERT INTO pairing_codes (code_hash, user_id, expires_at) "
                "VALUES (?, ?, datetime('now', '+5 minutes'))",
                (hash_token("ABCD-2345"), uid),
            )

        # bad code rejected
        assert c.post("/auth/pair", json={"code": "WRONG-9999"}).status_code == 403
        # good code exchanges for a working session token (case-insensitive)
        r = c.post("/auth/pair", json={"code": "abcd-2345"})
        assert r.status_code == 200, r.text
        tok = r.json()["token"]
        assert r.json()["user"]["username"] == "pairuser"
        assert c.get("/auth/me", headers=_h(tok)).json()["user"]["username"] == "pairuser"
        # single-use
        assert c.post("/auth/pair", json={"code": "ABCD-2345"}).status_code == 403


def test_qr_login_approval_flow():
    _clean()
    with _client() as c:
        d = _register(c, "defender")
        tok = d["token"]

        # web creates a request (unauthed)
        r = c.post("/auth/login-requests")
        assert r.status_code == 200
        rid, secret = r.json()["id"], r.json()["secret"]

        # QR svg serves while pending
        qr = c.get(f"/auth/login-qr/{rid}")
        assert qr.status_code == 200 and "svg" in qr.headers["content-type"]

        # pending list shows it for the signed-in user
        pend = c.get("/auth/login-requests/pending", headers=_h(tok)).json()["requests"]
        assert any(x["id"] == rid for x in pend)

        # poll: pending -> approved -> token works
        p = c.post("/auth/login-requests/poll",
                   json={"id": rid, "secret": secret}).json()
        assert p["status"] == "pending"

        # wrong secret can't see it
        p2 = c.post("/auth/login-requests/poll",
                    json={"id": rid, "secret": "x" * 24}).json()
        assert p2["status"] == "expired"

        assert c.post(f"/auth/login-requests/{rid}/approve",
                      headers=_h(tok)).status_code == 200
        # second decision rejected
        assert c.post(f"/auth/login-requests/{rid}/deny",
                      headers=_h(tok)).status_code == 409
        # QR no longer served after decision
        assert c.get(f"/auth/login-qr/{rid}").status_code == 404

        p3 = c.post("/auth/login-requests/poll",
                    json={"id": rid, "secret": secret}).json()
        assert p3["status"] == "approved"
        assert p3["user"]["username"] == "defender"
        assert c.get("/auth/me", headers=_h(p3["token"])).json()["user"]["username"] == "defender"

        # deny path
        r2 = c.post("/auth/login-requests").json()
        c.post(f"/auth/login-requests/{r2['id']}/deny", headers=_h(tok))
        p4 = c.post("/auth/login-requests/poll",
                    json={"id": r2["id"], "secret": r2["secret"]}).json()
        assert p4["status"] == "denied"


def test_pair_qr_admin_for_other_user():
    _clean()
    with _client() as c:
        admin = _register(c, "rootadmin")
        user = _register(c, "targetuser")
        uid2 = user["user"]["id"]
        atok = admin["token"]

        # self pairing still works
        assert c.get("/auth/pair-qr", headers=_h(atok)).status_code == 200
        # admin can pair QR for another user
        r = c.get(f"/auth/pair-qr?user_id={uid2}", headers=_h(atok))
        assert r.status_code == 200 and "svg" in r.headers["content-type"]
        # unknown user -> 404
        assert c.get("/auth/pair-qr?user_id=99999", headers=_h(atok)).status_code == 404
        # non-admin cannot target others
        assert c.get(f"/auth/pair-qr?user_id={uid2}",
                     headers=_h(user["token"])).status_code == 403
