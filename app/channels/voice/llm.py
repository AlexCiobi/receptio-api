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
import re
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.config import settings
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice/llm", tags=["voice"])

#: What the caller hears the instant their sentence ends, before the model has
#: produced a word. Measured on real calls: Vapi waits 0.4s after speech, the
#: model's first token takes another 1.2–2.5s, the voice ~0.9s to start — 3.5
#: to 4 seconds of quiet, and people start asking "mă auziți?" at two. A
#: receptionist says "da, o clipă" while she turns to the screen; so does this.
#:
#: Sent at once, not after a delay: no turn that needs the model can be
#: answered in under a second, so waiting only adds to the silence. Picked by
#: what the words ask for, so it is not the same phrase every time; never the
#: same phrase twice in a row within a call; nothing at all on a goodbye, a
#: thank-you, or a one-word "da".
#:
#: Vapi also sends a request at every 0.4s pause in the caller's speech and
#: cancels it when they go on. A filler answered to one of those is discarded
#: with the request, so only the turn the caller actually finished gets heard
#: — which is why nothing here counts turns.
#: Neutral, always. Never "Da, …": the caller has just asked a question, and
#: "Da, verific" is heard as an answer to it.
#: Varied by the opening word, not only by the whole phrase: on a real call
#: four of six fillers began "Un moment" and that is what the caller heard,
#: whatever followed. Each pool opens at least three different ways.
#:
#: Whole phrases, each with a comma. "Imediat." alone was 0.1s of audio on a
#: real call — a one-word chunk is read fast and flat, and Alexandru heard it
#: as rushed and run together. Two words and a comma give the voice a phrase
#: to shape and a pause to take.
FILLERS: dict[str, tuple[str, ...]] = {
    "lookup": (
        "Un moment, verific agenda. ", "O clipă, mă uit în agendă. ", "Imediat, verific. ",
        "Vă rog să-mi acordați un moment, verific. ", "O secundă, mă uit. ",
    ),
    "cancel": ("Un moment, caut programarea. ", "O clipă, verific. ", "Imediat, o caut. "),
    "price": ("Vă spun imediat, o clipă. ", "O clipă, vă rog. ", "Un moment, verific. ", "Imediat, vă spun. "),
    "default": (
        "Un moment, vă rog. ", "O clipă, vă rog. ", "Imediat, vă rog. ",
        "Vă rog să-mi acordați un moment, revin imediat. ", "O secundă, vă rog. ",
    ),
}

_LOOKUP_WORDS = (
    "program", "rezerv", "liber", "disponib", " loc ", "locuri", "reprogram", "mut ",
    "mâine", "maine", "poimâine", "poimaine", "luni ", "marți", "marti", "miercuri", "joi ",
    "vineri", "sâmbătă", "sambata", "sâmbăta", "duminică", "duminica", "săptămâna", "saptamana", "când", "cand ",
    "dimineaț", "dimineat", "după-amiaz", "dupa-amiaz", "după amiaz", "dupa amiaz", "pe seară", "pe seara", "seara ", "weekend",
)
_CANCEL_WORDS = ("anul", "renunț", "renunt", "nu mai pot veni", "nu mai vin", "nu mai ajung")
_PRICE_WORDS = ("cât costă", "cat costa", "costă", "costa ", "preț", "pret", "tarif", "cât e", "cat e", "cât durează", "cat dureaza", "durează", "dureaza")

#: A goodbye or a thank-you never gets a filler, whatever else is in it —
#: "o seară plăcută" contains "seară". These win over every list above.
_CLOSING_WORDS = (
    "la revedere", "revedere", "o zi bun", "o zi frumoas", "o zi plăcut", "o zi placut",
    "o seară", "o seara", "seară bun", "seara bun", "seară plăcut", "seara placut", "seară frumoas", "seara frumoas",
    "mulțumesc", "multumesc", "mersi", " pa ", "atât", "atat", "asta e tot", "asta-i tot", "toate cele", "numai bine",
)

#: Words a Romanian sentence does not end on. The transcriber sometimes ends
#: the turn at a breath — "Ăă, da. De." — and the caller goes on: "…la 10:30,
#: cu Dr. Ionescu". A filler spoken into that pause talks over them. Twice on
#: one call. So a turn that reads unfinished gets no filler; if it really was
#: the whole turn, the model answers it a second later anyway.
_UNFINISHED_TAIL = {
    "ă", "ăă", "ăăă", "â", "î", "îî", "hm", "hmm", "mm", "ee", "eee", "deci", "păi", "pai", "adică", "adica", "gen",
    "și", "si", "sau", "dar", "însă", "insa", "că", "ca", "să", "sa", "dacă", "daca", "când", "cand", "unde", "care", "cum", "pentru", "deoarece", "fiindcă", "iar",
    "la", "pe", "cu", "de", "din", "în", "in", "spre", "despre", "fără", "fara", "între", "intre", "după", "dupa", "înainte", "inainte", "până", "pana", "către", "catre", "prin",
    "un", "o", "niște", "niste", "vreo", "vreun", "cam", "mai", "foarte", "cel", "cea", "cei", "cele",
    "vreau", "doresc", "aș", "as", "pot", "trebuie", "prefer", "este", "e", "sunt", "am", "avem", "aveți", "aveti", "îmi", "imi", "mi",
    "ora", "ziua", "data", "numele", "doamna", "domnul", "doctor", "doctorul", "dr",
}

#: The same list, as the regex Vapi evaluates on the caller's live transcript
#: (`startSpeakingPlan.customEndpointingRules`, JavaScript `RegExp.test`). On a
#: real call the transcriber closed the turn at "marți sau miercuri, pe la." —
#: in the breath before "prânz" — and the receptionist asked morning or
#: afternoon. Suppressing our filler could not help; the turn was already
#: over. A rule here has the highest precedence in Vapi's endpointing, so a
#: turn that ends on one of these words waits for the rest. Trailing
#: punctuation is allowed because the transcript arrives as "pe la.".
UNFINISHED_TAIL_REGEX = (
    "(^|[\\s,.;:!?\"'])("
    + "|".join(sorted(_UNFINISHED_TAIL, key=len, reverse=True))
    + ")[\\s.,;:!?]*$"
)

#: One-word answers to a question of ours: the model replies in a breath.
_ACKS = {"da", "nu", "ok", "okay", "bine", "sigur", "perfect", "exact", "corect", "așa", "asa", "aha", "îhî", "ihi", "alo", "niciuna", "niciunul", "nimic"}


#: An explicit farewell. "Mulțumesc" alone is not one — a caller who thanks
#: us after hearing the free slots has not left.
_FAREWELLS = (
    "la revedere", "revedere", "o zi bun", "o zi frumoas", "o zi plăcut", "o zi placut",
    "o seară bun", "o seara bun", "o seară frumoas", "o seara frumoas", "o seară plăcut", "o seara placut",
    "toate cele", "numai bine", " pa ", "pa pa",
)
GOODBYES = (
    "Cu plăcere! O zi frumoasă și dumneavoastră. La revedere!",
    "Cu plăcere, vă așteptăm. La revedere!",
    "Mulțumim și noi. O zi bună! La revedere!",
)


#: A greeting the model opens with, on a channel where the greeting was
#: already spoken. Twice on two calls the model answered "Bună ziua. Aș dori
#: un detartraj" with "Bună ziua." — a courtesy reflex the prompt did not
#: cure — so the first words of a turn are held back until it is clear
#: whether they are one.
_GREETING_ECHO = re.compile(r"^\s*(bună\s+(ziua|seara|dimineața)|salut(are)?|bun[ăa])[\s!.,]*", re.IGNORECASE)
_GREETING_HOLD = 24


def strip_greeting_echo(text: str) -> str:
    return _GREETING_ECHO.sub("", text, count=1)


def is_farewell(text: str) -> bool:
    """A turn that is only a goodbye, with nothing else in it to answer.

    The one turn whose right answer needs no model: on a real call the model
    took 2.9s to produce "O zi frumoasă și dumneavoastră", and the caller
    waited 4.3s in silence for it. The reply here ends the call, because it
    contains Vapi's end-call phrase — exactly what the model's reply did.
    """
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    t = " " + " ".join(cleaned.split()) + " "
    if not any(f in t for f in _FAREWELLS):
        return False
    # Anything that asks for something means the goodbye is not the whole turn.
    return not any(w in t for w in _LOOKUP_WORDS + _CANCEL_WORDS + _PRICE_WORDS + (" cât ", " cat ", " când ", " unde ", " cum ", " dacă ", " daca ", "?"))


def looks_unfinished(text: str) -> bool:
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    words = cleaned.split()
    if not words:
        return True
    return words[-1] in _UNFINISHED_TAIL


def filler_for(text: str, spoken_before: list[str]) -> str | None:
    """The acknowledgement for this turn, or None if the turn wants none."""
    # Words are matched with their surrounding spaces ("luni ", " loc "), so
    # punctuation is turned into spaces first: "luni." must still be Monday.
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    t = " " + " ".join(cleaned.split()) + " "
    words = t.split()
    # Short turns — a name, "niciuna", "la zece" — are answered by the model in
    # about a second; a filler there is noise, and on a fragment it is an
    # interruption. Three words is where a request begins to take shape.
    if len(words) < 3 or all(w in _ACKS for w in words):
        return None
    if looks_unfinished(text):
        return None
    if any(w in t for w in _CLOSING_WORDS):
        return None
    if any(w in t for w in _CANCEL_WORDS):
        kind = "cancel"
    elif any(w in t for w in _LOOKUP_WORDS):
        kind = "lookup"
    elif any(w in t for w in _PRICE_WORDS):
        kind = "price"
    else:
        kind = "default"
    return _pick(FILLERS[kind], spoken_before)


def _head(phrase: str) -> str:
    return phrase.split()[0].lower().strip(",.")


def _pick(options: tuple[str, ...], spoken_before: list[str]) -> str:
    """A phrase that does not open the way the last two did."""
    recent = {_head(p) for p in spoken_before[-2:]}
    fresh = [p for p in options if _head(p) not in recent] or [p for p in options if p not in spoken_before[-2:]] or list(options)
    return random.choice(fresh)


#: Per-call memory of what was said, so no phrase repeats back to back. Calls
#: are short and few; trimmed so a long-running process does not grow it.
_spoken: dict[str, list[str]] = {}


def _remember(call_id: str, phrase: str) -> None:
    if len(_spoken) > 2000:
        for key in list(_spoken)[:1000]:
            _spoken.pop(key, None)
    _spoken.setdefault(call_id, []).append(phrase)


#: Calls whose greeting is already in our record. Vapi speaks the greeting
#: before the model exists, and our history began with the caller's words —
#: so the model, seeing no greeting of its own, greeted. The first turn's
#: speculative requests all arrive before any of them completes, hence a
#: process-level guard on top of the history check.
_greeted: set[str] = set()


def _vapi_greeting(messages: list[dict[str, Any]]) -> str | None:
    """Vapi's firstMessage: the assistant line before the first user line."""
    for m in messages:
        if m.get("role") == "user":
            return None
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip():
            return m["content"].strip()
    return None


async def _record_greeting(store, ctx: ChannelContext, messages: list[dict[str, Any]]) -> None:
    """Write the greeting Vapi spoke as the first assistant line, once per call."""
    if ctx.conversation_key in _greeted or sum(m.get("role") == "user" for m in messages) != 1:
        return
    greeting = _vapi_greeting(messages)
    if not greeting:
        return
    _greeted.add(ctx.conversation_key)
    if len(_greeted) > 2000:
        for key in list(_greeted)[:1000]:
            _greeted.discard(key)
    if await store.history(ctx):
        return
    await store.append(ctx, role="assistant", content=[{"type": "text", "text": greeting}], text=greeting)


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
    "find_available_slots": ("Un moment, verific agenda. ", "O clipă, mă uit în agendă. ", "Imediat, verific. "),
    "book_appointment": ("Un moment, notez programarea. ", "O clipă, o trec în agendă. ", "Imediat, o notez. "),
    "cancel_appointment": ("Un moment, anulez programarea. ", "Imediat, o anulez. "),
    "search_knowledge": ("O clipă, verific. ", "Imediat, verific. "),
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

    if is_farewell(text):
        goodbye = random.choice(GOODBYES)

        async def farewell():
            yield _chunk(chunk_id, model_name, {"role": "assistant", "content": goodbye})
            yield _chunk(chunk_id, model_name, {}, "stop")
            yield "data: [DONE]\n\n"
            # Still part of the conversation the dashboard shows.
            store = orchestrator.deps.conversations
            await store.append(ctx, role="user", content=text)
            await store.append(ctx, role="assistant", content=[{"type": "text", "text": goodbye}], text=goodbye)

        return StreamingResponse(farewell(), media_type="text/event-stream")

    filler = filler_for(text, _spoken.get(ctx.conversation_key, []))
    await _record_greeting(orchestrator.deps.conversations, ctx, messages)

    async def stream():
        spoken = False
        yield _chunk(chunk_id, model_name, {"role": "assistant", "content": ""})
        if filler:
            spoken = True
            _remember(ctx.conversation_key, filler)
            yield _chunk(chunk_id, model_name, {"content": filler + FLUSH})
        # The model's first words are held until there are enough of them to
        # tell a greeting echo from an answer; then sent, stripped if needed.
        held: str | None = ""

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
                event = await queue.get()
                if event is DONE:
                    break
                if isinstance(event, Exception):
                    logger.error("voice llm turn failed (business=%s call=%s): %r", business_id, ctx.conversation_key, event)
                    yield _chunk(chunk_id, model_name, {"content": "Îmi pare rău, am o problemă tehnică. Vă rog să reveniți."})
                    break
                if event["type"] == "text":
                    spoken = True
                    if held is not None:
                        held += event["delta"]
                        if len(held) < _GREETING_HOLD:
                            continue
                        delta, held = strip_greeting_echo(held), None
                        if not delta:
                            continue
                        yield _chunk(chunk_id, model_name, {"content": delta})
                        continue
                    yield _chunk(chunk_id, model_name, {"content": event["delta"]})
                elif event["type"] == "tool" and not spoken:
                    # No filler went out (a short ack, say) and the model went
                    # to the diary anyway: say so rather than go quiet.
                    bridge = BRIDGE.get(event["name"])
                    if bridge:
                        spoken = True
                        phrase = _pick(bridge, _spoken.get(ctx.conversation_key, []))
                        _remember(ctx.conversation_key, phrase)
                        yield _chunk(chunk_id, model_name, {"content": phrase + FLUSH})
        finally:
            if not task.done():
                task.cancel()
        if held:
            yield _chunk(chunk_id, model_name, {"content": strip_greeting_echo(held)})
        yield _chunk(chunk_id, model_name, {}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
