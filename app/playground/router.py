"""HTTP surface of the playground. See the package docstring."""

from __future__ import annotations

import json
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app import reviews
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext
from app.playground import limits, sandbox

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/playground", tags=["playground"])


def _ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


async def _sandbox(key: str):
    row = await sandbox.by_key(key)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Acest demo a expirat. Pornește unul nou de pe pagina principală.",
        )
    return row


# --------------------------------------------------------------- templates --


@router.get("/templates")
async def templates():
    return {"templates": await sandbox.templates()}


# ----------------------------------------------------------------- sandbox --


class SandboxIn(BaseModel):
    template: str
    caller_phone: str | None = Field(default=None, max_length=32)


@router.post("/sandbox")
async def create_sandbox(request: Request, body: SandboxIn):
    ip = _ip(request)
    if await limits.sandboxes_from(ip) >= limits.MAX_SANDBOXES_PER_IP:
        raise HTTPException(
            status_code=429,
            detail="Ai pornit destule demo-uri pentru azi. Scrie-ne și îți facem unul dedicat.",
        )
    try:
        row = await sandbox.create(body.template, body.caller_phone, ip)
    except LookupError:
        raise HTTPException(status_code=404, detail="nișă necunoscută")

    return {
        "sandbox_key": row["widget_key"],
        "expires_at": row["expires_at"],
        "business": {
            "name": row["name"],
            "phone": row["phone"],
            "timezone": row["timezone"],
            "caller_phone": row["sandbox_caller_phone"],
        },
    }


@router.get("/{key}")
async def describe(request: Request, key: str):
    row = await _sandbox(key)
    kb = await request.app.state.orchestrator.deps.kb.get(str(row["id"]))
    return {
        "name": kb.name,
        "phone": kb.phone,
        "address": kb.address,
        "timezone": kb.timezone,
        "greeting": kb.greeting,
        "hours": kb.hours,
        "services": [s.model_dump() for s in kb.services],
        "staff": [s.model_dump() for s in kb.staff],
        "faqs": [f.model_dump() for f in kb.faqs],
        "template": row["template_slug"],
        "caller_phone": row["sandbox_caller_phone"],
        "expires_at": row["expires_at"],
        "turns_used": await limits.turns_used(str(row["id"])),
        "turns_max": limits.MAX_TURNS,
    }


# ----------------------------------------------------------------- message --


class MessageIn(BaseModel):
    channel: Literal["web", "voice"]
    session: str = Field(min_length=8, max_length=100)
    text: str = Field(min_length=1, max_length=2000)


@router.post("/{key}/message")
async def message(request: Request, key: str, body: MessageIn):
    row = await _sandbox(key)
    business_id = str(row["id"])

    if await limits.turns_used(business_id) >= limits.MAX_TURNS:
        raise HTTPException(
            status_code=429,
            detail="Ai epuizat mesajele acestui demo. Hai să vorbim despre al tău.",
        )

    channel = Channel(body.channel)
    ctx = ChannelContext(
        business_id=business_id,
        channel=channel,
        conversation_key=f"{body.channel}:{body.session}",
        # On the phone the number comes with the call. The visitor typed theirs
        # when starting the demo; that is the caller id for this sandbox.
        contact_phone=row["sandbox_caller_phone"] if channel is Channel.VOICE else None,
    )

    orchestrator: Orchestrator = request.app.state.orchestrator
    reply = await orchestrator.respond(ctx, body.text)
    return {
        "text": reply.text,
        "escalated": reply.escalated,
        "tools_used": reply.tools_used,
    }


@router.post("/{key}/stream")
async def message_stream(request: Request, key: str, body: MessageIn):
    """The same turn as `/message`, streamed as server-sent events.

    `{"delta": str}` as the model writes, `{"tool": name}` when a tool runs,
    then `{"done": true, "text", "escalated", "tools_used"}`. The voice tab
    starts speaking the first sentence while the rest is still being written.
    """
    row = await _sandbox(key)
    business_id = str(row["id"])

    if await limits.turns_used(business_id) >= limits.MAX_TURNS:
        raise HTTPException(
            status_code=429,
            detail="Ai epuizat mesajele acestui demo. Hai să vorbim despre al tău.",
        )

    channel = Channel(body.channel)
    ctx = ChannelContext(
        business_id=business_id,
        channel=channel,
        conversation_key=f"{body.channel}:{body.session}",
        contact_phone=row["sandbox_caller_phone"] if channel is Channel.VOICE else None,
    )
    orchestrator: Orchestrator = request.app.state.orchestrator

    async def events():
        async for event in orchestrator.respond_stream(ctx, body.text):
            if event["type"] == "text":
                yield f"data: {json.dumps({'delta': event['delta']}, ensure_ascii=False)}\n\n"
            elif event["type"] == "tool":
                yield f"data: {json.dumps({'tool': event['name']})}\n\n"
            else:
                reply = event["reply"]
                done = {
                    "done": True,
                    "text": reply.text,
                    "escalated": reply.escalated,
                    "tools_used": reply.tools_used,
                }
                yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ------------------------------------------------------------------ review --


class ReviewIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    author: str | None = Field(default=None, max_length=80)
    body: str = Field(min_length=1, max_length=2000)


@router.post("/{key}/review")
async def review(request: Request, key: str, body: ReviewIn):
    row = await _sandbox(key)
    kb = await request.app.state.orchestrator.deps.kb.get(str(row["id"]))
    text = await reviews.compose_reply(kb, body.rating, body.author, body.body)
    return {"text": text, "needs_human": reviews.needs_human(body.rating)}


# ------------------------------------------------------------- state/reset --


@router.get("/{key}/state")
async def state(key: str):
    row = await _sandbox(key)
    return await sandbox.state(str(row["id"]))


@router.post("/{key}/reset")
async def reset(key: str):
    row = await _sandbox(key)
    await sandbox.reset(str(row["id"]))
    return {"ok": True}
