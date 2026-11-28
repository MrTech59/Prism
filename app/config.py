from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    nim_api_key: str = ""
    nim_chat_model: str = "nvidia/nemotron-3-ultra-550b-a55b"
    nim_chat_model_secondary: str = "mistralai/mistral-large-4-1t-a52b"
    nim_vision_model: str = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
    api_token: str = "changeme"
    host: str = "0.0.0.0"
    port: int = 8080
    database_url: str = "sqlite:///./data/ai_server.db"
    upload_dir: str = "./data/uploads"
    nim_asr_url: str = "https://1598d209-5e27-4d3c-8079-4751568b1081.invocation.api.nvcf.nvidia.com/v1/audio/transcriptions"
    nim_asr_language: str = "en-US"
    tts_enabled: bool = True
    tts_voice_path: str = "./data/voices/en_US-lessac-medium.onnx"
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
