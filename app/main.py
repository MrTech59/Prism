import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import get_settings
from .db import init_db
from .routers import audit, auth, chat, conversations, mcp, memory, notifications, projects, schedule, settings, templates, uploads, voice, workspace
from .services import auditor, discovery, scheduler, telegram_bot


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


app = FastAPI(title="AI Server", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten once the Android app / web UI is defined
    allow_methods=["*"],
    allow_headers=["*"],
)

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
