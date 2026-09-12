"""Website chat widget channel.

The third adapter, and the thinnest: a browser posts a message, the
orchestrator answers, the answer streams back. Identified by the business's
`widget_key`, which is public by design — it identifies a tenant, it does not
authorise anything.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/widget", tags=["web"])


class ChatIn(BaseModel):
    key: str = Field(min_length=8, max_length=64)
    session: str = Field(min_length=8, max_length=100)
    message: str = Field(min_length=1, max_length=2000)


@router.post("/chat")
async def chat(request: Request, body: ChatIn):
    repos = request.app.state.repos
    orchestrator: Orchestrator = request.app.state.orchestrator

    business = await repos.businesses.by_widget_key(body.key)
    if business is None:
        raise HTTPException(status_code=404, detail="widget necunoscut")

    ctx = ChannelContext(
        business_id=str(business["id"]),
        channel=Channel.WEB,
        # The session id comes from the browser and is namespaced by tenant, so
        # one site's sessions can never collide with another's.
        conversation_key=f"web:{body.session}",
    )

    async def stream():
        # The reply as the model writes it, so the visitor reads the first
        # sentence while the last is still being generated; a tool call is
        # announced so a look-up in the diary is a status line, not a silence.
        async for event in orchestrator.respond_stream(ctx, body.message):
            if event["type"] == "text":
                yield f"data: {json.dumps({'delta': event['delta']}, ensure_ascii=False)}\n\n"
            elif event["type"] == "tool":
                yield f"data: {json.dumps({'tool': event['name']})}\n\n"
            else:
                reply = event["reply"]
                yield f"data: {json.dumps({'done': True, 'escalated': reply.escalated})}\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/{key}/config")
async def config(request: Request, key: str):
    """What the widget needs before the first message: who it is talking to."""
    business = await request.app.state.repos.businesses.by_widget_key(key)
    if business is None:
        raise HTTPException(status_code=404, detail="widget necunoscut")

    kb = await request.app.state.orchestrator.deps.kb.get(str(business["id"]))
    return {
        "name": kb.name,
        "greeting": kb.greeting or f"Bună ziua! Cu ce vă pot ajuta?",
    }


@router.get("/embed.js", response_class=PlainTextResponse)
async def embed(request: Request):
    """The single <script> a client pastes into their own site.

    The script itself lives in app/static so it stays out of the channel
    package: the isolation test rejects large string literals in a channel,
    and it is right to - that is how prompt text gets smuggled out of core.
    """
    source = (Path(__file__).resolve().parents[2] / "static" / "widget.js").read_text()
    base = str(request.base_url).rstrip("/")
    return PlainTextResponse(
        source.replace("__BASE__", base), media_type="application/javascript"
    )
