import json
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..auth import require_admin, require_auth
from ..config import get_settings
from ..services import asr, tts

router = APIRouter(prefix="/voice", tags=["voice"], dependencies=[Depends(require_auth)])

MAX_AUDIO_SIZE = 25 * 1024 * 1024  # 25 MB


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    voice: str | None = None


@router.get("/voices")
def list_voices():
    return {"voices": tts.available_voices(),
            "default": Path(get_settings().tts_voice_path).name}


@router.get("/catalog")
def voice_catalog():
    return {"voices": tts.catalog()}


class VoiceFetchIn(BaseModel):
    voice: str


@router.post("/voices/fetch")
async def fetch_voice(body: VoiceFetchIn, admin: dict = Depends(require_admin)):
    try:
        stem = await tts.download_voice(body.voice)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Voice download failed") from None
    return {"installed": stem, "voices": tts.available_voices()}


@router.post("/voices/upload")
async def upload_voice(
    admin: dict = Depends(require_admin),
    file: UploadFile = File(...),
    config: UploadFile | None = File(None),
):
    if not (file.filename or "").lower().endswith(".onnx"):
        raise HTTPException(status_code=400, detail="Voice model must be a .onnx file")
    onnx = await file.read(150 * 1024 * 1024 + 1)
    if not onnx:
        raise HTTPException(status_code=400, detail="Empty voice file")
    if len(onnx) > 150 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Voice file too large")
    stem = (file.filename or "voice").removesuffix(".onnx")
    cfg_bytes = await config.read(2 * 1024 * 1024 + 1) if config else None
    if cfg_bytes is not None and len(cfg_bytes) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Voice config file too large")
    if cfg_bytes is not None and not cfg_bytes:
        cfg_bytes = None
    if cfg_bytes is not None:
        try:
            parsed = json.loads(cfg_bytes.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError
        except Exception:
            raise HTTPException(status_code=400, detail="Voice config must be valid JSON") from None
    if cfg_bytes is None and stem in {c["id"] for c in tts.CATALOG}:
        try:
            cfg_bytes = await tts.fetch_voice_config(stem)
        except Exception:
            pass
    try:
        installed = tts.install_voice(stem, onnx, cfg_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="Voice installation failed") from None
    return {"installed": installed, "voices": tts.available_voices()}


@router.delete("/voices/{name}")
def delete_voice(name: str, admin: dict = Depends(require_admin)):
    try:
        tts.delete_voice(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"voices": tts.available_voices()}


@router.post("/transcribe")
async def transcribe(file: UploadFile):
    data = await file.read(MAX_AUDIO_SIZE + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio file")
    if len(data) > MAX_AUDIO_SIZE:
        raise HTTPException(status_code=400, detail="Audio file too large")
    try:
        text = await asr.transcribe(data, file.filename or "audio.wav", file.content_type)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=502, detail="Transcription failed") from None
    return {"text": text}


@router.post("/speak")
def speak(body: SpeakRequest):
    settings = get_settings()
    if not settings.tts_enabled:
        raise HTTPException(status_code=503, detail="TTS is disabled")
    try:
        wav = tts.synthesize_wav(body.text, body.voice)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=500, detail="TTS failed") from None
    return Response(content=wav, media_type="audio/wav")
