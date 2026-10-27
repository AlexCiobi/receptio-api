"""Receptio API entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import db
from app.channels.voice.llm import router as voice_llm_router
from app.channels.voice.router import router as voice_router
from app.channels.web.router import router as web_router
from app.channels.whatsapp.router import router as whatsapp_router
from app.config import settings
from app.core.deps import Dependencies
from app.core.orchestrator import Orchestrator
from app.events import bus

# Importing registers the @bus.on handlers. Must be at module level: an
# `import app.…` inside lifespan() binds the name `app` locally and shadows the
# FastAPI instance passed in as the parameter.
import app.events.handlers.automations  # noqa: E402,F401
import app.playground.expiry  # noqa: E402,F401
from app.playground import sandbox as playground_sandbox
from app.playground.router import router as playground_router
from app.repos import (
    BusinessRepo,
    CallRepo,
    ContactRepo,
    DedupRepo,
    ConversationRepo,
    InternalBooking,
    KnowledgeBaseRepo,
    RetrievalRepo,
)

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


class Repos:
    """Everything the channels need that is not the orchestrator itself."""

    def __init__(self) -> None:
        self.businesses = BusinessRepo()
        self.conversations = ConversationRepo()
        self.contacts = ContactRepo()
        self.calls = CallRepo()
        self.dedup = DedupRepo()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.connect()

    conversations = ConversationRepo()
    app.state.repos = Repos()
    app.state.repos.conversations = conversations
    app.state.orchestrator = Orchestrator(
        Dependencies(
            kb=KnowledgeBaseRepo(),
            retrieval=RetrievalRepo(),
            conversations=conversations,
            contacts=ContactRepo(),
            booking=InternalBooking(),
        )
    )

    # Sandboxes that fell due while the host was asleep. The outbox would get
    # to them too, but not before a visitor with a stale key had hit a 404
    # that should have been there already.
    purged = await playground_sandbox.purge_expired()
    if purged:
        logger.info("purged %d expired sandboxes", purged)

    worker = asyncio.create_task(bus.run_forever())

    logger.info("recepta-api ready (model=%s)", settings.model)
    yield

    worker.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await worker
    await db.disconnect()


app = FastAPI(title="Receptio API", version="0.1.0", lifespan=lifespan)

# The widget is meant to be embedded on any client's website, so the browser
# preflights its POST and any origin has to be allowed. That is not a hole: the
# request carries a `widget_key`, which is what decides whose knowledge base
# answers, and a key belongs to one business. Credentials are off, so no cookie
# of ours ever rides along with a third-party page's request.
#
# The webhooks are called server to server and never preflight; they authenticate
# on their own, by HMAC for WhatsApp and by shared secret for Vapi.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["content-type"],
    max_age=86400,
)

app.include_router(whatsapp_router)
app.include_router(voice_router)
app.include_router(voice_llm_router)
app.include_router(web_router)
app.include_router(playground_router)


@app.get("/health")
async def health() -> dict[str, str]:
    # Which commit is serving: a deploy shows here, not by guessing from how
    # the receptionist answers (11 Oct, a push Render did not pick up).
    return {"status": "ok", "service": "recepta-api", "commit": os.environ.get("RENDER_GIT_COMMIT", "")[:7]}


@app.get("/health/llm")
async def health_llm() -> dict[str, object]:
    """Whether our own model is configured and answers, as this deploy sees it.

    27 Oct: the variables were saved on Render and every message still got
    the apology; from outside, nothing said which half was missing.
    """
    import hashlib
    from urllib.parse import urlparse

    from anthropic import AsyncAnthropic

    if not settings.local_llm_url:
        return {"configured": False}
    out: dict[str, object] = {
        "configured": True,
        "host": urlparse(settings.local_llm_url).netloc,
        "key_set": bool(settings.local_llm_key),
        # Enough to tell two keys apart, nothing to rebuild one from.
        "key_len": len(settings.local_llm_key),
        "key_sha256_8": hashlib.sha256(settings.local_llm_key.encode()).hexdigest()[:8],
        "model": settings.local_llm_model,
        "channels": settings.local_llm_channels,
    }
    client = AsyncAnthropic(
        base_url=settings.local_llm_url, api_key=settings.local_llm_key or "local", max_retries=0, timeout=20.0
    )
    try:
        await client.messages.create(
            model=settings.local_llm_model,
            max_tokens=1,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": "ok"}],
        )
        out["answers"] = True
    except Exception as exc:  # noqa: BLE001 — the point is to show it
        out["answers"] = False
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return out


@app.get("/health/db")
async def health_db() -> dict[str, object]:
    """Proves the pool is live and the schema is the one we expect."""
    tables = await db.fetchval(
        "select count(*) from pg_tables where schemaname = 'public'"
    )
    businesses = await db.fetchval("select count(*) from businesses")
    return {"status": "ok", "tables": tables, "businesses": businesses}
