"""After Hours Quotes web chat + Sales IVR pipeline API."""

from __future__ import annotations

import hmac
import logging
import os
import threading
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from sales_ivr.errors import SessionBusy, StoreUnavailable
from sales_ivr.telemetry.ledger import summary as pulse_summary
from sales_ivr.telemetry.logs import configure_logging, log_context
from sales_ivr.telemetry.metrics import start_metrics_server
from sales_ivr.web import limits
from sales_ivr.web.chat_service import create_chat, handle_user_message, run_pending_quote
from sales_ivr.web.sessions import ChatSession, get_store

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
MIN_ADMIN_PASSWORD_LENGTH = 12

# Quotes hold a worker thread for several model calls. Keep some threads free for chat.
_QUOTE_SLOTS = threading.BoundedSemaphore(int(os.environ.get("MAX_CONCURRENT_QUOTES", "8")))


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    configure_logging()
    if not _admin_password():
        logger.warning("Pulse panel is off: set PULSE_ADMIN_PASSWORD (12+ characters) to use it")
    # ClusterIP only. The public load balancer does not forward this port.
    start_metrics_server()
    yield


app = FastAPI(
    title="After Hours Quotes",
    description="Conversational quote agent backed by the Sales IVR agent pipeline",
    version="0.2.0",
    lifespan=_lifespan,
)


@app.exception_handler(SessionBusy)
def _session_busy(_request: Request, _exc: SessionBusy) -> JSONResponse:
    return JSONResponse(
        status_code=409, content={"detail": "I'm still working on your last message."}
    )


@app.exception_handler(StoreUnavailable)
def _store_unavailable(_request: Request, exc: StoreUnavailable) -> JSONResponse:
    logger.error("session store unavailable: %s", exc)
    return JSONResponse(
        status_code=503, content={"detail": "Chat is unavailable. Please try again shortly."}
    )


class ChatStartResponse(BaseModel):
    session_id: str
    reply: str
    step: str


class ChatMessageRequest(BaseModel):
    session_id: str = Field(max_length=64)
    message: str = Field(min_length=1, max_length=2000)
    channel: Literal["web_chat", "voice"] | None = None


class ChatQuoteRequest(BaseModel):
    session_id: str = Field(max_length=64)


class PulseAdminRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


def _admin_password() -> str | None:
    """The configured panel password, or None when unset or too short to be safe."""

    password = os.environ.get("PULSE_ADMIN_PASSWORD", "")
    return password if len(password) >= MIN_ADMIN_PASSWORD_LENGTH else None


def _load(session_id: str) -> ChatSession:
    chat = get_store().load(session_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat session not found. Start a new chat.")
    return chat


@contextmanager
def _exclusive(session_id: str) -> Iterator[ChatSession]:
    """Load a chat under its lock and save it if the request succeeds."""

    with log_context(session_id=session_id), get_store().lock(session_id):
        chat = _load(session_id)
        yield chat
        get_store().save(chat)


@app.get("/api/health")
async def health() -> dict[str, str]:
    """Liveness. Async, so busy worker threads cannot make a working process look dead."""

    return {"status": "ok", "service": "firstpass-quotes"}


@app.get("/api/ready")
def ready() -> dict[str, str]:
    """Readiness: this pod can reach its session store. Fails with 503 when it cannot."""

    get_store().ping()
    return {"status": "ready"}


@app.post("/api/chat/start", response_model=ChatStartResponse)
def chat_start(
    request: Request,
    channel: Literal["web_chat", "voice"] = Query(default="web_chat"),
) -> ChatStartResponse:
    limits.enforce(limits.START, request)
    chat = create_chat(channel=channel)
    return ChatStartResponse(
        session_id=chat.session_id,
        reply=chat.messages[-1]["content"],
        step=chat.step,
    )


@app.post("/api/chat/message")
def chat_message(body: ChatMessageRequest, request: Request) -> dict[str, Any]:
    limits.enforce(limits.MESSAGE, request)
    with _exclusive(body.session_id) as chat:
        return handle_user_message(chat, body.message, channel=body.channel)


@app.post("/api/chat/quote")
def chat_quote(body: ChatQuoteRequest, request: Request) -> dict[str, Any]:
    with _exclusive(body.session_id) as chat:
        if chat.quotes_requested >= limits.MAX_QUOTES_PER_CHAT:
            raise HTTPException(
                status_code=429, detail="This chat has reached its quote limit. Start a new chat."
            )
        limits.enforce(limits.QUOTE, request)
        if not _QUOTE_SLOTS.acquire(blocking=False):
            raise HTTPException(
                status_code=503,
                detail="We're pricing a lot of quotes right now. Please try again in a moment.",
                headers={"Retry-After": "10"},
            )
        try:
            chat.quotes_requested += 1
            return run_pending_quote(chat)
        finally:
            _QUOTE_SLOTS.release()


@app.get("/api/chat/{session_id}")
def chat_state(session_id: str) -> dict[str, Any]:
    chat = _load(session_id)
    return {
        "session_id": chat.session_id,
        "step": chat.step,
        "messages": chat.messages,
        "context": chat.context(),
        "quote_revisions": len(chat.quote_history) + (1 if chat.pipeline_result else 0),
        "result": chat.pipeline_result,
    }


@app.post("/api/admin/pulse")
def admin_pulse(body: PulseAdminRequest, request: Request) -> dict[str, Any]:
    expected = _admin_password()
    if expected is None:
        raise HTTPException(status_code=404, detail="Pulse is not enabled")
    limits.enforce(limits.ADMIN, request)
    if not hmac.compare_digest(body.password.encode(), expected.encode()):
        limits.enforce(limits.ADMIN_FAILURE, request)
        raise HTTPException(status_code=401, detail="Wrong password")
    return pulse_summary()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/robots.txt")
def robots() -> FileResponse:
    return FileResponse(STATIC_DIR / "robots.txt", media_type="text/plain")


@app.get("/sitemap.xml")
def sitemap() -> FileResponse:
    return FileResponse(STATIC_DIR / "sitemap.xml", media_type="application/xml")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def main() -> None:
    import uvicorn

    uvicorn.run(
        "sales_ivr.web.app:app",
        # Containers set their own bind address. Locally, stay off the network.
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        reload=False,
    )


if __name__ == "__main__":
    main()
