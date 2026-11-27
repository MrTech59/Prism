from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..auth import require_auth
from ..config import get_settings
from ..services import asr, tts

router = APIRouter(prefix="/voice", tags=["voice"], dependencies=[Depends(require_auth)])

MAX_AUDIO_SIZE = 25 * 1024 * 1024  # 25 MB


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    voice: str | None = None


@router.get("/voices")
def list_voices():
    return {"voices": tts.available_voices(), "default": get_settings().tts_voice_path}


@router.post("/transcribe")
async def transcribe(file: UploadFile):
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio file")
    if len(data) > MAX_AUDIO_SIZE:
        raise HTTPException(status_code=400, detail="Audio file too large")
    try:
        text = await asr.transcribe(data, file.filename or "audio.wav", file.content_type)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Transcription failed: {exc}") from exc
    return {"text": text}


@router.post("/speak")
def speak(body: SpeakRequest):
    settings = get_settings()
    if not settings.tts_enabled:
        raise HTTPException(status_code=503, detail="TTS is disabled")
    try:
        wav = tts.synthesize_wav(body.text, body.voice)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"TTS failed: {exc}") from exc
    return Response(content=wav, media_type="audio/wav")
