import json
from collections.abc import AsyncIterator

import httpx

from ..config import get_settings
from ..settings_store import nim_api_key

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
) -> AsyncIterator[tuple[str, str]]:
    """Yield (kind, text) tuples from the NIM chat completions endpoint.

    kind is "reasoning" for chain-of-thought deltas or "content" for the
    final answer deltas.
    """
    settings = get_settings()
    payload = {
        "model": model or settings.nim_chat_model,
        "messages": messages,
        "temperature": temperature,
        "stream": True,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort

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
                    continue  # final usage chunk has an empty choices list
                delta_obj = choices[0].get("delta", {})
                # Reasoning models (e.g. kimi-k3.1-pro) emit reasoning_content
                # before the final answer in delta.content.
                reasoning = delta_obj.get("reasoning_content")
                if reasoning:
                    yield ("reasoning", reasoning)
                content = delta_obj.get("content")
                if content:
                    yield ("content", content)


async def list_models() -> list[dict]:
    settings = get_settings()
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(
            f"{NIM_BASE_URL}/models",
            headers=_headers(),
        )
        resp.raise_for_status()
        return resp.json().get("data", [])
