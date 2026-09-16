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
from app.channels.voice.llm import llm_url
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


def _vocabulary(kb) -> list[str]:
    """Words the transcriber should expect from callers of this business."""
    terms = [kb.name]
    terms += [svc.name for svc in kb.services]
    terms += [member.name for member in kb.staff]
    terms += ["programare", "detartraj", "consultație", "reprogramare", "anulare"]
    seen, out = set(), []
    for t in terms:
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:50]


async def build_assistant(business_id: str) -> dict:
    """The per-call assistant, assembled from this business's own data.

    Same `build_system_prompt` the text channels use, with `channel="voice"`,
    so a policy edited in the dashboard changes what the caller is told on the
    next call — no redeploy, and no second copy of the prompt to drift.
    """
    kb = await KnowledgeBaseRepo().get(business_id)

    now = datetime.now(ZoneInfo(kb.timezone))
    greeting = kb.greeting or f"Bună ziua, ați sunat la {kb.name}. Cu ce vă pot ajuta?"

    return {
        "name": f"Receptio — {kb.name}",
        "firstMessage": greeting,
        # Let the caller speak first only if they want to; the greeting goes out
        # immediately, which is what a person expects when a phone is answered.
        "firstMessageMode": "assistant-speaks-first",
        # The model runs on our side, through the same orchestrator as every
        # other channel. Vapi POSTs the transcript to this URL and streams the
        # answer to the caller. See app/channels/voice/llm.py for why.
        "model": {
            "provider": "custom-llm",
            "url": llm_url(business_id),
            "model": "recepta-voice",
            # The real prompt is built on our side per turn; Vapi never sees it.
            "messages": [{"role": "system", "content": f"Recepționer {kb.name}."}],
        },
        "voice": {
            "provider": "11labs",
            "voiceId": settings.voice_id,
            # flash is ElevenLabs' lowest-latency model and speaks Romanian.
            "model": "eleven_flash_v2_5",
            "optimizeStreamingLatency": 4,
            "stability": 0.5,
            "similarityBoost": 0.75,
            # Vapi sends text to the voice in chunks of at least this many
            # characters, 30 by default. Our filler ("Da, verific.") is twelve,
            # so it sat in the buffer until the whole answer arrived and the
            # caller heard six seconds of nothing, then everything at once.
            "chunkPlan": {"enabled": True, "minCharacters": 8},
        },
        # Azure over Deepgram for Romanian: the first real calls through
        # Deepgram nova-2 heard "detartraj" as "nervi atras" and "poimâine" as
        # "mine". No model answers well to that.
        # Soniox over Azure: semantic endpointing (it hears that the sentence
        # is over, rather than waiting for a fixed silence) at ~400ms where
        # Azure took a second, and a custom vocabulary — the service names and
        # the staff of this business — so "detartraj" is not heard as "nervi
        # atras" again. Deepgram nova-2 is where that came from; Azure fixed
        # accuracy but held phrases open ~1s, half of what the caller waited.
        "transcriber": {
            "provider": "soniox",
            "model": "stt-rt-v5",
            "languages": ["ro"],
            "languageHintsStrict": True,
            "endpointLatencyAdjustmentLevel": 2,
            "endpointSensitivity": 0.3,
            "customVocabulary": _vocabulary(kb),
        },
        # How long a pause ends the caller's turn. Shorter is snappier and
        # interrupts people who think mid-sentence; 0.4 is Vapi's default.
        "startSpeakingPlan": {"waitSeconds": 0.4},
        # A single word ("îhm", "da") while the receptionist talks is not an
        # interruption. Two are. The first real calls lost their answer to a
        # "mă auziți?" said into the quiet.
        "stopSpeakingPlan": {"numWords": 2, "voiceSeconds": 0.3, "backoffSeconds": 1.0},
        "silenceTimeoutSeconds": 20,
        "maxDurationSeconds": 600,
        "endCallPhrases": ["la revedere", "o zi bună", "mulțumesc, la revedere"],
        "backgroundSound": "off",
        "server": {"url": settings.public_url + "/webhooks/vapi"},
        "serverMessages": [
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
        ensure_contact=lambda name, phone: deps.contacts.ensure(ctx, name, phone),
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
        days = data.get("days") or []
        if not days:
            return "Nu am găsit intervale libere în perioada cerută."
        parts = []
        for d in days[:3]:
            ranges = ", ".join(
                f"{r['from']}–{r['until']}" + (f" cu {r['staff']}" if r.get("staff") else "") for r in d["free"]
            )
            parts.append(f"{d['weekday']} {d['date'][8:]}.{d['date'][5:7]}: {ranges}")
        return "Liber: " + "; ".join(parts) + "."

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
