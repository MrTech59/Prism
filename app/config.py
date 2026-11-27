from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    nim_api_key: str = ""
    nim_chat_model: str = "nvidia/nemotron-3-ultra-550b-a55b"
    nim_chat_model_secondary: str = "moonshotai/kimi-k3.1-pro"
    nim_vision_model: str = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
    api_token: str = "changeme"
    host: str = "0.0.0.0"
    port: int = 8080
    database_url: str = "sqlite:///./data/ai_server.db"
    upload_dir: str = "./data/uploads"


@lru_cache
def get_settings() -> Settings:
    return Settings()
