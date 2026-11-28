import io
import re
import wave
from functools import lru_cache
from pathlib import Path

import httpx

from ..config import get_settings

HF_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main"

# Curated English voices available for one-click download.
CATALOG = [
    {"id": "en_US-lessac-medium", "name": "Lessac (US male)", "path": "en/en_US/lessac/medium"},
    {"id": "en_US-amy-medium", "name": "Amy (US female)", "path": "en/en_US/amy/medium"},
    {"id": "en_US-hfc_female-medium", "name": "HFC Female (US)", "path": "en/en_US/hfc_female/medium"},
    {"id": "en_US-hfc_male-medium", "name": "HFC Male (US)", "path": "en/en_US/hfc_male/medium"},
    {"id": "en_US-libritts_r-medium", "name": "LibriTTS-R (US multi-speaker)", "path": "en/en_US/libritts_r/medium"},
    {"id": "en_US-arctic-medium", "name": "Arctic (US male)", "path": "en/en_US/arctic/medium"},
    {"id": "en_US-bryce-medium", "name": "Bryce (US male)", "path": "en/en_US/bryce/medium"},
    {"id": "en_US-harry-medium", "name": "Harry (US male)", "path": "en/en_US/harry/medium"},
    {"id": "en_GB-alan-medium", "name": "Alan (British male)", "path": "en/en_GB/alan/medium"},
    {"id": "en_GB-cori-medium", "name": "Cori (British female)", "path": "en/en_GB/cori/medium"},
    {"id": "en_GB-jenny_dioco-medium", "name": "Jenny Dioco (British female)", "path": "en/en_GB/jenny_dioco/medium"},
    {"id": "en_GB-northern_english_male-medium", "name": "Northern English Male", "path": "en/en_GB/northern_english_male/medium"},
]


def catalog() -> list[dict]:
    return [{"id": c["id"], "name": c["name"]} for c in CATALOG]


def _catalog_entry(voice_id: str) -> dict | None:
    return next((c for c in CATALOG if c["id"] == voice_id), None)


def _sanitize_stem(stem: str) -> str:
    stem = Path(stem).stem
    if not re.fullmatch(r"[A-Za-z0-9_-]+", stem):
        raise ValueError(f"Invalid voice name: {stem}")
    return stem


def install_voice(stem: str, onnx_bytes: bytes, config_bytes: bytes | None = None) -> str:
    """Write a voice into the voices dir. Returns the voice stem."""
    stem = _sanitize_stem(stem)
    d = _voices_dir()
    d.mkdir(parents=True, exist_ok=True)
    onnx_path = d / f"{stem}.onnx"
    onnx_path.write_bytes(onnx_bytes)
    if config_bytes is not None:
        (d / f"{stem}.onnx.json").write_bytes(config_bytes)
    if not (d / f"{stem}.onnx.json").exists():
        onnx_path.unlink(missing_ok=True)
        raise ValueError(f"Missing {stem}.onnx.json config for voice '{stem}'")
    return stem


def delete_voice(stem: str) -> None:
    stem = _sanitize_stem(stem)
    d = _voices_dir()
    (d / f"{stem}.onnx").unlink(missing_ok=True)
    (d / f"{stem}.onnx.json").unlink(missing_ok=True)


async def fetch_voice_config(voice_id: str) -> bytes:
    """Download just the .onnx.json for a catalog voice (for uploads missing config)."""
    entry = _catalog_entry(voice_id)
    if not entry:
        raise ValueError(f"Voice '{voice_id}' is not in the catalog")
    url = f"{HF_BASE}/{entry['path']}/{voice_id}.onnx.json"
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.content


async def download_voice(voice_id: str) -> str:
    """Download a catalog voice (.onnx + .onnx.json) from HuggingFace."""
    entry = _catalog_entry(voice_id)
    if not entry:
        raise ValueError(f"Voice '{voice_id}' is not in the catalog")
    stem = _sanitize_stem(voice_id)
    base = f"{HF_BASE}/{entry['path']}/{voice_id}"
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0), follow_redirects=True) as client:
        onnx_resp = await client.get(f"{base}.onnx")
        onnx_resp.raise_for_status()
        cfg_resp = await client.get(f"{base}.onnx.json")
        cfg_resp.raise_for_status()
    return install_voice(stem, onnx_resp.content, cfg_resp.content)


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
    candidate = (_voices_dir() / f"{Path(voice).stem}.onnx").resolve()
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
