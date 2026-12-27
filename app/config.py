from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    nim_api_key: str = ""
    nim_chat_model: str = "nvidia/nemotron-3-ultra-550b-a55b"
    nim_chat_model_secondary: str = "mistralai/mistral-large-4-1t-a52b"
    nim_vision_model: str = "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
    # Empty by default: a known default ("changeme") would be an admin backdoor.
    api_token: str = ""
    host: str = "0.0.0.0"
    port: int = 8080
    database_url: str = "sqlite:///./data/ai_server.db"
    upload_dir: str = "./data/uploads"
    nim_asr_url: str = ""
    nim_asr_language: str = "en-US"
    tts_enabled: bool = True
    tts_voice_path: str = "./data/voices/en_US-lessac-medium.onnx"
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # --- security / deployment defaults -------------------------------
    # Comma-separated explicit browser origins. Wildcards are rejected.
    cors_allowed_origins: str = "http://localhost:8080,http://127.0.0.1:8080"
    # open | invite | closed. Installers ship "invite" via .env.example;
    # the library default stays "open" for backwards compatibility with
    # existing self-hosted setups unless configured otherwise.
    auth_registration_mode: str = "open"
    session_ttl_hours: int = 168
    login_max_attempts: int = 5
    login_window_seconds: int = 900
    login_ip_max_attempts: int = 20
    invitation_ttl_hours: int = 72

    # Execution host. Empty = run Docker locally / require explicit config.
    # Remote deployments set this to user@host for the docker host.
    code_exec_host: str = ""
    # Optional CDP endpoint for the agent-view browser panel.
    agent_view_cdp_url: str = ""
    # Optional upstream noVNC URL for the Android emulator pane.
    android_view_url: str = ""
    # Web-triggered git pull/pip install is privileged; disabled by default.
    self_update_enabled: bool = False
    # Optional trusted hosts middleware (comma-separated, empty disables).
    allowed_hosts: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
