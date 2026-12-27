import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import get_settings
from ..settings_store import get_app_setting, nim_api_key, set_app_setting

NIM_BASE_URL = "https://integrate.api.nvidia.com/v1"


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {nim_api_key()}",
        "Content-Type": "application/json",
    }


async def chat_completion_stream(
    messages: list[dict],
    model: str | None = None,
    temperature: float = 0.7,
    max_tokens: int | None = None,
    reasoning_effort: str | None = None,
    tools: list[dict] | None = None,
    usage_out: dict | None = None,
) -> AsyncIterator[tuple[str, Any]]:
    """Yield (kind, payload) tuples from the NIM chat completions endpoint.

    kind is "reasoning" for chain-of-thought deltas, "content" for the
    final answer deltas, or "tool_calls" once per response carrying the
    fully-accumulated OpenAI-style tool_calls list (arguments as a JSON
    string, per the API contract).
    """
    settings = get_settings()
    payload = {
        "model": model or settings.nim_chat_model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    tool_acc: dict[int, dict] = {}

    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0)) as client:
        async with client.stream(
            "POST",
            f"{NIM_BASE_URL}/chat/completions",
            headers=_headers(),
            json=payload,
        ) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line.removeprefix("data:").strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    if usage_out is not None and chunk.get("usage"):
                        usage_out.update(chunk["usage"])
                    continue  # final usage chunk has an empty choices list
                choice = choices[0]
                delta_obj = choice.get("delta", {})
                # Reasoning models (e.g. kimi-k3.1-pro) emit reasoning_content
                # before the final answer in delta.content.
                reasoning = delta_obj.get("reasoning_content")
                if reasoning:
                    yield ("reasoning", reasoning)
                content = delta_obj.get("content")
                if content:
                    yield ("content", content)
                for tc in delta_obj.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    acc = tool_acc.setdefault(
                        idx,
                        {"id": "", "type": "function",
                         "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        acc["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        acc["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        acc["function"]["arguments"] += fn["arguments"]
                # Don't break on finish_reason="tool_calls" — the usage
                # chunk follows it and we want to capture token counts.
            if tool_acc:
                yield (
                    "tool_calls",
                    [tool_acc[i] for i in sorted(tool_acc)],
                )


async def list_models() -> list[dict]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{NIM_BASE_URL}/models",
            headers=_headers(),
        )
        resp.raise_for_status()
        return resp.json().get("data", [])


def dead_models() -> list[str]:
    """Models that advertised themselves but failed a live probe."""
    try:
        return json.loads(get_app_setting("nim_dead_models") or "[]")
    except Exception:  # noqa: BLE001
        return []


async def probe_model(model_id: str) -> bool:
    """True if the model actually serves a minimal request."""
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                f"{NIM_BASE_URL}/chat/completions",
                headers=_headers(),
                json={
                    "model": model_id,
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 1,
                    "temperature": 0,
                },
            )
            return resp.status_code == 200
    except Exception:  # noqa: BLE001
        return False


async def rescan_models() -> dict:
    """Probe every advertised model; cache the ones that don't serve."""
    models = await list_models()
    ids = [m["id"] for m in models]
    sem = asyncio.Semaphore(6)

    async def check(mid: str):
        async with sem:
            return mid, await probe_model(mid)

    results = await asyncio.gather(*(check(i) for i in ids))
    dead = sorted(mid for mid, ok in results if not ok)
    set_app_setting("nim_dead_models", json.dumps(dead))
    set_app_setting("nim_models_scanned_at", str(int(time.time())))
    return {"total": len(ids), "dead": dead}
