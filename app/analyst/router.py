"""The Analyst's HTTP routes, called only by the dashboard's own server.

The dashboard (Next route /api/analist) knows who is logged in and which
business they belong to; it forwards that here with a shared secret. The
browser never talks to these routes, so they need no CORS and no Supabase JWT.
"""

from __future__ import annotations

import hmac
import json
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.analyst import apply as apply_mod
from app.analyst import store
from app.analyst.agent import Analyst
from app.config import settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/analyst", tags=["analyst"])


async def caller(
    x_analyst_secret: str = Header(default=""),
    x_business_id: str = Header(default=""),
    x_user_id: str = Header(default=""),
) -> dict[str, Any]:
    if not settings.analyst_proxy_secret or not hmac.compare_digest(x_analyst_secret, settings.analyst_proxy_secret):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        business = await store.business(x_business_id)
    except Exception:
        business = None
    if business is None:
        raise HTTPException(status_code=404, detail="business not found")
    return {**business, "user_id": x_user_id or None}


async def enabled(business: dict[str, Any] = Depends(caller)) -> dict[str, Any]:
    if not business["analyst_enabled"]:
        raise HTTPException(status_code=403, detail="analyst not enabled")
    return business


@router.get("/status")
async def status(business: dict[str, Any] = Depends(caller)) -> dict[str, Any]:
    return {
        "enabled": business["analyst_enabled"],
        "demo": business["is_sandbox"],
        "questions_this_month": await store.questions_this_month(business["id"]),
    }


@router.get("/threads")
async def threads(business: dict[str, Any] = Depends(enabled)) -> dict[str, Any]:
    return {"threads": await store.threads(business["id"])}


@router.get("/threads/{thread_id}")
async def thread(thread_id: str, business: dict[str, Any] = Depends(enabled)) -> dict[str, Any]:
    if not await _owned(business, thread_id):
        raise HTTPException(status_code=404, detail="thread not found")
    return {"messages": await store.transcript(business["id"], thread_id)}


class AskIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    thread_id: uuid.UUID | None = None


@router.post("/chat")
async def chat(request: Request, body: AskIn, business: dict[str, Any] = Depends(enabled)):
    analyst: Analyst = request.app.state.analyst
    question = body.message.strip()
    if body.thread_id:
        thread_id = str(body.thread_id)
        if not await _owned(business, thread_id):
            raise HTTPException(status_code=404, detail="thread not found")
    else:
        thread_id = await store.create_thread(business["id"], business["user_id"], _title(question))

    async def stream():
        yield _frame({"type": "thread", "thread_id": thread_id})
        async for event in analyst.ask(business, thread_id, question):
            yield _frame(event)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class Decision(BaseModel):
    id: uuid.UUID
    approve: bool
    text: str | None = Field(default=None, max_length=1000)


class ApplyIn(BaseModel):
    decisions: list[Decision] = Field(min_length=1, max_length=100)


@router.post("/proposals/apply")
async def apply_decisions(body: ApplyIn, business: dict[str, Any] = Depends(enabled)) -> dict[str, Any]:
    results = await apply_mod.apply(business, [{**d.model_dump(), "id": str(d.id)} for d in body.decisions])
    return {"results": results}


class FeedbackIn(BaseModel):
    message_id: uuid.UUID
    rating: int = Field(ge=-1, le=1)


@router.post("/feedback")
async def feedback(body: FeedbackIn, business: dict[str, Any] = Depends(enabled)) -> dict[str, bool]:
    if body.rating == 0:
        raise HTTPException(status_code=422, detail="rating must be 1 or -1")
    return {"ok": await store.rate(business["id"], str(body.message_id), body.rating)}


async def _owned(business: dict[str, Any], thread_id: str) -> bool:
    try:
        return await store.thread_exists(business["id"], thread_id)
    except Exception:
        return False


def _title(question: str) -> str:
    line = " ".join(question.split())
    return line if len(line) <= 80 else line[:77].rstrip() + "…"


def _frame(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
