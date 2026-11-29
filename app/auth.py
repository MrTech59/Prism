from fastapi import Depends, HTTPException, Request, status

from .config import get_settings
from .settings_store import get_app_setting


def require_auth(request: Request) -> None:
    settings = get_settings()
    token = None
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:]
    if token is None:
        token = request.query_params.get("token")
    # A token saved via Settings overrides the .env API_TOKEN
    expected = get_app_setting("api_token") or settings.api_token
    if token != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
