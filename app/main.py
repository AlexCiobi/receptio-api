"""Recepta API entry point."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.channels.whatsapp.router import router as whatsapp_router
from app.config import settings

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Wiring is deferred until the Supabase schema exists; see migrations/0001_init.sql.
    # app.state.repos = await build_repositories()
    # app.state.orchestrator = Orchestrator(build_dependencies(app.state.repos))
    logger.info("recepta-api starting (model=%s)", settings.model)
    yield
    logger.info("recepta-api stopping")


app = FastAPI(title="Recepta API", version="0.1.0", lifespan=lifespan)

app.include_router(whatsapp_router)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "recepta-api"}
