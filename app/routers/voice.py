from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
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


@router.get("/catalog")
def voice_catalog():
    return {"voices": tts.catalog()}


class VoiceFetchIn(BaseModel):
    voice: str


@router.post("/voices/fetch")
async def fetch_voice(body: VoiceFetchIn):
    try:
        stem = await tts.download_voice(body.voice)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Voice download failed: {exc}") from exc
    return {"installed": stem, "voices": tts.available_voices()}


@router.post("/voices/upload")
async def upload_voice(
    file: UploadFile = File(...),
    config: UploadFile | None = File(None),
):
    onnx = await file.read()
    if not onnx:
        raise HTTPException(status_code=400, detail="Empty voice file")
    if len(onnx) > 150 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Voice file too large")
    stem = (file.filename or "voice").removesuffix(".onnx")
    cfg_bytes = await config.read() if config else None
    if cfg_bytes is not None and not cfg_bytes:
        cfg_bytes = None
    if cfg_bytes is None and stem in {c["id"] for c in tts.CATALOG}:
        try:
            cfg_bytes = await tts.fetch_voice_config(stem)
        except Exception:
            pass
    try:
        installed = tts.install_voice(stem, onnx, cfg_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"installed": installed, "voices": tts.available_voices()}


@router.delete("/voices/{name}")
def delete_voice(name: str):
    try:
        tts.delete_voice(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"voices": tts.available_voices()}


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
