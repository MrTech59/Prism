import httpx

from ..config import get_settings
from ..settings_store import nim_api_key


async def transcribe(audio_bytes: bytes, filename: str, mime: str | None) -> str:
    """Send audio to the NIM ASR endpoint, return transcript text."""
    settings = get_settings()
    if not settings.nim_asr_url:
        raise RuntimeError("NIM_ASR_URL is not configured")
    data = {}
    if settings.nim_asr_language:
        data["language"] = settings.nim_asr_language
    async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        resp = await client.post(
            settings.nim_asr_url,
            headers={"Authorization": f"Bearer {nim_api_key()}"},
            files={"file": (filename, audio_bytes, mime or "audio/wav")},
            data=data,
        )
        resp.raise_for_status()
        payload = resp.json()
    if isinstance(payload, dict):
        return (payload.get("text") or "").strip()
    return str(payload).strip()
