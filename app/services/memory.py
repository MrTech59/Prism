"""Adaptive memory: facts the assistant remembers about the user.

Memories are saved via the memory__* built-in tools, injected into the
system prompt when relevant to the current message (keyword + recency
scoring), and tracked with use_count/last_used so frequently useful
memories surface more often.
"""

import re
from datetime import datetime

from ..db import get_db

_WORD_RE = re.compile(r"[a-z0-9']+")
_STOP = {"the", "and", "for", "you", "your", "are", "was", "with", "that", "this", "have", "has", "not", "but", "all", "can", "will", "just", "about", "what", "when", "where", "which", "there", "their", "they", "them", "then", "than", "into", "over", "under", "from", "are", "were", "been", "being", "does", "did", "doing", "would", "could", "should", "please", "tell", "give", "show", "want", "like", "know", "think", "make", "made", "get", "got", "let", "say", "said", "one", "two", "also", "some", "any", "how", "why", "who", "its", "our", "out", "use", "using", "used", "way", "thing", "things", "much", "many", "very", "really", "still", "even", "back", "well", "here", "now", "new", "see", "look", "come", "take", "work", "working", "time", "good", "first", "last", "long", "little", "own", "other", "right", "old", "great", "best", "next", "same", "off", "too", "don", "didn", "isn", "aren", "wasn", "weren", "won", "can", "couldn", "shouldn", "wouldn", "mustn", "needn", "hasn", "haven", "hadn", "ain", "shan", "won"}


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) > 3 and w not in _STOP}


def list_all(user_id: int | None = None) -> list[dict]:
    sql = "SELECT * FROM memories"
    params: tuple = ()
    if user_id is not None:
        sql += " WHERE user_id = ?"
        params = (user_id,)
    with get_db() as conn:
        rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    return [dict(r) for r in rows]


def save(content: str, user_id: int | None = None) -> int:
    content = content.strip()
    if not content:
        return 0
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO memories (content, user_id) VALUES (?, ?)", (content, user_id))
        return cur.lastrowid


def delete(memory_id: int, user_id: int | None = None) -> bool:
    sql = "DELETE FROM memories WHERE id = ?"
    params: tuple = (memory_id,)
    if user_id is not None:
        sql += " AND user_id = ?"
        params = (memory_id, user_id)
    with get_db() as conn:
        cur = conn.execute(sql, params)
        return cur.rowcount > 0


def relevant(query: str, limit: int = 20, user_id: int | None = None) -> list[dict]:
    """Score memories by keyword overlap with the query plus a recency
    bonus, return the top matches and bump their usage stats."""
    mems = list_all(user_id)
    if not mems:
        return []
    qwords = _words(query)
    now = datetime.now()
    scored = []
    for m in mems:
        mwords = _words(m["content"])
        overlap = len(qwords & mwords)
        try:
            age_days = max(0.0, (now - datetime.fromisoformat(m["created_at"])).days)
        except Exception:  # noqa: BLE001
            age_days = 365.0
        score = overlap * 3 + m["use_count"] * 0.5 + max(0.0, 10 - age_days) * 0.2
        if overlap or m["use_count"] > 0:
            scored.append((score, m))
    scored.sort(key=lambda x: -x[0])
    picked = [m for _, m in scored[:limit]]
    if picked:
        ids = ",".join(str(m["id"]) for m in picked)
        with get_db() as conn:
            conn.execute(
                f"UPDATE memories SET use_count = use_count + 1, last_used = datetime('now') WHERE id IN ({ids})"
            )
    return picked


def system_block(query: str, user_id: int | None = None) -> str | None:
    mems = relevant(query, user_id=user_id)
    if not mems:
        return None
    lines = "\n".join(f"- {m['content']}" for m in mems)
    return (
        "You have memories about the user. Use them naturally when relevant; "
        "don't mention this list explicitly.\n" + lines
    )


def handle_tool(name: str, args: dict, user_id: int | None = None) -> dict:
    """Execute a memory__* tool call. Returns the MCP-style result dict."""
    try:
        if name == "memory__save":
            content = str(args.get("content", "")).strip()
            if not content:
                return {"ok": False, "error": "content is required"}
            mid = save(content, user_id)
            return {"ok": True, "content": f"Memory saved (id {mid}): {content[:120]}"}
        if name == "memory__delete":
            mid = int(args.get("id", 0))
            if delete(mid, user_id):
                return {"ok": True, "content": f"Memory {mid} deleted."}
            return {"ok": False, "error": f"Memory {mid} not found."}
        if name == "memory__list":
            mems = list_all(user_id)
            if not mems:
                return {"ok": True, "content": "No memories stored."}
            return {"ok": True, "content": "\n".join(f"[{m['id']}] {m['content']}" for m in mems)}
        return {"ok": False, "error": f"Unknown memory tool: {name}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


TOOL_DEFS = [
    {
        "type": "function",
        "function": {
            "name": "memory__save",
            "description": "Save a fact, preference, or detail about the user to long-term memory. Use when the user shares something worth remembering (preferences, names, projects, routines).",
            "parameters": {
                "type": "object",
                "properties": {"content": {"type": "string", "description": "The fact to remember, phrased as a standalone statement"}},
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory__delete",
            "description": "Delete a stored memory by id (use memory__list to see ids).",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory__list",
            "description": "List all stored memories.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]
