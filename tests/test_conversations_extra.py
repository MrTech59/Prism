"""Tests for prompt templates, per-conversation usage, export, and RAG index mgmt.

Run: python -m pytest tests/test_conversations_extra.py -v
"""

import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="prism-conv-test-")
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

client = TestClient(app)
H = {"Authorization": "Bearer legacy-admin-token"}


def _conv() -> int:
    r = client.post("/conversations", headers=H)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_template_crud_and_assign():
    r = client.post("/templates", headers=H, json={
        "name": "Reviewer", "system_prompt": "You are a strict code reviewer.",
    })
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    assert r.json()["global_"] is True  # admin templates are global

    cid = _conv()
    r = client.patch(f"/conversations/{cid}", headers=H, json={"template_id": tid})
    assert r.status_code == 200 and r.json()["template_id"] == tid

    # 0 clears
    r = client.patch(f"/conversations/{cid}", headers=H, json={"template_id": 0})
    assert r.json()["template_id"] is None

    assert client.delete(f"/templates/{tid}", headers=H).status_code == 200
    assert client.get("/templates", headers=H).json()["templates"] == []


def test_conversation_usage_and_export():
    cid = _conv()
    # seed a user + assistant message and usage rows directly
    with get_db() as conn:
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', 'hi')",
            (cid,))
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (?, 'assistant', 'hello there')",
            (cid,))
        conn.execute(
            "INSERT INTO conversation_usage (conversation_id, model, prompt_tokens, completion_tokens)"
            " VALUES (?, 'm1', 100, 50)", (cid,))
    u = client.get(f"/conversations/{cid}/usage", headers=H).json()
    assert u["total"] == 150 and u["models"]["m1"]["prompt"] == 100

    r = client.get(f"/conversations/{cid}/export", headers=H)
    assert r.status_code == 200
    assert "text/markdown" in r.headers["content-type"]
    assert "hello there" in r.text and "**You**" in r.text


def test_rag_index_management():
    up = Path(os.environ["UPLOAD_DIR"])
    up.mkdir(parents=True, exist_ok=True)
    (up / "doc.txt").write_text("hello world " * 100, encoding="utf-8")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO attachments (filename, stored_name, mime, size, user_id)"
            " VALUES ('doc.txt', 'doc.txt', 'text/plain', 999, NULL)")
        att_id = cur.lastrowid
        conn.execute(
            "INSERT INTO doc_chunks (attachment_id, user_id, chunk_idx, text, embedding)"
            " VALUES (?, NULL, 0, 'hello world', ?)", (att_id, b"\x00" * 16))

    docs = client.get("/uploads/indexed", headers=H).json()["docs"]
    assert any(d["id"] == att_id for d in docs)

    assert client.delete(f"/uploads/index/{att_id}", headers=H).status_code == 200
    docs = client.get("/uploads/indexed", headers=H).json()["docs"]
    assert not any(d["id"] == att_id for d in docs)
