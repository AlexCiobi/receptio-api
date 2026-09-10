"""Vapi assistant configuration and tool execution.

This lives in `app/voice` rather than `app/channels/voice` on purpose: it reads
the Knowledge Base and builds prompt text, which the channel-isolation test
forbids inside a channel. The channel calls in here; it does not do the work.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from app.config import settings
from app.core.orchestrator import Orchestrator
from app.core.prompt import build_system_prompt
from app.core.tools import ToolDispatcher, build_tools
from app.models.conversation import Channel, ChannelContext
from app.repos import KnowledgeBaseRepo

logger = logging.getLogger(__name__)


def _to_vapi_tool(tool: dict) -> dict:
    """Anthropic tool shape -> Vapi's OpenAI-flavoured function shape."""
    return {
        "type": "function",
        "function": {
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["input_schema"],
        },
    }


async def build_assistant(business_id: str) -> dict:
    """The per-call assistant, assembled from this business's own data.

    Same `build_system_prompt` the text channels use, with `channel="voice"`,
    so a policy edited in the dashboard changes what the caller is told on the
    next call — no redeploy, and no second copy of the prompt to drift.
    """
    kb = await KnowledgeBaseRepo().get(business_id)

    blocks = build_system_prompt(kb, Channel.VOICE)
    system = "\n\n".join(b["text"] for b in blocks)

    now = datetime.now(ZoneInfo(kb.timezone))
    greeting = kb.greeting or f"Bună ziua, ați sunat la {kb.name}. Cu ce vă pot ajuta?"

    return {
        "name": f"Recepta — {kb.name}",
        "firstMessage": greeting,
        # Let the caller speak first only if they want to; the greeting goes out
        # immediately, which is what a person expects when a phone is answered.
        "firstMessageMode": "assistant-speaks-first",
        "model": {
            "provider": "anthropic",
            "model": settings.voice_model,
            "temperature": 0.3,
            "maxTokens": 300,
            "messages": [{"role": "system", "content": system}],
            "tools": [_to_vapi_tool(t) for t in build_tools(kb)],
        },
        "voice": {
            "provider": "11labs",
            "voiceId": settings.voice_id,
            "model": "eleven_turbo_v2_5",
            "stability": 0.5,
            "similarityBoost": 0.75,
        },
        "transcriber": {
            "provider": "deepgram",
            "model": "nova-2",
            # Romanian first; Deepgram falls back on its own for other speech.
            "language": "ro",
        },
        "silenceTimeoutSeconds": 20,
        "maxDurationSeconds": 600,
        "endCallPhrases": ["la revedere", "o zi bună", "mulțumesc, la revedere"],
        "backgroundSound": "off",
        "server": {"url": settings.public_url + "/webhooks/vapi"},
        "serverMessages": [
            "tool-calls",
            "end-of-call-report",
            "status-update",
        ],
        "analysisPlan": {
            "summaryPrompt": (
                "Rezumă apelul în două propoziții, în română: ce a cerut "
                f"clientul și ce s-a rezolvat. Data: {now:%Y-%m-%d}."
            ),
        },
    }


async def run_tool(
    ctx: ChannelContext,
    orchestrator: Orchestrator,
    name: str,
    args: dict,
) -> str:
    """Execute one tool for a voice call.

    Deliberately the same `ToolDispatcher` the text channels use, so booking
    over the phone and booking over WhatsApp hit identical logic and the same
    database constraints.
    """
    deps = orchestrator.deps
    kb = await deps.kb.get(ctx.business_id)

    dispatcher = ToolDispatcher(
        ctx=ctx,
        kb=kb,
        booking=deps.booking,
        search=deps.retrieval.search,
        ensure_contact=lambda person: deps.contacts.ensure(ctx, person),
    )

    payload = await dispatcher.dispatch(name, args)

    if dispatcher.escalated:
        try:
            await deps.conversations.mark_escalated(ctx)
        except Exception:
            logger.exception("could not mark call escalated")

    # Vapi speaks the string it gets back, so hand it something a person can
    # hear rather than raw JSON.
    try:
        data = json.loads(payload)
    except ValueError:
        return payload

    return _spoken(name, data)


def _spoken(name: str, data: dict) -> str:
    status = data.get("status")

    if name == "find_available_slots" and status == "ok":
        slots = data.get("slots") or []
        if not slots:
            return "Nu am găsit intervale libere în perioada cerută."
        readable = []
        for s in slots[:4]:
            when = datetime.fromisoformat(s["starts_at"])
            readable.append(when.strftime("%d.%m ora %H:%M"))
        return "Intervale libere: " + ", ".join(readable) + "."

    if name == "book_appointment":
        if status == "ok":
            when = data.get("starts_at")
            pretty = (
                datetime.fromisoformat(when).strftime("%d.%m la ora %H:%M")
                if when
                else ""
            )
            who = data.get("staff_name")
            return f"Programare confirmată {pretty}" + (f", cu {who}." if who else ".")
        return data.get("message") or "Nu am putut face programarea."

    if name == "cancel_appointment":
        return "Programarea a fost anulată." if status == "ok" else (
            data.get("message") or "Nu am găsit programarea."
        )

    if name == "search_knowledge":
        results = data.get("results") or []
        return " ".join(r["content"] for r in results[:2]) or "Nu am găsit informația."

    return data.get("message") or json.dumps(data, ensure_ascii=False)
