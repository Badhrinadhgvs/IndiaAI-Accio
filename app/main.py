from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.api.chat import router as chat_router
from app.api.eval_hooks import router as eval_router
from app.api.ops import router as ops_router
from app.api.webhooks import router as webhooks_router
from app.db import init_db
from app.safety.pii import install_pii_log_filter
from app.tms.intake import background_poll_loop

STATIC_DIR = Path(__file__).parent / "static"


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


app = FastAPI(title="Dellivery NDR Rescue", version="0.4.0", lifespan=lifespan)
app.include_router(eval_router)
app.include_router(webhooks_router)
app.include_router(chat_router)
app.include_router(ops_router)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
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


@app.get("/chat")
async def chat_page():
    return FileResponse(STATIC_DIR / "chat.html")


@app.get("/ops")
async def ops_page():
    return FileResponse(STATIC_DIR / "ops.html")


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
