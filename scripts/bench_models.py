"""Benchmark time-to-first-token and total time for configured chat models."""
import asyncio
import os
import time

import httpx
from dotenv import load_dotenv

load_dotenv()

NIM_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
MODELS = [
    os.environ.get("NIM_CHAT_MODEL", "moonshotai/kimi-k3.1-pro"),
    os.environ.get("NIM_CHAT_MODEL_SECONDARY", "nvidia/nemotron-3-ultra-550b-a55b"),
]


async def bench(model: str) -> None:
    headers = {
        "Authorization": f"Bearer {os.environ['NIM_API_KEY']}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with just the word: pong"}],
        "stream": True,
        "reasoning_effort": "low",
        "max_tokens": 512,
    }
    t0 = time.monotonic()
    ttfb = None
    content = ""
    reasoning = 0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0)) as client:
            async with client.stream("POST", NIM_URL, headers=headers, json=payload) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line.removeprefix("data:").strip()
                    if data == "[DONE]":
                        break
                    if ttfb is None:
                        ttfb = time.monotonic() - t0
                    import json
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {})
                    reasoning += len(delta.get("reasoning_content") or "")
                    content += delta.get("content") or ""
        total = time.monotonic() - t0
        print(
            f"{model}\n  first token: {ttfb:.1f}s | total: {total:.1f}s "
            f"| reply: {content.strip()[:60]!r} | reasoning chars: {reasoning}"
        )
    except Exception as exc:
        print(f"{model}\n  FAILED after {time.monotonic() - t0:.1f}s: {exc!r}")


async def main() -> None:
    for model in MODELS:
        await bench(model)


if __name__ == "__main__":
    asyncio.run(main())
