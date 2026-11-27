from fastapi import Depends, HTTPException, Request, status

from .config import get_settings


def require_auth(request: Request) -> None:
    settings = get_settings()
    token = None
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:]
    if token is None:
        token = request.query_params.get("token")
    if token != settings.api_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API token",
            headers={"WWW-Authenticate": "Bearer"},
        )
