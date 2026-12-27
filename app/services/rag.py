"""Local embedding-based retrieval over uploaded documents.

Indexes text extracted from document attachments with a local ONNX embedding
model (fastembed / BAAI-bge-small-en-v1.5) and injects the most relevant
chunks into the chat context. No document text leaves the server.
"""

import asyncio
import struct
import threading
from pathlib import Path

import numpy as np

from ..config import get_settings
from ..db import get_db
from ..settings_store import get_app_setting
from . import documents

MODEL_NAME = "BAAI/bge-small-en-v1.5"
CHUNK_SIZE = 900
CHUNK_OVERLAP = 150
MAX_CHUNKS_PER_DOC = 400
TOP_K = 5
SCORE_FLOOR = 0.45
# bge models retrieve better with an instruction prefix on queries
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

_model = None
_model_lock = threading.Lock()
_indexing: set[int] = set()
_indexing_lock = threading.Lock()


def enabled() -> bool:
    return get_app_setting("rag_enabled") != "0"


def _get_model():
    global _model
    if _model is None:
        with _model_lock:
            if _model is None:
                from fastembed import TextEmbedding
                _model = TextEmbedding(MODEL_NAME)
    return _model


def _embed(texts: list[str]) -> list[np.ndarray]:
    vecs = [np.asarray(v, dtype=np.float32) for v in _get_model().embed(texts)]
    # L2-normalize so dot product == cosine similarity
    norms = np.linalg.norm(np.stack(vecs), axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return [v / n for v, n in zip(vecs, norms)]


def _pack(vec: np.ndarray) -> bytes:
    return struct.pack(f"{vec.size}f", *vec.tolist())


def _unpack(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping chunks, preferring paragraph boundaries."""
    text = "\n".join(line.rstrip() for line in text.splitlines() if line.strip())
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n and len(chunks) < MAX_CHUNKS_PER_DOC:
        end = min(start + size, n)
        if end < n:
            # prefer breaking at a paragraph or sentence boundary
            window = text[start:end]
            cut = max(window.rfind("\n\n"), window.rfind(". "), window.rfind("! "), window.rfind("? "))
            if cut > size // 2:
                end = start + cut + 1
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - overlap, start + 1)
    return chunks


def index_attachment(att_id: int) -> dict:
    """Extract, chunk, embed and store an attachment's text. Sync — run in executor."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, filename, stored_name, mime, user_id FROM attachments WHERE id = ?",
            (att_id,),
        ).fetchone()
    if row is None or not documents.is_document(row["mime"], row["filename"]):
        return {"ok": False, "reason": "not a document"}
    path = Path(get_settings().upload_dir) / row["stored_name"]
    if not path.exists():
        return {"ok": False, "reason": "file missing"}
    text = documents.extract_text(path.read_bytes(), row["mime"], row["filename"])
    if not text or not text.strip():
        return {"ok": False, "reason": "no extractable text"}
    chunks = chunk_text(text)
    if not chunks:
        return {"ok": False, "reason": "no chunks"}
    vecs = _embed(chunks)
    with get_db() as conn:
        if _fts_available(conn):
            conn.execute(
                "DELETE FROM doc_chunks_fts WHERE chunk_id IN "
                "(SELECT id FROM doc_chunks WHERE attachment_id = ?)", (att_id,)
            )
        conn.execute("DELETE FROM doc_chunks WHERE attachment_id = ?", (att_id,))
        conn.executemany(
            "INSERT INTO doc_chunks (attachment_id, user_id, chunk_idx, text, embedding) "
            "VALUES (?, ?, ?, ?, ?)",
            [(att_id, row["user_id"], i, c, _pack(v)) for i, (c, v) in enumerate(zip(chunks, vecs))],
        )
        if _fts_available(conn):
            ids = conn.execute(
                "SELECT id, text FROM doc_chunks WHERE attachment_id = ? ORDER BY chunk_idx",
                (att_id,),
            ).fetchall()
            conn.executemany(
                "INSERT INTO doc_chunks_fts (chunk_id, text) VALUES (?, ?)",
                [(r["id"], r["text"]) for r in ids],
            )
    return {"ok": True, "chunks": len(chunks)}


def _fts_available(conn) -> bool:
    try:
        conn.execute("SELECT 1 FROM doc_chunks_fts LIMIT 1")
        return True
    except Exception:  # noqa: BLE001
        return False


def _fts_match(query: str, conn, limit: int = 30) -> dict[int, int]:
    """BM25-ranked FTS hits → {chunk_id: rank position}."""
    terms = [t.strip('"') for t in query.split() if len(t.strip('"')) >= 2]
    if not terms:
        return {}
    match = " OR ".join(f'"{t}"' for t in terms[:12])
    try:
        rows = conn.execute(
            "SELECT chunk_id FROM doc_chunks_fts WHERE doc_chunks_fts MATCH ? "
            "ORDER BY bm25(doc_chunks_fts) LIMIT ?",
            (match, limit),
        ).fetchall()
    except Exception:  # noqa: BLE001 — bad MATCH syntax etc.
        return {}
    return {r["chunk_id"]: i for i, r in enumerate(rows)}


async def index_attachment_async(att_id: int) -> dict:
    with _indexing_lock:
        if att_id in _indexing:
            return {"ok": False, "reason": "already indexing"}
        _indexing.add(att_id)
    try:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, index_attachment, att_id)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": str(exc)}
    finally:
        with _indexing_lock:
            _indexing.discard(att_id)


def search(query: str, user: dict) -> list[dict]:
    """Return top-K chunks relevant to query (hybrid vector + FTS). Sync — run in executor."""
    if not query or not query.strip():
        return []
    is_admin = user.get("role") == "admin"
    uid = None if is_admin else user["id"]
    with get_db() as conn:
        if is_admin:
            rows = conn.execute(
                "SELECT c.id, c.chunk_idx, c.text, c.embedding, a.filename "
                "FROM doc_chunks c JOIN attachments a ON a.id = c.attachment_id"
            ).fetchall()
            fts = _fts_match(query, conn)
        else:
            rows = conn.execute(
                "SELECT c.id, c.chunk_idx, c.text, c.embedding, a.filename "
                "FROM doc_chunks c JOIN attachments a ON a.id = c.attachment_id "
                "WHERE c.user_id = ?", (uid,),
            ).fetchall()
            fts = {cid: rank for cid, rank in _fts_match(query, conn).items()
                   if any(r["id"] == cid for r in rows)}
    if not rows:
        return []
    qvec = _embed([QUERY_PREFIX + query.strip()])[0]
    embs = np.stack([_unpack(r["embedding"]) for r in rows])
    scores = embs @ qvec
    # combined score: vector similarity + FTS rank bonus; FTS hits bypass the floor
    # (exact codes/names may score low on pure semantics)
    combined = []
    for i, r in enumerate(rows):
        vec = float(scores[i])
        rank = fts.get(r["id"])
        bonus = 0.3 / (rank + 1) if rank is not None else 0.0
        combined.append((vec + bonus, vec, rank is not None, i))
    combined.sort(key=lambda t: -t[0])
    hits = []
    for total, vec, fts_hit, i in combined[:TOP_K * 2]:
        if vec < SCORE_FLOOR and not fts_hit:
            continue
        if len(hits) >= TOP_K:
            break
        r = rows[i]
        hits.append({
            "filename": r["filename"],
            "chunk_idx": r["chunk_idx"],
            "text": r["text"],
            "score": round(vec, 3),
        })
    return hits


def format_block(hits: list[dict]) -> str:
    parts = ["--- Relevant excerpts from the user's uploaded files ---"]
    for h in hits:
        parts.append(f"[{h['filename']} · part {h['chunk_idx'] + 1}]\n{h['text']}")
    return "\n\n".join(parts)


async def context_block(query: str, user: dict, use_rag: bool = True) -> str | None:
    """Async wrapper: embed + search in a thread so the event loop stays free."""
    if not enabled() or not use_rag:
        return None
    try:
        loop = asyncio.get_event_loop()
        hits = await loop.run_in_executor(None, search, query, user)
        return format_block(hits) if hits else None
    except Exception:  # noqa: BLE001 — RAG must never break chat
        return None


def index_status(user: dict | None = None) -> dict:
    """Index totals; scoped to the caller's own documents for non-admins."""
    with get_db() as conn:
        if user and user.get("role") != "admin":
            uid = user.get("id")
            chunks = conn.execute(
                "SELECT COUNT(*) c FROM doc_chunks WHERE user_id = ?", (uid,)
            ).fetchone()["c"]
            docs = conn.execute(
                "SELECT COUNT(DISTINCT attachment_id) c FROM doc_chunks WHERE user_id = ?",
                (uid,),
            ).fetchone()["c"]
            total_docs = conn.execute(
                "SELECT COUNT(*) c FROM attachments WHERE mime NOT LIKE 'image/%' AND user_id = ?",
                (uid,),
            ).fetchone()["c"]
        else:
            chunks = conn.execute("SELECT COUNT(*) c FROM doc_chunks").fetchone()["c"]
            docs = conn.execute("SELECT COUNT(DISTINCT attachment_id) c FROM doc_chunks").fetchone()["c"]
            total_docs = conn.execute(
                "SELECT COUNT(*) c FROM attachments WHERE mime NOT LIKE 'image/%'"
            ).fetchone()["c"]
    return {"chunks": chunks, "indexed_docs": docs, "total_docs": total_docs}


def remove_from_index(att_id: int, user: dict) -> bool:
    """Delete all chunks (+FTS rows) for an attachment. Owner or admin only."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT user_id FROM attachments WHERE id = ?", (att_id,)
        ).fetchone()
        if row is None:
            return False
        if user.get("role") != "admin" and row["user_id"] != user.get("id"):
            return False
        conn.execute("DELETE FROM doc_chunks WHERE attachment_id = ?", (att_id,))
        if _fts_available(conn):
            conn.execute(
                "DELETE FROM doc_chunks_fts WHERE chunk_id NOT IN "
                "(SELECT id FROM doc_chunks)"
            )
    return True


def indexed_docs(user: dict) -> list[dict]:
    """Documents that currently have indexed chunks, scoped to the user."""
    is_admin = user.get("role") == "admin"
    sql = (
        "SELECT a.id, a.filename, a.mime, a.size, a.created_at, COUNT(c.id) AS chunks "
        "FROM attachments a JOIN doc_chunks c ON c.attachment_id = a.id "
    )
    params: tuple = ()
    if not is_admin:
        sql += "WHERE a.user_id = ? "
        params = (user.get("id"),)
    sql += "GROUP BY a.id ORDER BY a.id DESC"
    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]
