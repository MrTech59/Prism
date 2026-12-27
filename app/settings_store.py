from .config import get_settings
from .db import get_db


def get_app_setting(key: str, default: str | None = None) -> str | None:
    """Returns None when unset, "" when explicitly cleared, else the value."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
    return row["value"] if row else default


def set_app_setting(key: str, value: str) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def delete_app_setting(key: str) -> None:
    with get_db() as conn:
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))


def nim_api_key() -> str:
    """Custom key from settings if set, otherwise the env-configured key."""
    return get_app_setting("nim_api_key") or get_settings().nim_api_key
