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
            # Level 4 also turns off ElevenLabs' text normaliser, and with it
            # the way numbers, dates and punctuation are read. 3 keeps it.
            "optimizeStreamingLatency": 3,
            # 0.5 let the greeting and the first answer sound like two
            # different people; 0.7 was steady and flat ("mai smooth", he
            # asked). Between the two.
            "stability": 0.6,
            "similarityBoost": 0.8,
            # "Vorbește prea repede." ElevenLabs' range is 0.7–1.2.
            "speed": 0.9,
            # Vapi cuts the model's text into pieces for the voice, and by
            # default it cuts at commas too — "Am notat," and "un moment." were
            # synthesised as two utterances, which is why the comma had no
            # intonation. Whole sentences only; the filler does not depend on
            # this, it is forced out with <flush />.
            "chunkPlan": {
                "enabled": True,
                "minCharacters": 30,
                # Only characters from Vapi's own list are accepted here; an
                # ellipsis in it made the whole assistant invalid, and Vapi
                # answered the call with its English error voice.
                "punctuationBoundaries": [".", "!", "?"],
                # Vapi's formatters are written for English: colons become
                # periods, "14:00" becomes "14", dates are rewritten. On a real
                # call the model's "la 12:30" reached the caller as "la 2:30",
                # twice. ElevenLabs reads Romanian numbers and times itself
                # (that is what latency level 3 keeps on); only the markup
                # strippers stay. Off entirely would drop those too.
                "formatPlan": {
                    "enabled": True,
                    "formattersEnabled": ["markdown", "newline", "stripAsterisk"],
                    # The staff are stored as "Dr. Ionescu" and the voice
                    # read the abbreviation as it liked — "doctorița", on a
                    # real call. Spelled out, it is read as written.
                    "replacements": [{"type": "exact", "key": "Dr.", "value": "doctor"}],
                },
            },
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
            # One notch below Vapi's low-latency profile: it ended turns at a
            # breath ("Ăă, da. De.") and the receptionist talked over the rest.
            "endpointLatencyAdjustmentLevel": 1,
            "endpointSensitivity": 0.1,
            "customVocabulary": _vocabulary(kb),
            # What kind of call this is, for the words the vocabulary cannot
            # list: callers' names. "Alexandru Ciobanu" came through as
            # "G Odor Ciobanu cug" and the receptionist asked for it letter by
            # letter.
            "contextGeneral": [
                {"key": "domain", "value": "recepție telefonică, programări"},
                {"key": "topic", "value": f"apel la {kb.name}: programări, servicii, nume și prenume de persoane din România"},
            ],
        },
        # How long a pause ends the caller's turn. Soniox already decides the
        # end semantically; this is the margin on top. Twice on one call the
        # receptionist started at a breath and talked over the caller.
        # No customEndpointingRules: a regex on the live transcript for
        # unfinished sentences ("pe la.") was evaluated on partial transcripts
        # too and cost about a second on every turn of two real calls. The
        # wait for the rest of a sentence lives in llm.py (UNFINISHED_GRACE),
        # where it costs only the turns that read unfinished.
        "startSpeakingPlan": {"waitSeconds": 0.5},
        # When the caller speaks while the receptionist is talking, she stops
        # — after one clear word, so she does not finish her sentence over
        # theirs, but not for a cough (voiceSeconds).
        "stopSpeakingPlan": {"numWords": 1, "voiceSeconds": 0.3, "backoffSeconds": 1.0},
        # A caller who goes quiet is asked once, then let go. 20s of silence
        # went by on a real call with nothing said either way, and Alexandru
        # wants the line closed on someone who stops talking for 5–10s rather
        # than held open for three minutes. The clock starts when the
        # receptionist finishes speaking and stops when the caller speaks.
        "hooks": [
            {
                "on": "customer.speech.timeout",
                "name": "still-there",
                "options": {"timeoutSeconds": 8, "triggerMaxCount": 1, "triggerResetMode": "onUserSpeech"},
                "do": [{"type": "say", "exact": ["Mai sunteți pe fir?", "Alo, mă auziți?"]}],
            },
            {
                "on": "customer.speech.timeout",
                "name": "hang-up",
                "options": {"timeoutSeconds": 16, "triggerMaxCount": 1, "triggerResetMode": "onUserSpeech"},
                "do": [
                    {"type": "say", "exact": "Se pare că nu mai sunteți pe fir. Vă mulțumim pentru apel. La revedere!"},
                    {"type": "tool", "tool": {"type": "endCall"}},
                ],
            },
        ],
        "silenceTimeoutSeconds": 25,
        "maxDurationSeconds": 600,
        # Only the explicit goodbye. "O zi bună vă dorim!" from the model,
        # right after a confirmation, hung up on a caller who still had a
        # question. The canned goodbyes in llm.py all end on "La revedere!".
        "endCallPhrases": ["la revedere"],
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
