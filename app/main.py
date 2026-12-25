from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.api.auth import require_ops_auth
from app.api.chat import router as chat_router
from app.api.eval_hooks import router as eval_router
from app.api.ops import router as ops_router
from app.api.webhooks import router as webhooks_router
from app.config import get_settings
from app.db import init_db
from app.safety.pii import install_pii_log_filter
from app.tms.intake import background_poll_loop

STATIC_DIR = Path(__file__).parent / "static"


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        install_pii_log_filter()
        init_db()
        stop_event = asyncio.Event()
        task = None
        if os.getenv("ENABLE_BACKGROUND_WORKERS", "0") == "1":
            task = asyncio.create_task(background_poll_loop(stop_event))
        try:
            yield
        finally:
            stop_event.set()
            if task is not None:
                task.cancel()

    application = FastAPI(title="Dellivery NDR Rescue", version="1.0.0", lifespan=lifespan)
    # Eval endpoints exist ONLY when ENABLE_EVAL_HOOKS=1.
    if get_settings().enable_eval_hooks:
        application.include_router(eval_router)
    application.include_router(webhooks_router)
    application.include_router(chat_router)
    application.include_router(ops_router)

    if STATIC_DIR.exists():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @application.get("/", response_class=HTMLResponse)
    async def landing() -> str:
        return (
            "<!doctype html><html><head><meta charset='utf-8'><title>Dellivery NDR Rescue</title>"
            "<link rel='stylesheet' href='/static/styles.css'></head>"
            "<body><main class='landing'><h1>Dellivery NDR Rescue</h1>"
            "<p>Multilingual COD failed-delivery rescue agent with idempotent TMS write-back, safety guardrails, and live ops desk.</p>"
            "<div class='landing-actions'>"
            "<a class='btn btn-primary' href='/ops'>Open Ops Console</a>"
            "<a class='btn' href='/chat'>Open Customer Web Chat</a>"
            "</div></main></body></html>"
        )

    @application.get("/chat")
    async def chat_page():
        return FileResponse(STATIC_DIR / "chat.html")

    @application.get("/ops", dependencies=[Depends(require_ops_auth)])
    async def ops_page():
        return FileResponse(STATIC_DIR / "ops.html")

    @application.get("/health")
    @application.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()
