import asyncio
import base64
import json
import re
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..auth import current_user, conversation_scope, require_auth, scope_clause
from ..config import get_settings
from ..db import get_db
from ..security import redact_text
from ..services import android, auditor, codeexec, coder, documents, mcp_manager, memory, nim, rag, tracking
from ..settings_store import get_app_setting

import logging

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 20

router = APIRouter(prefix="/chat", tags=["chat"], dependencies=[Depends(require_auth)])

IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}

IMAGE_MENTION_RE = re.compile(
    r"\b(images?|photos?|pictures?|pics?|logos?|diagrams?|charts?|graphs?|"
    r"screenshots?|attachments?|drawings?|illustrations?|artworks?|"
    r"paintings?|memes?|icons?|wallpapers?|maps?|scans?|snapshots?)\b",
    re.IGNORECASE,
)


class ChatRequest(BaseModel):
    conversation_id: int | None = None
    message: str = Field(default="", max_length=100000)
    model: str | None = Field(default=None, max_length=200)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    stream: bool = True
    reasoning_effort: str | None = Field(default=None, max_length=20)
    attachments: list[int] = Field(default_factory=list, max_length=20)
    edit_message_id: int | None = None  # edit a user message in place, truncating later messages
    telegram_notify: bool = True  # ping Telegram when a tool-using reply finishes/fails
    use_rag: bool = True  # inject relevant document chunks into context


class AttachmentMeta(BaseModel):
    id: int
    filename: str
    mime: str
    size: int
    url: str


class MessageOut(BaseModel):
    id: int
    role: str
    content: str
    model: str | None
    created_at: str
    attachments: list[AttachmentMeta] = []


def _configured_models() -> tuple[str, str | None]:
    """(primary, fallback) chat models from app settings or env defaults.

    secondary_model == "" explicitly disables the fallback.
    """
    settings = get_settings()
    primary = get_app_setting("primary_model") or settings.nim_chat_model
    secondary_raw = get_app_setting("secondary_model")
    if secondary_raw == "":
        secondary = None
    else:
        secondary = secondary_raw or settings.nim_chat_model_secondary
    return primary, secondary


@router.get("/models")
def list_chat_models():
    settings = get_settings()
    primary, secondary = _configured_models()
    models = [{"id": primary, "role": "primary"}]
    if secondary and secondary != primary:
        models.append({"id": secondary, "role": "secondary"})
    return {
        "default": primary,
        "secondary": secondary,
        "vision": settings.nim_vision_model,
        "models": models,
    }


def _safe_upload_path(stored_name: str) -> Path | None:
    upload_dir = Path(get_settings().upload_dir).resolve()
    try:
        path = (upload_dir / stored_name).resolve()
        path.relative_to(upload_dir)
    except (ValueError, OSError):
        return None
    return path


def _attachment_parts(attachment_rows: list) -> list[dict]:
    parts = []
    for row in attachment_rows:
        if row["att_mime"] not in IMAGE_MIMES:
            continue
        path = _safe_upload_path(row["att_stored"])
        if path is None or not path.exists():
            continue
        b64 = base64.b64encode(path.read_bytes()).decode()
        parts.append({
            "type": "image_url",
            "image_url": {"url": f"data:{row['att_mime']};base64,{b64}"},
        })
    return parts


def _document_texts(attachment_rows: list) -> str:
    sections = []
    for row in attachment_rows:
        path = _safe_upload_path(row["att_stored"])
        if path is None or not path.exists():
            continue
        text = documents.extract_text(
            path.read_bytes(), row["att_mime"], row["att_filename"]
        )
        if text:
            sections.append(f"--- Attachment: {row['att_filename']} ---\n{text}")
    return "\n\n".join(sections)


def _require_conv_owner(conversation_id: int, user: dict) -> None:
    if user.get("role") == "admin":
        return
    with get_db() as conn:
        row = conn.execute(
            "SELECT user_id FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
    if not row or row["user_id"] != user.get("id"):
        raise HTTPException(status_code=403, detail="Only the owner can modify this chat")


def _get_history(conversation_id: int, include_images: bool = True) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT m.id, m.role, m.content, a.id AS att_id, a.filename AS att_filename, "
            "a.stored_name AS att_stored, a.mime AS att_mime, a.size AS att_size "
            "FROM messages m "
            "LEFT JOIN message_attachments ma ON ma.message_id = m.id "
            "LEFT JOIN attachments a ON a.id = ma.attachment_id "
            "WHERE m.conversation_id = ? ORDER BY m.id",
            (conversation_id,),
        ).fetchall()

    messages: list[dict] = []
    current: dict | None = None
    for row in rows:
        if current is None or current["_id"] != row["id"]:
            current = {"_id": row["id"], "role": row["role"], "content": row["content"], "atts": []}
            messages.append(current)
        if row["att_id"] is not None:
            current["atts"].append(row)

    result = []
    for msg in messages:
        image_parts = _attachment_parts(msg["atts"]) if include_images else []
        doc_text = _document_texts(
            [r for r in msg["atts"] if documents.is_document(r["att_mime"], r["att_filename"])]
        )
        text = msg["content"]
        if doc_text:
            text = (text + "\n\n" if text else "") + doc_text
        if image_parts:
            parts = [{"type": "text", "text": text or "(see attached image)"}]
            parts.extend(image_parts)
            result.append({"role": msg["role"], "content": parts})
        else:
            result.append({"role": msg["role"], "content": text})
    return result


def _save_message(conversation_id: int, role: str, content: str, model: str | None = None) -> int:
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (conversation_id, role, content, model) VALUES (?, ?, ?, ?)",
            (conversation_id, role, content, model),
        )
        msg_id = cur.lastrowid
        conn.execute(
            "UPDATE conversations SET updated_at = datetime('now') WHERE id = ?",
            (conversation_id,),
        )
        conv = conn.execute(
            "SELECT title FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        if conv and conv["title"] == "New chat" and role == "user":
            title = content[:60] + ("..." if len(content) > 60 else "") or "Image chat"
            conn.execute(
                "UPDATE conversations SET title = ? WHERE id = ?", (title, conversation_id)
            )
    return msg_id


def _link_attachments(message_id: int, attachment_ids: list[int], user: dict | None = None) -> None:
    if not attachment_ids:
        return
    uid = _uid(user) if user is not None else None
    with get_db() as conn:
        for att_id in attachment_ids:
            row = conn.execute(
                "SELECT user_id FROM attachments WHERE id = ?", (att_id,)
            ).fetchone()
            if row is None:
                continue
            if user is not None and user.get("role") != "admin" and row["user_id"] != uid:
                raise HTTPException(status_code=404, detail="Attachment not found")
            conn.execute(
                "INSERT OR IGNORE INTO message_attachments (message_id, attachment_id) VALUES (?, ?)",
                (message_id, att_id),
            )


def _attachments_have_images(attachment_ids: list[int]) -> bool:
    if not attachment_ids:
        return False
    with get_db() as conn:
        placeholders = ",".join("?" * len(attachment_ids))
        rows = conn.execute(
            f"SELECT mime FROM attachments WHERE id IN ({placeholders})",
            attachment_ids,
        ).fetchall()
    return any(r["mime"] in IMAGE_MIMES for r in rows)


def _validate_attachments(attachment_ids: list[int], user: dict) -> None:
    if not attachment_ids:
        return
    if len(attachment_ids) > 20:
        raise HTTPException(status_code=400, detail="Too many attachments")
    uid = _uid(user)
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT mime, filename, user_id FROM attachments WHERE id IN ({','.join('?' * len(attachment_ids))})",
            attachment_ids,
        ).fetchall()
    if len(rows) != len(set(attachment_ids)):
        raise HTTPException(status_code=400, detail="Attachment not found")
    for r in rows:
        if uid is not None and r["user_id"] != uid:
            raise HTTPException(status_code=404, detail="Attachment not found")
        if r["mime"] not in IMAGE_MIMES and not documents.is_document(r["mime"], r["filename"]):
            raise HTTPException(status_code=400, detail=f"Unsupported attachment type: {r['filename']}")


async def _stream_reply(request: ChatRequest, conversation_id: int, user: dict):
    include_images = _attachments_have_images(
        request.attachments
    ) or bool(IMAGE_MENTION_RE.search(request.message))
    messages = _get_history(conversation_id, include_images=include_images)

    settings = get_settings()
    primary, secondary = _configured_models()
    if include_images:
        model = settings.nim_vision_model
        candidates = [model]
    else:
        model = request.model or primary
        # Fallback: the other configured model, if different
        alt = secondary if model != secondary else primary
        candidates = [model] + ([alt] if alt and alt != model else [])

    # MCP tools are offered on text requests only — the vision model
    # path doesn't support tool calling. Per-user permissions are enforced
    # here and again at call time.
    mcp_tools: list[dict] = []
    if not include_images:
        try:
            mcp_tools = await mcp_manager.openai_tools(user)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to load MCP tools: %s", redact_text(str(exc)))
        mcp_tools = mcp_tools + memory.TOOL_DEFS + tracking.TOOL_DEFS
        if user.get("role") == "admin" and get_app_setting("audit_enabled") != "0":
            mcp_tools = mcp_tools + auditor.TOOL_DEFS
        if codeexec.tools_available_for(user):
            mcp_tools = mcp_tools + codeexec.TOOL_DEFS
        if user.get("role") == "admin" and get_app_setting("coder_enabled") != "0":
            mcp_tools = mcp_tools + coder.TOOL_DEFS
        if user.get("role") == "admin" and get_app_setting("android_enabled") != "0":
            mcp_tools = mcp_tools + android.TOOL_DEFS

    full_response = ""
    used_model = model
    completed = False
    used_tools = False
    for idx, candidate in enumerate(candidates):
        if completed:
            break
        attempt_text = ""
        emitted = False
        tool_rounds = 0
        convo = list(messages)
        usage_acc: dict[str, int] = {}
        mem_block = memory.system_block(request.message, _uid(user)) if not include_images else None
        rag_block = await rag.context_block(request.message, user, use_rag=request.use_rag)
        persona_block = _persona_block(conversation_id, user)
        context_block = "\n\n".join(b for b in (persona_block, mem_block, rag_block) if b)
        if context_block:
            convo.insert(0, {"role": "system", "content": context_block})
        try:
            while True:
                round_text = ""
                tool_calls: list[dict] = []
                round_usage: dict = {}
                async for kind, payload in nim.chat_completion_stream(
                    convo,
                    model=candidate,
                    temperature=request.temperature,
                    reasoning_effort=request.reasoning_effort,
                    tools=mcp_tools or None,
                    usage_out=round_usage,
                ):
                    emitted = True
                    if kind == "reasoning":
                        yield f"data: {json.dumps({'reasoning': payload})}\n\n"
                    elif kind == "content":
                        attempt_text += payload
                        round_text += payload
                        full_response += payload
                        yield f"data: {json.dumps({'delta': payload})}\n\n"
                    elif kind == "tool_calls":
                        tool_calls = payload
                for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    if round_usage.get(k):
                        usage_acc[k] = usage_acc.get(k, 0) + int(round_usage[k])
                if not tool_calls or tool_rounds >= MAX_TOOL_ROUNDS:
                    used_model = candidate
                    completed = True
                    _record_usage(user, candidate, usage_acc, conversation_id)
                    break
                tool_rounds += 1
                used_tools = True
                convo.append({
                    "role": "assistant",
                    "content": round_text,
                    "tool_calls": tool_calls,
                })
                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    name = fn.get("name", "")
                    try:
                        arguments = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        arguments = {}
                    yield f"data: {json.dumps({'tool_call': {'id': tc.get('id'), 'name': name, 'arguments': arguments}})}\n\n"
                    from ..services import agent_view as av
                    if av.intervention_active():
                        yield f"data: {json.dumps({'reasoning': '⏸ Agent paused — you have control of the browser. Release control to resume.'})}\n\n"
                        await av.wait_if_intervening()
                        yield f"data: {json.dumps({'reasoning': '▶ Agent resumed.'})}\n\n"
                    if name.startswith("memory__"):
                        result = memory.handle_tool(name, arguments, _uid(user))
                    elif name == "run_code":
                        try:
                            out = await codeexec.run_code(str(arguments.get("code", "")), user=user)
                            if out.startswith("Permission denied:"):
                                result = {"ok": False, "content": "", "error": out}
                            else:
                                result = {"ok": True, "content": out}
                        except Exception as exc:  # noqa: BLE001
                            result = {"ok": False, "content": "", "error": "Code execution failed"}
                            log.warning("run_code failed: %s", redact_text(str(exc)))
                    elif name == "run_shell":
                        try:
                            out = await codeexec.run_shell(
                                str(arguments.get("command", "")),
                                str(arguments.get("description", "")), user=user)
                            if out.startswith("Permission denied:"):
                                result = {"ok": False, "content": "", "error": out}
                            else:
                                result = {"ok": True, "content": out}
                        except Exception as exc:  # noqa: BLE001
                            result = {"ok": False, "content": "", "error": "Shell execution failed"}
                            log.warning("run_shell failed: %s", redact_text(str(exc)))
                    elif name == "delegate_to_coder":
                        if user.get("role") != "admin" or get_app_setting("coder_enabled") == "0":
                            result = {"ok": False, "content": "", "error": "delegate_to_coder requires an admin account and coder_enabled"}
                        else:
                            progress: asyncio.Queue = asyncio.Queue()
                            agent_task = asyncio.create_task(coder.delegate(
                                str(arguments.get("task", "")),
                                str(arguments.get("directory") or "default"),
                                on_progress=progress.put_nowait,
                                user=user,
                            ))
                            yield f"data: {json.dumps({'reasoning': '⚙ Coding agent started — streaming progress below.'})}\n\n"
                            while not agent_task.done():
                                try:
                                    line = await asyncio.wait_for(progress.get(), timeout=0.5)
                                except asyncio.TimeoutError:
                                    continue
                                yield f"data: {json.dumps({'reasoning': '⚙ ' + line[:300]})}\n\n"
                            while True:
                                try:
                                    line = progress.get_nowait()
                                except asyncio.QueueEmpty:
                                    break
                                yield f"data: {json.dumps({'reasoning': '⚙ ' + line[:300]})}\n\n"
                            try:
                                content = await agent_task
                                result = {"ok": True, "content": content}
                            except ValueError as exc:
                                result = {"ok": False, "content": "", "error": str(exc)}
                    elif name.startswith("android_") and (
                            user.get("role") != "admin"
                            or get_app_setting("android_enabled") == "0"):
                        result = {"ok": False, "content": "", "error": "android tools require an admin account and android_enabled"}
                    elif name == "android_status":
                        result = {"ok": True, "content": await android.status()}
                    elif name == "android_shell":
                        result = {"ok": True, "content": await android.shell(str(arguments.get("command", "")))}
                    elif name == "android_tap":
                        result = {"ok": True, "content": await android.tap(int(arguments.get("x", 0)), int(arguments.get("y", 0)))}
                    elif name == "android_swipe":
                        result = {"ok": True, "content": await android.swipe(
                            int(arguments.get("x1", 0)), int(arguments.get("y1", 0)),
                            int(arguments.get("x2", 0)), int(arguments.get("y2", 0)),
                            int(arguments.get("duration_ms") or 300))}
                    elif name == "android_input":
                        result = {"ok": True, "content": await android.input_text(str(arguments.get("text", "")))}
                    elif name == "android_key":
                        result = {"ok": True, "content": await android.key(str(arguments.get("keycode", "")))}
                    elif name == "android_launch":
                        result = {"ok": True, "content": await android.launch(str(arguments.get("package", "")))}
                    elif name == "android_screenshot":
                        result = {"ok": True, "content": await android.screenshot(user.get("id"))}
                    elif name == "android_install":
                        try:
                            result = {"ok": True, "content": await android.install(str(arguments.get("apk_path", "")))}
                        except ValueError as exc:
                            result = {"ok": False, "content": "", "error": str(exc)}
                    elif name == "track_package":
                        content = await tracking.track_package(str(arguments.get("number", "")))
                        result = {"ok": True, "content": content}
                    elif name.startswith("audit_"):
                        if user.get("role") != "admin" or get_app_setting("audit_enabled") == "0":
                            result = {"ok": False, "content": "", "error": "audit tools require an admin account and audit_enabled"}
                        else:
                            result = await auditor.handle_tool(name, arguments)
                    else:
                        result = await mcp_manager.call_tool(name, arguments, user=user)
                    preview = (result.get("content") or result.get("error") or "")[:200]
                    yield f"data: {json.dumps({'tool_result': {'id': tc.get('id'), 'name': name, 'ok': result['ok'], 'preview': preview}})}\n\n"
                    convo.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id"),
                        "content": result.get("content") or result.get("error") or "",
                    })
            break
        except Exception as exc:  # noqa: BLE001 - sanitized error, never raw details/secrets
            log.warning("chat upstream failure: %s", redact_text(str(exc)))
            if emitted or idx == len(candidates) - 1:
                yield f"data: {json.dumps({'error': 'Model request failed — check server logs'})}\n\n"
                if used_tools and request.telegram_notify:
                    await _notify_telegram(conversation_id, full_response, failed=True)
                return
            # Nothing emitted yet — silently retry on the fallback model

    _save_message(conversation_id, "assistant", full_response, model=used_model)
    if used_tools and request.telegram_notify:
        await _notify_telegram(conversation_id, full_response, failed=False)
    yield f"data: {json.dumps({'done': True, 'conversation_id': conversation_id})}\n\n"


def _persona_block(conversation_id: int, user: dict) -> str | None:
    """System prompt from the conversation's assigned prompt template, if any."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT pt.name, pt.system_prompt, pt.user_id FROM conversations c "
            "JOIN prompt_templates pt ON pt.id = c.template_id WHERE c.id = ?",
            (conversation_id,),
        ).fetchone()
    if row is None:
        return None
    if (row["user_id"] is not None and user.get("role") != "admin"
            and row["user_id"] != user.get("id")):
        return None
    return f"--- Persona: {row['name']} ---\n{row['system_prompt']}"


def _record_usage(user: dict, model: str, usage: dict, conversation_id: int | None = None) -> None:
    """Accumulate token counts into token_usage (per day/user/model) and conversation_usage."""
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    if not (prompt or completion):
        return
    uid = user.get("id") if user.get("role") != "admin" else -1
    if uid is None:
        uid = -1
    day = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO token_usage (day, user_id, model, prompt_tokens, completion_tokens)"
                " VALUES (?,?,?,?,?)"
                " ON CONFLICT(day, user_id, model) DO UPDATE SET"
                " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
                " completion_tokens = completion_tokens + excluded.completion_tokens",
                (day, uid, model, prompt, completion),
            )
            if conversation_id:
                conn.execute(
                    "INSERT INTO conversation_usage (conversation_id, model, prompt_tokens, completion_tokens)"
                    " VALUES (?,?,?,?)"
                    " ON CONFLICT(conversation_id, model) DO UPDATE SET"
                    " prompt_tokens = prompt_tokens + excluded.prompt_tokens,"
                    " completion_tokens = completion_tokens + excluded.completion_tokens",
                    (conversation_id, model, prompt, completion),
                )
    except Exception as exc:  # noqa: BLE001
        log.warning("token usage record failed: %r", exc)


@router.get("/usage")
def usage_summary(days: int = 7, user: dict = Depends(current_user)):
    """Token usage for the caller (admins see everyone)."""
    days = max(1, min(days, 90))
    is_admin = user.get("role") == "admin"
    uid = -1 if is_admin else (user.get("id") or -1)
    with get_db() as conn:
        if is_admin:
            scope_sql, params = "", ()
        else:
            scope_sql, params = " AND user_id = ?", (uid,)
        rows = conn.execute(
            "SELECT day, model, SUM(prompt_tokens) AS p, SUM(completion_tokens) AS c"
            " FROM token_usage"
            f" WHERE day >= date('now', ?) {scope_sql}"
            " GROUP BY day, model ORDER BY day DESC",
            (f"-{days} days", *params),
        ).fetchall()
    by_day: dict[str, dict] = {}
    by_model: dict[str, dict] = {}
    for r in rows:
        p, c = int(r["p"]), int(r["c"])
        d = by_day.setdefault(r["day"], {"prompt": 0, "completion": 0})
        d["prompt"] += p
        d["completion"] += c
        m = by_model.setdefault(r["model"], {"prompt": 0, "completion": 0})
        m["prompt"] += p
        m["completion"] += c
    today = by_day.get(time.strftime("%Y-%m-%d", time.gmtime()), {"prompt": 0, "completion": 0})
    return {
        "today": today,
        "days": [{"day": d, **v} for d, v in sorted(by_day.items(), reverse=True)],
        "by_model": [
            {"model": m, **v} for m, v in
            sorted(by_model.items(), key=lambda kv: -(kv[1]["prompt"] + kv[1]["completion"]))[:10]
        ],
    }


async def _notify_telegram(conversation_id: int, full_response: str, failed: bool) -> None:
    """Ping Telegram when an agent (tool-using) task finishes or fails."""
    try:
        from ..services import telegram
        with get_db() as conn:
            row = conn.execute(
                "SELECT title FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
        title = (row["title"] if row else "chat") or "chat"
        snippet = full_response.strip().replace("\n", " ")[:300]
        if failed:
            text = f"⚠️ Agent task failed\n\n{title}"
        else:
            text = f"✅ Task complete\n\n{title}\n\n{snippet}"
        await telegram.send_message(text)
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram notify failed: %r", exc)


def _uid(user: dict) -> int | None:
    return None if user.get("role") == "admin" else user["id"]


def _conv_exists_for_user(conversation_id: int, user: dict) -> bool:
    frag, params = conversation_scope(user)
    clauses = [c for c in (frag, "id = ?") if c]
    with get_db() as conn:
        return conn.execute(
            f"SELECT 1 FROM conversations WHERE {' AND '.join(clauses)}",
            (*params, conversation_id),
        ).fetchone() is not None


def _resolve_conversation(conversation_id: int | None, user: dict) -> int:
    if conversation_id is None:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO conversations (title, user_id) VALUES ('New chat', ?)",
                (_uid(user),),
            )
            return cur.lastrowid
    if not _conv_exists_for_user(conversation_id, user):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation_id


@router.post("/completions")
async def chat(request: ChatRequest, user: dict = Depends(current_user)):
    if not request.message.strip() and not request.attachments and request.edit_message_id is None:
        raise HTTPException(status_code=400, detail="Message or attachment required")
    _validate_attachments(request.attachments, user)

    if request.edit_message_id is not None:
        with get_db() as conn:
            row = conn.execute(
                "SELECT conversation_id, role FROM messages WHERE id = ?",
                (request.edit_message_id,),
            ).fetchone()
            if not row or row["role"] != "user":
                raise HTTPException(status_code=400, detail="Can only edit user messages")
            conversation_id = row["conversation_id"]
            if not _conv_exists_for_user(conversation_id, user):
                raise HTTPException(status_code=404, detail="Conversation not found")
            _require_conv_owner(conversation_id, user)
            conn.execute(
                "UPDATE messages SET content = ? WHERE id = ?",
                (request.message, request.edit_message_id),
            )
            conn.execute(
                "DELETE FROM messages WHERE conversation_id = ? AND id > ?",
                (conversation_id, request.edit_message_id),
            )
            if request.attachments:
                conn.execute(
                    "DELETE FROM message_attachments WHERE message_id = ?",
                    (request.edit_message_id,),
                )
        _link_attachments(request.edit_message_id, request.attachments, user)
    else:
        conversation_id = _resolve_conversation(request.conversation_id, user)
        msg_id = _save_message(conversation_id, "user", request.message)
        _link_attachments(msg_id, request.attachments, user)

    if request.stream:
        return StreamingResponse(
            _stream_reply(request, conversation_id, user),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    raise HTTPException(status_code=400, detail="Non-streaming not implemented yet")


class RegenRequest(BaseModel):
    model: str | None = Field(default=None, max_length=200)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    reasoning_effort: str | None = Field(default=None, max_length=20)
    use_rag: bool = True


@router.post("/{conversation_id}/regenerate")
async def regenerate(conversation_id: int, request: RegenRequest, user: dict = Depends(current_user)):
    if not _conv_exists_for_user(conversation_id, user):
        raise HTTPException(status_code=404, detail="Conversation not found")
    _require_conv_owner(conversation_id, user)
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, content FROM messages WHERE conversation_id = ? AND role = 'user' "
            "ORDER BY id DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=400, detail="No user message to respond to")
        conn.execute(
            "DELETE FROM messages WHERE conversation_id = ? AND id > ?",
            (conversation_id, row["id"]),
        )
        att_ids = [
            r["attachment_id"]
            for r in conn.execute(
                "SELECT attachment_id FROM message_attachments WHERE message_id = ?",
                (row["id"],),
            ).fetchall()
        ]

    chat_req = ChatRequest(
        conversation_id=conversation_id,
        message=row["content"],
        model=request.model,
        temperature=request.temperature,
        reasoning_effort=request.reasoning_effort,
        attachments=att_ids,
        use_rag=request.use_rag,
    )
    return StreamingResponse(
        _stream_reply(chat_req, conversation_id, user),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{conversation_id}/messages", response_model=list[MessageOut])
def list_messages(conversation_id: int, limit: int = 100, user: dict = Depends(current_user)):
    if not _conv_exists_for_user(conversation_id, user):
        raise HTTPException(status_code=404, detail="Conversation not found")
    limit = max(1, min(limit, 500))
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, role, content, model, created_at FROM messages "
            "WHERE conversation_id = ? ORDER BY id DESC LIMIT ?",
            (conversation_id, limit),
        ).fetchall()
        msg_ids = [r["id"] for r in rows]
        att_map: dict[int, list[AttachmentMeta]] = {}
        if msg_ids:
            placeholders = ",".join("?" * len(msg_ids))
            att_rows = conn.execute(
                f"SELECT ma.message_id, a.id, a.filename, a.mime, a.size "
                f"FROM message_attachments ma JOIN attachments a ON a.id = ma.attachment_id "
                f"WHERE ma.message_id IN ({placeholders}) ORDER BY a.id",
                msg_ids,
            ).fetchall()
            for ar in att_rows:
                att_map.setdefault(ar["message_id"], []).append(
                    AttachmentMeta(
                        id=ar["id"],
                        filename=ar["filename"],
                        mime=ar["mime"],
                        size=ar["size"],
                        url=f"/uploads/{ar['id']}/file",
                    )
                )

    out = []
    for r in reversed(rows):
        out.append(
            MessageOut(
                id=r["id"],
                role=r["role"],
                content=r["content"],
                model=r["model"],
                created_at=r["created_at"],
                attachments=att_map.get(r["id"], []),
            )
        )
    return out


class ForkRequest(BaseModel):
    message_id: int


@router.post("/{conversation_id}/fork")
def fork_conversation(conversation_id: int, body: ForkRequest,
                      user: dict = Depends(current_user)):
    """Copy this conversation up to and including message_id into a new chat."""
    if not _conv_exists_for_user(conversation_id, user):
        raise HTTPException(status_code=404, detail="Conversation not found")
    with get_db() as conn:
        src = conn.execute(
            "SELECT title FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        msg = conn.execute(
            "SELECT id FROM messages WHERE id = ? AND conversation_id = ?",
            (body.message_id, conversation_id),
        ).fetchone()
        if not msg:
            raise HTTPException(status_code=404, detail="Message not found")
        cur = conn.execute(
            "INSERT INTO conversations (title, user_id) VALUES (?, ?)",
            ((src["title"] or "Chat") + " (fork)", _uid(user)),
        )
        new_conv = cur.lastrowid
        rows = conn.execute(
            "SELECT id, role, content, model, created_at FROM messages "
            "WHERE conversation_id = ? AND id <= ? ORDER BY id",
            (conversation_id, body.message_id),
        ).fetchall()
        id_map = {}
        for r in rows:
            c = conn.execute(
                "INSERT INTO messages (conversation_id, role, content, model, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_conv, r["role"], r["content"], r["model"], r["created_at"]),
            )
            id_map[r["id"]] = c.lastrowid
        for old_mid, new_mid in id_map.items():
            atts = conn.execute(
                "SELECT ma.attachment_id, att.user_id AS owner_id "
                "FROM message_attachments ma JOIN attachments att ON att.id = ma.attachment_id "
                "WHERE ma.message_id = ?",
                (old_mid,),
            ).fetchall()
            for a in atts:
                # Forking a shared chat must never copy another user's files
                # into a chat the forker owns (which would expose their bytes).
                if user.get("role") != "admin" and a["owner_id"] != user.get("id"):
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO message_attachments (message_id, attachment_id) "
                    "VALUES (?, ?)", (new_mid, a["attachment_id"]))
    return {"id": new_conv}
