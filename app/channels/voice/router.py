"""Vapi voice channel.

Thin, like the other adapters: it translates Vapi's webhook vocabulary into
`orchestrator.respond()` and back. No prompt text and no intent logic live here
— `tests/test_channel_isolation.py` fails the build if they creep in.

Vapi handles speech, turn-taking and telephony. We supply, per call:
  * the assistant configuration, built from that business's Knowledge Base
  * the tool implementations, which are the same ones WhatsApp uses
  * a transcript at the end, written to `calls`
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request

from app.config import settings
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/vapi", tags=["voice"])


def _verify(raw: bytes, secret_header: str | None) -> bool:
    """Vapi signs with a shared secret. Fail closed if it is not configured."""
    secret = settings.vapi_secret
    if not secret:
        logger.error("VAPI_SECRET unset; rejecting inbound webhook")
        return False
    if not secret_header:
        return False
    return hmac.compare_digest(secret, secret_header)


@router.post("")
async def receive(
    request: Request,
    x_vapi_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    raw = await request.body()
    if not _verify(raw, x_vapi_secret):
        raise HTTPException(status_code=403, detail="invalid signature")

    payload = await request.json()
    message = payload.get("message", {})
    kind = message.get("type")

    repos = request.app.state.repos
    orchestrator: Orchestrator = request.app.state.orchestrator

    if kind == "assistant-request":
        return await _assistant_request(message, repos, orchestrator)

    if kind in {"tool-calls", "function-call"}:
        return await _tool_calls(message, repos, orchestrator)

    if kind == "end-of-call-report":
        stop_keeping_warm((message.get("call") or {}).get("id"))
        await _end_of_call(message, repos)
        return {"ok": True}

    # status-update, speech-update, transcript and the rest are informational.
    return {"ok": True}


async def _business_for(message: dict[str, Any], repos):
    """Route an inbound call to its tenant.

    Matched on the number that was dialled, which is how a business is
    identified before anyone has said a word.
    """
    call = message.get("call") or {}
    number = (
        (call.get("phoneNumber") or {}).get("number")
        or (message.get("phoneNumber") or {}).get("number")
        or call.get("phoneNumberId")
    )
    if not number:
        return None
    return await repos.businesses.by_voice_number(number)


async def _assistant_request(
    message: dict[str, Any], repos, orchestrator: Orchestrator
) -> dict[str, Any]:
    """Build this call's assistant from the business's own Knowledge Base."""
    business = await _business_for(message, repos)
    if business is None:
        logger.warning("voice: no business for %s", message.get("call", {}))
        return {
            "error": "Numărul nu este configurat.",
        }

    from app.voice.assistant import build_assistant

    assistant = await build_assistant(str(business["id"]))
    # From the greeting to the end of the call, keep the model warm.
    keep_warm(orchestrator, str(business["id"]), (message.get("call") or {}).get("id"))
    return {"assistant": assistant}


#: How often the model is warmed during a call. A request more than ~6s
#: after the last one waited 0.8s longer for its first word (10 Oct), and a
#: caller talks longer than that; a warm-up takes up to ~1.7s itself.
KEEP_WARM_EVERY = 3.0
#: Vapi's maxDurationSeconds, and a margin: no loop outlives its call even
#: if the end-of-call report never arrives.
KEEP_WARM_FOR = 660.0

#: The loops keeping a call warm, by Vapi call id.
_warming: dict[str, asyncio.Task] = {}


def keep_warm(orchestrator: Orchestrator, business_id: str, call_id: str | None) -> None:
    """Warm the model now and every few seconds until the call ends."""

    async def loop() -> None:
        deadline = asyncio.get_running_loop().time() + KEEP_WARM_FOR
        try:
            while asyncio.get_running_loop().time() < deadline:
                await orchestrator.warm(business_id, Channel.VOICE)
                await asyncio.sleep(KEEP_WARM_EVERY)
        finally:
            if call_id and _warming.get(call_id) is asyncio.current_task():
                _warming.pop(call_id, None)

    if not call_id:
        asyncio.create_task(orchestrator.warm(business_id, Channel.VOICE))
        return
    stop_keeping_warm(call_id)
    _warming[call_id] = asyncio.create_task(loop())


def stop_keeping_warm(call_id: str | None) -> None:
    task = _warming.pop(call_id, None) if call_id else None
    if task:
        task.cancel()


async def _tool_calls(
    message: dict[str, Any], repos, orchestrator: Orchestrator
) -> dict[str, Any]:
    """Run the tools Vapi asks for, using the same dispatcher as WhatsApp."""
    business = await _business_for(message, repos)
    if business is None:
        return {"results": []}

    call = message.get("call") or {}
    caller = (call.get("customer") or {}).get("number")

    ctx = ChannelContext(
        business_id=str(business["id"]),
        channel=Channel.VOICE,
        conversation_key=call.get("id") or caller or "unknown",
        contact_phone=caller,
    )

    from app.voice.assistant import run_tool

    results = []
    for entry in message.get("toolCalls") or message.get("toolCallList") or []:
        fn = entry.get("function") or {}
        name = fn.get("name") or entry.get("name")
        args = fn.get("arguments") or entry.get("arguments") or {}
        if isinstance(args, str):
            import json

            try:
                args = json.loads(args)
            except ValueError:
                args = {}

        output = await run_tool(ctx, orchestrator, name, args)
        results.append({"toolCallId": entry.get("id"), "result": output})

    return {"results": results}


async def _end_of_call(message: dict[str, Any], repos) -> None:
    """Persist the transcript so the dashboard can show what was said."""
    business = await _business_for(message, repos)
    if business is None:
        return

    call = message.get("call") or {}
    await repos.calls.record(
        business_id=str(business["id"]),
        vapi_call_id=call.get("id"),
        from_number=(call.get("customer") or {}).get("number"),
        transcript=message.get("transcript") or message.get("artifact", {}).get("transcript"),
        summary=message.get("summary"),
        outcome=message.get("endedReason"),
        duration_s=int(message.get("durationSeconds") or 0) or None,
        recording_url=(message.get("artifact") or {}).get("recordingUrl")
        or message.get("recordingUrl"),
    )
