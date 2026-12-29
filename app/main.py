import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import get_settings
from .db import init_db
from .routers import audit, auth, chat, conversations, mcp, memory, notifications, projects, schedule, settings, templates, uploads, voice, workspace
from .security import install_log_redaction, redact_text
from .services import auditor, discovery, scheduler, telegram_bot

log = logging.getLogger(__name__)
install_log_redaction()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    tg_task = telegram_bot.start()
    sch_task = scheduler.start()
    audit_task = auditor.start()
    disc_task = discovery.start()
    yield
    tg_task.cancel()
    sch_task.cancel()
    audit_task.cancel()
    disc_task.cancel()


app = FastAPI(title="AI Server", version="1.0.0", lifespan=lifespan)


def _configured_origins() -> list[str]:
    raw = get_settings().cors_allowed_origins or ""
    origins: list[str] = []
    for item in raw.split(","):
        origin = item.strip().rstrip("/")
        if not origin or origin == "*":
            continue
        if not (origin.startswith("http://") or origin.startswith("https://")):
            continue
        origins.append(origin)
    return origins


app.add_middleware(
    CORSMiddleware,
    allow_origins=_configured_origins(),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    expose_headers=["Content-Disposition"],
)

_hosts = [h.strip() for h in (get_settings().allowed_hosts or "").split(",") if h.strip()]
if _hosts:
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_hosts)

_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    headers.setdefault("Referrer-Policy", "no-referrer")
    headers.setdefault("Permissions-Policy", "camera=(), geolocation=(), microphone=(self)")
    headers.setdefault("Content-Security-Policy", _CSP)
    headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    headers.setdefault("X-XSS-Protection", "0")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    if proto == "https":
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Do not echo raw input values (which may contain passwords/tokens).
    safe_errors = []
    for err in exc.errors():
        safe_errors.append({
            "type": err.get("type"),
            "loc": err.get("loc"),
            "msg": err.get("msg"),
        })
    return JSONResponse(status_code=422, content={"detail": safe_errors})


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, str):
        detail = redact_text(detail)
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    log.error("Unhandled error on %s: %s", request.url.path, redact_text(str(exc)))
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


app.include_router(auth.router)
app.include_router(chat.router)
app.include_router(conversations.router)
app.include_router(uploads.router)
app.include_router(voice.router)
app.include_router(settings.router)
app.include_router(schedule.router)
app.include_router(projects.router)
app.include_router(memory.router)
app.include_router(workspace.router)
app.include_router(mcp.router)
app.include_router(mcp.public_router)
app.include_router(notifications.router)
app.include_router(templates.router)
app.include_router(audit.router)
app.include_router(audit.webhook_router)

app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/health")
def health():
    return {"status": "ok"}
