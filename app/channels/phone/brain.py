"""The words of a call on our own voice line, turn by turn.

LiveKit does the telephony, the transcription, the voice and the
turn-taking; this decides what the receptionist says. It is the Vapi line's
custom-LLM endpoint (`app/channels/voice/llm.py`) without the HTTP: the same
orchestrator, and the same rules, imported rather than copied, so a fix made
on one line after a real call holds on the other. The rules were each paid for
by a real call; their reasons are written where they are defined.

What differs from the Vapi endpoint is only the plumbing:
  * the conversation arrives as LiveKit's chat context, not as Vapi's
    message list (same shape once converted: role + text);
  * "speak what you have, now" is a `FLUSH` marker, not Vapi's `<flush />`;
  * a goodbye ends the call because the agent hangs up after it has been
    spoken (`hangup_after`), not because Vapi matched an end-call phrase;
  * the greeting is spoken by the agent before any turn, and written to the
    conversation once, at the start of the call.

Kept free of LiveKit imports so it is tested on its own.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Any, AsyncIterator

from app.channels.phone.numbers import say_numbers
from app.channels.voice.llm import (
    _CANCEL_WORDS,
    _CLOSING_ASKED,
    _YES,
    FILLERS,
    _GREETINGS,
    _OPEN_QUESTIONS,
    ANYTHING_ELSE_QUESTIONS,
    BRIDGE,
    GOODBYE_GRACE,
    HESITATION_GRACE,
    STALL_AFTER,
    STALLS,
    THINKING_ACKS,
    UNFINISHED_GRACE,
    _ACKS_SAID,
    _GREETING_HOLD,
    _NUMBER_TAIL,
    _Outbox,
    _last_assistant_text,
    _last_user_text,
    _pick,
    _remember,
    _spoken,
    announces_question,
    asked_for_more,
    caller_turn,
    closing_goodbye,
    filler_for,
    grace_for,
    heard,
    hesitates,
    in_closing,
    is_farewell,
    looks_unfinished,
    is_ours,
    may_still_greet,
    needs_anything_else,
    needs_diary,
    speak_numbers,
    strip_greeting_echo,
    wants_time,
)
from app.channels.voice.llm import SIGN_OFF, STILL_THERE
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext

logger = logging.getLogger(__name__)

#: "Speak what you have, now." The agent turns it into LiveKit's flush.
FLUSH = object()

#: The first piece of an answer may go to the voice at a comma rather than a
#: full stop, once it is this long: "Luni până vineri, de la 9:00 până la
#: 19:00, iar sâmbăta…" is one sentence, and the caller waited for all of it.
#: Shorter pieces ("Am notat,") were read flat on Vapi (21 Sept); LiveKit
#: keeps one voice session for the whole reply, so the clause is not read as
#: a sentence of its own.
FIRST_CLAUSE = 30


_HOUR_WORDS = (
    "unu|una|două|doua|doi|trei|patru|cinci|șase|sase|șapte|sapte|opt|nouă|noua|zece|unsprezece|"
    "douăsprezece|douasprezece|treisprezece|paisprezece|cincisprezece|șaisprezece|saisprezece|"
    "șaptesprezece|saptesprezece|optsprezece|nouăsprezece|nouasprezece"
)


def wants_lean(text: str, asked_before: str, filler: str | None) -> bool:
    """A turn the model can answer in one fast round, without the tools.

    Asked without the tools, its first word comes ~0.7s sooner (12 Oct), and
    the lean round now carries the diary's next free times, so "aveți loc
    mâine?" is answered there too: with the tools it took two rounds, 4.3s to
    the answer, on his first real call. With the tools still: a cancellation,
    and a turn that goes on a booking (a time picked, a yes, a name, given in
    answer to a question of ours). The model can always say it needs them
    (`lean_miss`), at the cost of the time it took to say so.
    """
    t = " " + " ".join(re.sub(r"[^\w\s-]", " ", text.lower()).split()) + " "
    # "La 11." or, as the transcriber often writes it, "La nouă." (his fifth
    # call: the words went the slow way, 4.5s).
    picks_time = bool(re.search(r"\b(la|ora|de la)\s+(\d+|" + _HOUR_WORDS + r")\b", t)) and not set(t.split()) & _YES
    # The name given after she asked for it ("Pe ce nume…?", "…numele
    # complet?"): the fast model writes the booking and the tool makes it
    # (orchestrator `_lean_book`).
    if (filler and filler in BRIDGE["book_appointment"]) or (
        "nume" in asked_before.lower() and len(t.split()) <= 5 and not re.search(r"\d", t)
    ):
        return True
    if any(w in t for w in _CANCEL_WORDS):
        return False
    # A yes ("Da.", "Bine, sunt de acord.") stays with the fast model, which
    # has the whole call, the free times and the caller's bookings; it books,
    # or says it needs the tools. Checked before the filler rule below: on 13
    # Oct "Bine, sunt de acord." got the ack filler, went to Claude, 4.8s.
    if set(t.split()) & _YES or " de acord " in t:
        return True
    if filler and filler not in FILLERS["lookup"] and not (picks_time and filler in _ACKS_SAID):
        return False
    low = asked_before.lower()
    answering = asked_before.rstrip().endswith("?") and not any(q in low for q in _OPEN_QUESTIONS + _CLOSING_ASKED)
    if not answering:
        return True
    # A time picked from the free times read out ("La 15:00.") is answered
    # by asking the name, which needs no tool: with the tools it took 5.3s
    # (12 Oct, text probe). A yes or a name goes on to the booking itself.
    if picks_time:
        return True
    # A question of the caller's own is not an answer to hers: "Și ce prețuri
    # aveți?" after "Doriți o programare?" went the slow way (12 Oct).
    asks = "?" in text or t.split()[:1] in (["cât"], ["cat"], ["ce"], ["care"], ["unde"], ["când"], ["cand"], ["cum"], ["aveți"], ["aveti"])
    return bool(needs_diary(t)) or bool(asks)


#: Before her first sound, on the turn right after the caller went on past a
#: pause (two of their lines with nothing real of hers between). Not for the
#: rest of the call: the Vapi line's rule (PAUSER_GRACE, 1.5s on every turn
#: once it happened, for his mother's slow speech) added 1.5s to every
#: answer of his second real call on this line after one pause (12 Oct), on
#: a line that ends turns on 0.45s of silence and splits sentences more.
JOINED_GRACE = 0.4
#: After "Mai aveți alte întrebări?" the caller's question often comes in
#: pieces; Vapi waited 1.5s here.
CLOSING_GRACE = 0.8


def _last_real_line(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant":
            text = str(m.get("content") or "").strip()
            if text and text not in STILL_THERE + SIGN_OFF and not is_ours(text):
                return text
    return _last_assistant_text(messages)


def joined(messages: list[dict[str, Any]]) -> bool:
    """This turn is the caller going on after a pause: their last two lines run on."""
    roles = []
    for m in reversed(messages):
        if m.get("role") == "assistant" and not is_ours(str(m.get("content") or "")):
            break
        roles.append(m.get("role"))
    return roles.count("user") >= 2


#: A turn that is only a greeting ("Bună ziua.") waits this long before it is
#: answered. The caller nearly always goes on ("…Care e programul?"), and on
#: our first simulated call (12 Oct) "Cu ce vă pot ajuta?" started into the
#: question and was cut off, which cost the real answer a second.
GREETING_ONLY_WAIT = 1.2


def only_greets(text: str) -> bool:
    words = " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())
    return bool(words) and (words in _GREETINGS or words in ("alo", "alo bună ziua", "alo buna ziua"))


def first_clause(text: str) -> int:
    """Where the first piece of an answer may be cut at a comma, or 0."""
    cut = text.rfind(", ")
    return cut + 1 if cut + 1 >= FIRST_CLAUSE else 0


def spoken_form(text: str, replacements: dict[str, str], phonemes: bool = False) -> str:
    """The text as the voice should read it: "Dr." -> "doctor", "DentPlus" -> "Dent plus"."""
    for written, said in replacements.items():
        text = text.replace(written, said)
    if phonemes:
        for pattern, sounds in PHONEMES:
            text = pattern.sub(sounds, text)
    return text


def _ipa(*words: str) -> str:
    return " ".join("<<" + "|".join(w.split()) + ">>" for w in words)


#: Words Cartesia's Romanian voice says wrong, given as sounds with the stress
#: marked (Cartesia's inline phonemes). 14 Oct, his call: "detaaartraj" and
#: "Deent plus", both drawn out; the same text sent whole sounded right.
PHONEMES = [
    (re.compile(r"\b[Dd]etartrajului\b"), _ipa("d e t a r ˈ t r a ʒ u l u j")),
    (re.compile(r"\b[Dd]etartrajul\b"), _ipa("d e t a r ˈ t r a ʒ u l")),
    (re.compile(r"\b[Dd]etartraj\b"), _ipa("d e t a r ˈ t r a ʒ")),
    # "Dent" only: with "plus" in phonemes too, his next call heard "Dent plas";
    # as plain text "plus" was always right.
    (re.compile(r"\bDent plus\b"), _ipa("ˈ d e n t") + " plus"),
]


class Brain:
    """One call's receptionist: everything said on it goes through `reply`."""

    def __init__(
        self,
        orchestrator: Orchestrator,
        business_id: str,
        call_id: str,
        caller: str | None,
        replacements: dict[str, str] | None = None,
        phonemes: bool = False,
    ) -> None:
        self.orchestrator = orchestrator
        self.business_id = business_id
        self.call_id = call_id
        self.caller = caller
        self.replacements = replacements or {}
        self.phonemes = phonemes
        #: Set once a goodbye has gone out: the agent hangs up after it is heard.
        self.hangup_after = False

    def _ctx(self, messages: list[dict[str, Any]]) -> ChannelContext:
        return ChannelContext(
            business_id=self.business_id,
            channel=Channel.VOICE,
            # One conversation per call, as on the Vapi line.
            conversation_key=self.call_id,
            contact_phone=self.caller,
            heard=heard(messages),
        )

    async def record_greeting(self, greeting: str) -> None:
        """The greeting is the first line of the conversation the model reads.

        Without it the model, seeing no greeting of its own, greets again
        (the Vapi line learned this on 20 Sept).
        """
        store = self.orchestrator.deps.conversations
        ctx = self._ctx([])
        if not await store.history(ctx):
            await store.append(ctx, role="assistant", content=[{"type": "text", "text": greeting}], text=greeting)

    def _say(self, text: str) -> str:
        return spoken_form(say_numbers(text), self.replacements, self.phonemes)

    async def reply(self, messages: list[dict[str, Any]]) -> AsyncIterator[Any]:
        """What the receptionist says to the caller's latest turn.

        `messages` is the call so far, oldest first, as `{"role", "content"}`
        with the text the caller was heard to say and what was actually
        spoken back. Yields text for the voice and `FLUSH` markers. Cancelled
        (the caller went on, or LiveKit dropped a preemptive attempt), it
        leaves nothing behind unless a tool already ran.
        """
        started = time.monotonic()
        text = caller_turn(messages) or _last_user_text(messages)
        if not text:
            return
        ctx = self._ctx(messages)
        store = self.orchestrator.deps.conversations
        hold = JOINED_GRACE if joined(messages) else 0.0
        closing = in_closing(messages)

        if wants_time(text):
            await asyncio.sleep(max(GOODBYE_GRACE, hold))
            yield random.choice(THINKING_ACKS)
            return

        # Her last real question: "Alo, mă auziți?" between "Pe ce nume fac
        # programarea?" and the name is not what the name answers (his third
        # call went the slow way because of it).
        asked_before = _last_real_line(messages)

        if is_farewell(text, asked_before):
            goodbye = closing_goodbye(text)
            await asyncio.sleep(max(GOODBYE_GRACE, hold))
            self.hangup_after = True
            yield goodbye
            # Still part of the conversation the dashboard shows.
            await store.append(ctx, role="user", content=text)
            await store.append(ctx, role="assistant", content=[{"type": "text", "text": goodbye}], text=goodbye)
            return

        more = asked_for_more(messages)
        if more:
            hold = max(hold, CLOSING_GRACE)
        spoken_before = _spoken.get(self.call_id, [])
        filler = None if more else filler_for(text, spoken_before, asked_before)
        grace = max(grace_for(text, self.call_id, asked_before), hold) if filler else 0.0

        if only_greets(text):
            await asyncio.sleep(GREETING_ONLY_WAIT)
        elif hesitates(text) or (more and announces_question(text)):
            await asyncio.sleep(HESITATION_GRACE)
        elif looks_unfinished(text):
            await asyncio.sleep(UNFINISHED_GRACE)

        queue: asyncio.Queue = asyncio.Queue()
        done = object()
        lean = wants_lean(text, asked_before, filler)
        if filler and "?" in text and (filler in _ACKS_SAID or filler in BRIDGE["book_appointment"]):
            # "De unde știți?" after "Pe numele …, da?" got "Un moment, notez
            # programarea" (his sixth call): a question gets an answer, not
            # an acknowledgement of something he did not say.
            filler, grace = None, 0.0
        if lean and filler in FILLERS["lookup"]:
            # The lean round has the free times and answers in ~1s: no "O
            # clipă, mă uit în agendă" first. 12 Oct, his fourth call: he
            # wants a conversation, "nu să caute un răspuns pentru fiecare
            # întrebare". If the model needs the tools after all, the
            # recheck bridge still says "O clipă, verific."
            filler, grace = None, 0.0

        async def pump() -> None:
            try:
                missed = False
                async for event in self.orchestrator.respond_stream(ctx, text, lean=lean):
                    if event["type"] == "lean_miss":
                        missed = True
                        break
                    await queue.put(event)
                if missed:
                    await queue.put({"type": "recheck"})
                    async for event in self.orchestrator.respond_stream(ctx, text):
                        await queue.put(event)
            except Exception as exc:  # noqa: BLE001 — said on the call, below
                await queue.put(exc)
            finally:
                await queue.put(done)

        task = asyncio.create_task(pump())
        loop = asyncio.get_running_loop()
        stall_at = loop.time() + STALL_AFTER
        speak_at = loop.time() + hold
        spoken = voiced = False
        held, opening = "", True
        answer, failed = "", False
        outbox = _Outbox(allowed=closing)
        first_said = False
        first_sound_at: float | None = None
        may_bridge = not filler or filler in _ACKS_SAID

        async def until_speak() -> None:
            wait = speak_at - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)

        def mark() -> None:
            nonlocal first_sound_at
            if first_sound_at is None:
                first_sound_at = time.monotonic()

        try:
            if filler:
                if grace:
                    await asyncio.sleep(grace)
                spoken = voiced = True
                _remember(self.call_id, filler)
                mark()
                yield self._say(filler)
                yield FLUSH
            while True:
                if spoken:
                    event = await queue.get()
                else:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=max(0.0, stall_at - loop.time()))
                    except asyncio.TimeoutError:
                        spoken = voiced = True
                        may_bridge = False
                        phrase = _pick(STALLS, _spoken.get(self.call_id, []))
                        _remember(self.call_id, phrase)
                        mark()
                        yield phrase
                        yield FLUSH
                        continue
                if event is done:
                    break
                if isinstance(event, Exception):
                    failed = True
                    logger.error("phone turn failed (business=%s call=%s): %r", self.business_id, self.call_id, event)
                    mark()
                    yield "Îmi pare rău, am o problemă tehnică. Vă rog să reveniți."
                    break
                if event["type"] == "text":
                    spoken = True
                    if event["delta"].strip():
                        may_bridge = False
                    answer += event["delta"]
                    held += event["delta"]
                    if opening:
                        if len(held) < _GREETING_HOLD and may_still_greet(held):
                            continue
                        held, opening = strip_greeting_echo(held), False
                    tail = _NUMBER_TAIL.search(held)
                    ready, held = (held[: tail.start()], held[tail.start():]) if tail else (held, "")
                    out = outbox.take(speak_numbers(ready)) if ready else ""
                    if not out and not first_said and (cut := first_clause(outbox.buf)):
                        out, outbox.buf = outbox.buf[:cut], outbox.buf[cut:].lstrip()
                        outbox.sent = True
                    if out:
                        if not voiced:
                            await until_speak()
                            voiced = True
                        mark()
                        yield self._say(out)
                        # Her first sentence goes to the voice now, not when
                        # the answer ends (11 Oct: 1.1–1.4s later without it).
                        if not first_said:
                            first_said = True
                            yield FLUSH
                elif event["type"] == "recheck":
                    # The lean ask said it needs the tools: say so, as for a tool.
                    bridge = BRIDGE["search_knowledge"] if may_bridge else None
                    if bridge:
                        await until_speak()
                        spoken = voiced = True
                        may_bridge = False
                        phrase = _pick(bridge, _spoken.get(self.call_id, []))
                        _remember(self.call_id, phrase)
                        mark()
                        yield self._say(phrase)
                        yield FLUSH
                elif event["type"] == "tool":
                    if event["name"] in ("book_appointment", "cancel_appointment"):
                        outbox.allowed = True
                    bridge = BRIDGE.get(event["name"]) if may_bridge else None
                    if bridge:
                        await until_speak()
                        spoken = voiced = True
                        may_bridge = False
                        phrase = _pick(bridge, _spoken.get(self.call_id, []))
                        _remember(self.call_id, phrase)
                        mark()
                        yield self._say(phrase)
                        yield FLUSH
        finally:
            if not task.done():
                task.cancel()

        out = outbox.take(speak_numbers(strip_greeting_echo(held) if opening else held) if held else "", final=True)
        if out:
            if not voiced:
                await until_speak()
            mark()
            yield self._say(out)
        if closing and not failed and needs_anything_else(answer):
            yield " " + ANYTHING_ELSE_QUESTIONS
        if "la revedere" in answer.lower():
            self.hangup_after = True
        logger.info(
            "phone turn call=%s lean=%s first_sound=%.2fs total=%.2fs filler=%r text=%r answer=%r",
            self.call_id,
            lean,
            (first_sound_at - started) if first_sound_at else -1.0,
            time.monotonic() - started,
            filler,
            text,
            answer,
        )
