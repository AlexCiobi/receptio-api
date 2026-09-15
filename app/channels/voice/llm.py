"""The model side of a phone call, served to Vapi as a "custom LLM".

Vapi does the telephony, the speech-to-text and the text-to-speech. For the
words, it POSTs the conversation so far to this endpoint in OpenAI's
chat-completions shape and expects the reply streamed back in OpenAI's
server-sent-events shape. What answers is the same orchestrator that answers
WhatsApp and the website — same prompt, same tools, same database — so the
phone can no longer drift from the other channels, and the model settings
that matter for latency are ours to tune, not a provider default.

Before this, the prompt and the tool schemas were handed to Vapi and the model
ran inside Vapi's pipeline. The first real calls showed 600 output tokens with
no spoken text, and six seconds before the first tool call, and nothing on our
side to look at. Now every turn is in `conversations`, like every other channel.

The URL carries the business id and an HMAC of it under `VAPI_SECRET`, because
Vapi does not sign these requests the way it signs webhooks: the URL is the
credential, and it is minted per business by `build_assistant`.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import random
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.config import settings
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice/llm", tags=["voice"])

#: If nothing has been said this long into a turn that looks like it needs a
#: look-up, something is. The first real callers asked "mă auziți?" after two
#: seconds of quiet, and that question interrupted the answer on its way.
FILLER_AFTER_S = 0.4
FILLERS = ("Da, o clipă. ", "Un moment, vă rog. ", "Da, verific. ")

#: A filler on every turn is its own kind of rude — one caller heard
#: "Imediat" six times in seven turns, once in reply to "o seară frumoasă".
#: So: only on turns whose words ask for a look-up, and at most once in this
#: many turns of one call. Plain questions and goodbyes get the answer itself,
#: which the model starts within about a second and a half.
FILLER_EVERY_N_TURNS = 3
_LOOKUP_WORDS = (
    "program", "rezerv", "liber", "disponib", " loc ", "locuri", "anul", "reprogram", "mut ",
    "mâine", "maine", "poimâine", "poimaine", "luni ", "marți", "marti", "miercuri", "joi ",
    "vineri", "sâmbătă", "sambata", "duminică", "duminica", "săptămâna", "saptamana", "când", "cand ",
)

#: A goodbye or a thank-you never needs a look-up, whatever else is in it —
#: "o seară plăcută" contains "seară", and a caller heard "Un moment" in reply
#: to it. These win over the list above.
_CLOSING_WORDS = (
    "la revedere", "revedere", "o zi bun", "o zi frumoas", "o zi plăcut", "o zi placut",
    "o seară", "o seara", "seară bun", "seara bun", "seară plăcut", "seara placut", "seară frumoas", "seara frumoas",
    "mulțumesc", "multumesc", "mersi", "pa ", "atât", "atat", "asta e tot", "asta-i tot", "toate cele", "numai bine",
)


def _needs_lookup(text: str) -> bool:
    t = " " + text.lower().strip() + " "
    if any(w in t for w in _CLOSING_WORDS):
        return False
    return any(w in t for w in _LOOKUP_WORDS)


#: Per-call turn counters, so the filler can be rationed. Calls are short and
#: few; the dict is trimmed so a long-running process does not grow it forever.
_turns: dict[str, int] = {}
_last_filler_turn: dict[str, int] = {}


def _filler_allowed(call_id: str, text: str) -> bool:
    turn = _turns.get(call_id, 0) + 1
    _turns[call_id] = turn
    if len(_turns) > 2000:
        for key in list(_turns)[:1000]:
            _turns.pop(key, None)
            _last_filler_turn.pop(key, None)
    if not _needs_lookup(text):
        return False
    last = _last_filler_turn.get(call_id)
    if last is not None and turn - last < FILLER_EVERY_N_TURNS:
        return False
    _last_filler_turn[call_id] = turn
    return True


#: Vapi accumulates LLM text before handing it to the voice, so a short filler
#: sat in its buffer until the whole answer arrived and the caller heard six
#: seconds of nothing, then everything at once — timed on real calls. This tag
#: is Vapi's documented way to say "speak what you have, now". It needs
#: `voice.chunkPlan.enabled`, which the assistant sets.
FLUSH = " <flush /> "

#: What the caller hears the moment the model reaches for a tool, so a diary
#: look-up is a sentence and not a silence. Only when the model has not
#: already said something itself in this turn.
BRIDGE = {
    "find_available_slots": ("Verific agenda. ", "Să văd ce avem liber. ", "O clipă, mă uit în agendă. "),
    "book_appointment": ("Notez programarea. ", "O clipă, o trec în agendă. "),
    "cancel_appointment": ("Un moment, anulez programarea. ",),
    "search_knowledge": ("O clipă, verific. ",),
}


def url_token(business_id: str) -> str:
    return hmac.new(settings.vapi_secret.encode(), business_id.encode(), hashlib.sha256).hexdigest()[:32]


def llm_url(business_id: str) -> str:
    """The base URL Vapi appends `/chat/completions` to."""
    return f"{settings.public_url.rstrip('/')}/voice/llm/{business_id}/{url_token(business_id)}"


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content")
            if isinstance(content, list):
                content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            return (content or "").strip()
    return ""


def _chunk(chunk_id: str, model: str, delta: dict[str, Any], finish: str | None = None) -> str:
    payload = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/{business_id}/{token}/chat/completions")
async def chat_completions(request: Request, business_id: str, token: str):
    if not settings.vapi_secret or not hmac.compare_digest(token, url_token(business_id)):
        raise HTTPException(status_code=403, detail="invalid token")

    body = await request.json()
    messages = body.get("messages") or []
    text = _last_user_text(messages)
    call = body.get("call") or {}
    customer = call.get("customer") or body.get("customer") or {}

    ctx = ChannelContext(
        business_id=business_id,
        channel=Channel.VOICE,
        # One conversation per call. Vapi sends its own transcript every turn;
        # ours is the record, keyed by the call, and it is what the model sees.
        conversation_key=call.get("id") or f"vapi:{hashlib.sha1(json.dumps(messages[:2]).encode()).hexdigest()[:16]}",
        contact_phone=customer.get("number"),
    )
    orchestrator: Orchestrator = request.app.state.orchestrator
    model_name = body.get("model") or "recepta-voice"
    chunk_id = f"chatcmpl-{ctx.conversation_key[-12:]}"

    if not text:
        # Nothing to answer (a system-only warm-up); say nothing rather than invent.
        async def empty():
            yield _chunk(chunk_id, model_name, {"role": "assistant", "content": ""}, "stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(empty(), media_type="text/event-stream")

    filler_ok = _filler_allowed(ctx.conversation_key, text)

    async def stream():
        spoken = False
        yield _chunk(chunk_id, model_name, {"role": "assistant", "content": ""})

        # The orchestrator is drained by a task into a queue, so waiting for
        # the next event with a timeout cannot cancel the generator itself —
        # `wait_for` on `__anext__` does exactly that, and the turn dies after
        # the filler.
        queue: asyncio.Queue = asyncio.Queue()
        DONE = object()

        async def pump():
            try:
                async for event in orchestrator.respond_stream(ctx, text):
                    await queue.put(event)
            except Exception as exc:  # noqa: BLE001 — reported below, on the call
                await queue.put(exc)
            finally:
                await queue.put(DONE)

        task = asyncio.create_task(pump())
        try:
            while True:
                # Silence on a phone is the one thing a caller cannot read.
                # If the model has said nothing after a beat, say something.
                try:
                    wait = FILLER_AFTER_S if (filler_ok and not spoken) else None
                    event = await asyncio.wait_for(queue.get(), timeout=wait)
                except asyncio.TimeoutError:
                    spoken = True
                    yield _chunk(chunk_id, model_name, {"content": random.choice(FILLERS) + FLUSH})
                    continue
                if event is DONE:
                    break
                if isinstance(event, Exception):
                    logger.error("voice llm turn failed (business=%s call=%s): %r", business_id, ctx.conversation_key, event)
                    yield _chunk(chunk_id, model_name, {"content": "Îmi pare rău, am o problemă tehnică. Vă rog să reveniți."})
                    break
                if event["type"] == "text":
                    spoken = True
                    yield _chunk(chunk_id, model_name, {"content": event["delta"]})
                elif event["type"] == "tool" and not spoken:
                    bridge = BRIDGE.get(event["name"])
                    if bridge:
                        spoken = True
                        yield _chunk(chunk_id, model_name, {"content": random.choice(bridge) + FLUSH})
        finally:
            if not task.done():
                task.cancel()
        yield _chunk(chunk_id, model_name, {}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
