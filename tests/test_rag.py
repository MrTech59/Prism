"""Tests for document RAG: chunking, indexing, and retrieval.

Run: python -m pytest tests/test_rag.py -v
"""

import os
import sys
import tempfile
from pathlib import Path

_tmp = tempfile.mkdtemp(prefix="prism-rag-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_tmp) / 'test.db'}"
os.environ["UPLOAD_DIR"] = str(Path(_tmp) / "uploads")
os.environ["API_TOKEN"] = "legacy-admin-token"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings  # noqa: E402
get_settings.cache_clear()
from app.db import get_db, init_db  # noqa: E402
init_db()

from app.services import rag  # noqa: E402


def test_chunk_text_basic():
    text = "First paragraph here.\n\n" + "word " * 300 + "\n\nLast bit."
    chunks = rag.chunk_text(text, size=200, overlap=40)
    assert len(chunks) >= 2
    assert all(len(c) <= 260 for c in chunks)  # small slack over size
    assert "First paragraph" in chunks[0]


def test_chunk_text_empty():
    assert rag.chunk_text("") == []
    assert rag.chunk_text("   \n\n  ") == []


def _fake_embed(texts):
    """Deterministic bag-of-words-ish vectors so similarity is predictable."""
    import numpy as np
    out = []
    for t in texts:
        v = np.zeros(8, dtype=np.float32)
        for word in ("alpha", "bravo", "charlie", "delta"):
            if word in t.lower():
                v[{"alpha": 0, "bravo": 1, "charlie": 2, "delta": 3}[word]] = 1.0
        n = np.linalg.norm(v)
        out.append(v / n if n else v)
    return out


def test_index_and_search(monkeypatch):
    monkeypatch.setattr(rag, "_embed", _fake_embed)
    up = Path(os.environ["UPLOAD_DIR"])
    up.mkdir(parents=True, exist_ok=True)
    fname = "notes.txt"
    (up / fname).write_text(
        "alpha bravo charlie delta " * 50, encoding="utf-8",
    )
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO attachments (filename, stored_name, mime, size, user_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (fname, fname, "text/plain", 999, 1),
        )
        att_id = cur.lastrowid

    result = rag.index_attachment(att_id)
    assert result["ok"] and result["chunks"] >= 1

    hits = rag.search("tell me about alpha", {"id": 1, "role": "user"})
    assert hits and "alpha" in hits[0]["text"].lower()
    assert hits[0]["filename"] == fname

    # other users must not see this user's chunks
    assert rag.search("tell me about alpha", {"id": 2, "role": "user"}) == []
    # admins see everything
    assert rag.search("tell me about alpha", {"id": 99, "role": "admin"})
