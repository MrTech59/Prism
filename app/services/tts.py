import io
import wave
from functools import lru_cache
from pathlib import Path

from ..config import get_settings


def _voices_dir() -> Path:
    return Path(get_settings().tts_voice_path).parent


def available_voices() -> list[str]:
    d = _voices_dir()
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.onnx"))


def _resolve_voice(voice: str | None) -> Path:
    settings = get_settings()
    if not voice:
        return Path(settings.tts_voice_path)
    candidate = (_voices_dir() / f"{Path(voice).name}.onnx").resolve()
    if candidate.parent != _voices_dir().resolve() or not candidate.exists():
        raise FileNotFoundError(f"Unknown voice: {voice}")
    return candidate


@lru_cache
def _voice(path_str: str):
    from piper import PiperVoice

    return PiperVoice.load(path_str)


def synthesize_wav(text: str, voice: str | None = None) -> bytes:
    """Synthesize text to WAV bytes using a local Piper voice."""
    voice_path = _resolve_voice(voice)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        _voice(str(voice_path)).synthesize_wav(text[:4000], wav)
    return buf.getvalue()
