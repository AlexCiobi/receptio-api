"""Vapi assistant configuration and tool execution.

This lives in `app/voice` rather than `app/channels/voice` on purpose: it reads
the Knowledge Base and builds prompt text, which the channel-isolation test
forbids inside a channel. The channel calls in here; it does not do the work.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from app.config import settings
from app.core.orchestrator import Orchestrator
from app.channels.voice.llm import SIGN_OFF, STILL_THERE, llm_url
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


#: Spoken before the business's own greeting, on every call: the caller is
#: told they talk to a machine and that the call may be recorded — Vapi
#: records by default, and the recordings are what real calls are diagnosed
#: from. Platform-level, not the business's to edit.
ANNOUNCEMENT = "Acest apel este preluat de un asistent virtual și poate fi înregistrat. Mulțumim frumos."


#: Vapi cuts the model's text into pieces for the voice, and by default it
#: cuts at commas too — "Am notat," and "un moment." were synthesised as two
#: utterances, which is why the comma had no intonation. Whole sentences
#: only; the filler does not depend on this, it is forced out with <flush />.
CHUNK_PLAN = {
    "enabled": True,
    "minCharacters": 30,
    # Only characters from Vapi's own list are accepted here; an
    # ellipsis in it made the whole assistant invalid, and Vapi
    # answered the call with its English error voice.
    "punctuationBoundaries": [".", "!", "?"],
    # Vapi's formatters are written for English: colons become
    # periods, "14:00" becomes "14", dates are rewritten. On a real
    # call the model's "la 12:30" reached the caller as "la 2:30",
    # twice. ElevenLabs reads Romanian numbers and times itself;
    # only the markup strippers stay. Off entirely would drop those too.
    "formatPlan": {
        "enabled": True,
        "formattersEnabled": ["markdown", "newline", "stripAsterisk"],
        # The staff are stored as "Dr. Ionescu" and the voice
        # read the abbreviation as it liked — "doctorița", on a
        # real call. Spelled out, it is read as written.
        "replacements": [{"type": "exact", "key": "Dr.", "value": "doctor"}],
    },
}


_CAMEL = re.compile(r"\b([A-ZĂÂÎȘȚ][a-zăâîșț]+)((?:[A-ZĂÂÎȘȚ][a-zăâîșț]+)+)\b")


def spoken_name(name: str) -> dict[str, str]:
    """Words of a business name the voice would read as English, respelled.

    "Zice plas în loc de plus, la DentPlus" (10 Oct): a word with a capital
    inside it reads as an English brand. "Dent plus" reads as Romanian.
    """
    out = {}
    for m in _CAMEL.finditer(name):
        rest = re.findall(r"[A-ZĂÂÎȘȚ][a-zăâîșț]+", m.group(2))
        out[m.group(0)] = " ".join([m.group(1)] + [w.lower() for w in rest])
    return out


def _chunk_plan_for(kb) -> dict:
    plan = copy.deepcopy(CHUNK_PLAN)
    plan["formatPlan"]["replacements"] += [
        {"type": "exact", "key": written, "value": said} for written, said in spoken_name(kb.name).items()
    ]
    return plan


async def build_assistant(business_id: str) -> dict:
    """The per-call assistant, assembled from this business's own data.

    Same `build_system_prompt` the text channels use, with `channel="voice"`,
    so a policy edited in the dashboard changes what the caller is told on the
    next call — no redeploy, and no second copy of the prompt to drift.
    """
    kb = await KnowledgeBaseRepo().get(business_id)

    now = datetime.now(ZoneInfo(kb.timezone))
    chunk_plan = _chunk_plan_for(kb)
    greeting = kb.greeting or f"Bună ziua, ați sunat la {kb.name}. Cu ce vă pot ajuta?"

    return {
        "name": f"Receptio — {kb.name}",
        # The legal line first, then the business's own greeting. Vapi hands
        # the whole first message back as the opening assistant line, so the
        # model sees it too and needs no rule about it.
        "firstMessage": f"{ANNOUNCEMENT} {greeting}",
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
            # Multilingual v2 at 1.15, his choice on 10 Oct. On v4 Turbo she was
            # "prea lentă" and put an accent on word endings "zici că e horny".
            # Through Vapi v4 Turbo takes neither speed nor stability:
            # measured, speed 1.15 left the greeting at 14.5–14.8 characters a
            # second, and stability 1.0 left her pitch swinging 3.7–3.9
            # semitones. Multilingual v2 was the calmest measured (2.9, and a
            # lower pitch) and takes speed: 17.9 characters a second at 1.1.
            # It starts ~0.4s later than v4 on every line (voice latency
            # 470–720ms against ~200); he took that trade. Flash v2.5 was
            # rejected outright: "n-a vorbit clar, a avut un pisat de accent".
            "model": "eleven_multilingual_v2",
            # 1.05, down from 1.15 the same day: at 1.15 she stumbled over
            # "patruzeci și cinci de minute" like someone talking too fast.
            # On a sentence full of numbers: 18.4 characters a second at
            # 1.15, 16.2 at 1.05, 15.6 at 1.0; v4 Turbo, "prea lentă", read
            # the greeting at 14.8.
            "speed": 1.05,
            # Measured calm already at ElevenLabs' default; 0.7 was "plat"
            # on 21 Sept.
            "stability": 0.5,
            # Every level above 0 is paid for in prosody.
            "optimizeStreamingLatency": 0,
            # If multilingual v2 fails, the same voice on v4 Turbo, held to
            # Romanian: clear, only slower.
            "fallbackPlan": {
                "voices": [
                    {
                        "provider": "11labs",
                        "voiceId": settings.voice_id,
                        "model": "eleven_v4_turbo",
                        "language": "ro",
                        "stability": 0.5,
                        # Its own plan, or Vapi's English formatters again.
                        "chunkPlan": chunk_plan,
                    }
                ]
            },
            "chunkPlan": chunk_plan,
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
            # Vapi's low-latency profile. One notch below it, to stop turns
            # ending at a breath ("Ăă, da. De."), cost 1–2.8s of transcriber
            # latency per turn on a real call; the breath case is now handled
            # on our side (UNFINISHED_GRACE in llm.py), so speed wins here.
            "endpointLatencyAdjustmentLevel": 2,
            # Low: Alexandru stammered on purpose ("Ăă, da. Dar... Mai. Întâi,
            # ă.") and the receptionist came in twice. Soniox documents low
            # and negative values for callers who pause mid-sentence.
            "endpointSensitivity": 0.0,
            "customVocabulary": _vocabulary(kb),
            # If Soniox fails, Azure ro-RO takes over rather than the call
            # going deaf (a full call with no transcript, 2026-09-20 22:31).
            "fallbackPlan": {"transcribers": [{"provider": "azure", "language": "ro-RO"}]},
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
        # 0.4, back from 0.7 (10 Oct): "să răspundă imediat ce termin de
        # vorbit". The 0.7 was for "la început iar a intrat peste mine", and
        # it sat in front of every first sound; a turn that stops mid-
        # sentence is held on our side now (UNFINISHED_GRACE,
        # HESITATION_GRACE in llm.py). 0.4 is what the call he liked best
        # ran on.
        "startSpeakingPlan": {"waitSeconds": 0.4},
        # When the caller speaks while the receptionist is talking, she stops
        # — after one clear word, so she does not finish her sentence over
        # theirs, but not for a cough (voiceSeconds).
        "stopSpeakingPlan": {"numWords": 1, "voiceSeconds": 0.3, "backoffSeconds": 1.0},
        # No automatic hang-up on silence beyond Vapi's own timeout. Two
        # `customer.speech.timeout` hooks (ask at 8s, hang up at 16s) were
        # added for callers who go quiet; on the very next call the
        # transcriber produced nothing at all while Alexandru was talking,
        # and the hooks hung up on him. A silence rule cannot tell a quiet
        # caller from a deaf transcriber. 30s of true silence still ends
        # the call.
        "silenceTimeoutSeconds": 30,
        # But silence is not ignored either. 10 Oct: he stayed silent 10–15s
        # after "Este totul clar?" on purpose, and she neither spoke nor
        # closed. Vapi's clock starts when she stops speaking, and the hooks'
        # own lines do not restart it: at 8s and 10s the two spoke back to
        # back on a test call. So: she asks at 8s, signs off at 18s. Both
        # only speak (see STILL_THERE in llm.py for why neither may end the
        # call), once per silence; the caller speaking re-arms them.
        "hooks": [
            {
                "on": "customer.speech.timeout",
                "options": {"timeoutSeconds": 8, "triggerMaxCount": 1, "triggerResetMode": "onUserSpeech"},
                "do": [{"type": "say", "exact": list(STILL_THERE)}],
            },
            {
                "on": "customer.speech.timeout",
                "options": {"timeoutSeconds": 18, "triggerMaxCount": 1, "triggerResetMode": "onUserSpeech"},
                "do": [{"type": "say", "exact": list(SIGN_OFF)}],
            },
        ],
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
