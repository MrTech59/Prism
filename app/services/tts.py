import io
import wave
from functools import lru_cache
from pathlib import Path

from ..config import get_settings


@lru_cache
def _voice():
    from piper import PiperVoice

    path = Path(get_settings().tts_voice_path)
    if not path.exists():
        raise FileNotFoundError(f"TTS voice model not found: {path}")
    return PiperVoice.load(str(path))


def synthesize_wav(text: str) -> bytes:
    """Synthesize text to WAV bytes using the local Piper voice."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        _voice().synthesize_wav(text[:4000], wav)
    return buf.getvalue()
