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
#: Whole phrases, at least two words. "Imediat." alone was 0.1s of audio on a
#: real call — a one-word chunk is read fast and flat, and Alexandru heard it
#: as rushed and run together. `<break>` is read aloud by the voice through
#: Vapi (9010c5a, reverted). The ellipsis that replaced the comma on 21 Sept
#: is a hesitation to ElevenLabs, and it drew out the word before it:
#: "prelungea ciudat cuvintele" (9 Oct). Plain punctuation now, written as a
#: person would say it; the comma that came out in one breath did so on
#: flash v2.5, which is no longer the model.
#:
#: Only where a receptionist would really check something: free times, a
#: booking, a cancellation. Not before what she knows by heart. 11 Oct, on
#: "Care e programul dumneavoastră?" answered "Imediat, verific.": "nu știi ca
#: recepționer ce program ai? … la întrebări gen cât costă, ce program aveți,
#: să nu mai zică o clipă, să spună direct". The hours, the prices, the
#: address are in her prompt; the model answers them, and the caller waits
#: for its first sentence (~1.7–2.3s on Sonnet 5.5) instead of hearing a
#: filler at once. Until 11 Oct every substantive turn got one, after three
#: seconds of silence on plain turns of a real call.
FILLERS: dict[str, tuple[str, ...]] = {
    "lookup": (
        "Un moment, verific agenda. ", "O clipă, mă uit în agendă. ", "Imediat, verific. ",
        "Vă rog să-mi acordați un moment, verific. ", "O secundă, mă uit. ",
    ),
    "cancel": ("Un moment, caut programarea. ", "O clipă, verific. ", "Imediat, caut programarea. "),
    # An answer to a question of ours. "Da." to "Vă convine?" got no filler
    # and the model's first word at ~2.3s: 2.5–4.1s of silence on every real
    # call, and on one the caller started again just as the receptionist
    # did. A "no" is never applauded.
    "ack_yes": ("Perfect, mulțumesc. ", "Foarte bine. ", "În regulă. "),
    "ack_no": ("Am înțeles. ", "În regulă. ", "Nicio problemă. "),
    # A short answer that is neither: "La nouă.", "Cu doctorul Marin."
    "ack_choice": ("În regulă. ", "Am înțeles. ", "Foarte bine. "),
}

_LOOKUP_WORDS = (
    "program", "rezerv", "liber", "disponib", " loc ", "locuri", "reprogram", "mut ",
    "mâine", "maine", "poimâine", "poimaine", "luni ", "marți", "marti", "miercuri", "joi ",
    "vineri", "sâmbătă", "sambata", "sâmbăta", "duminică", "duminica", "săptămâna", "saptamana", "când", "cand ",
    "dimineaț", "dimineat", "după-amiaz", "dupa-amiaz", "după amiaz", "dupa amiaz", "pe seară", "pe seara", "seara ", "weekend",
)
_CANCEL_WORDS = ("anul", "renunț", "renunt", "nu mai pot veni", "nu mai vin", "nu mai ajung")
#: What sends her to the diary. "programa" is a booking (programare,
#: programarea), "programul" is the opening hours — "program" alone matched
#: both, and the hours got "Imediat, verific." (11 Oct).
_BOOKING_WORDS = (
    "programa", "programăr", "programar", "programez", "programeaz", "programați", "programati",
    "rezerv", "liber", "disponib", " loc ", "locuri", "reprogram", "mut ", "pot veni", "putea veni", "să vin", "sa vin",
)
#: A day or a part of the day, with nothing booked in the sentence: "Aveți
#: ceva marți după-amiază?" is the diary; "Sunteți deschiși sâmbătă?" is not.
_WHEN_WORDS = tuple(w for w in _LOOKUP_WORDS if not w.startswith(("program", "rezerv", "liber", "disponib", " loc", "locuri", "reprogram", "mut")))
_HOURS_WORDS = (
    "program ", "programul", "orar", "deschis", "deschiși", "deschisi", "deschide", "închis", "inchis", "închide", "inchide",
    "lucrați", "lucrati", "ce oră", "ce ora",
)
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
#: Function words only. Verbs and nouns were in this list once ("aveți",
#: "e", "sunt", "vreau", "ora", "numele") and they end Romanian sentences
#: all the time — "cel mai bun pe care îl aveți." waited the grace period
#: on a real call, and the caller waited five seconds for the first word.
_UNFINISHED_TAIL = {
    "ă", "ăă", "ăăă", "â", "î", "îî", "hm", "hmm", "mm", "ee", "eee", "deci", "păi", "pai", "adică", "adica", "gen",
    "și", "si", "sau", "dar", "însă", "insa", "că", "ca", "să", "sa", "dacă", "daca", "pentru", "deoarece", "fiindcă", "iar",
    "la", "pe", "cu", "de", "din", "în", "in", "spre", "despre", "fără", "fara", "între", "intre", "după", "dupa", "înainte", "inainte", "până", "pana", "către", "catre", "prin",
    "un", "o", "niște", "niste", "vreo", "vreun", "cam", "mai", "foarte", "cel", "cea", "cei", "cele", "dr",
    # "Cât costă acest. Punere de." — a demonstrative points at what comes next.
    "acest", "această", "aceasta", "acel", "acea", "aceste", "acești", "acestei", "acestui", "următorul", "urmatorul", "următoarea", "urmatoarea",
}

#: One-word answers to a question of ours: the model replies in a breath.
_YES = {"da", "ok", "okay", "bine", "sigur", "perfect", "exact", "corect", "așa", "asa", "aha", "îhî", "ihi"}
_NO = {"nu", "niciuna", "niciunul", "nimic"}
_ACKS = _YES | _NO | {"alo"}
#: What may sit around a yes or a no and still leave it one: "Da, e perfect."
_ACK_GLUE = {"e", "este", "foarte", "chiar", "mulțumesc", "multumesc", "mersi"}
#: A yes said in other words: "Îmi convine asta, îmi convine."
_AGREE = _YES | {"convine", "potrivește", "potriveste", "excelent", "super", "minunat"}
#: How long a short answer to a question of ours may be and still get an ack
#: at once. "Prefer marți." and "Îmi convine asta, îmi convine." got none on
#: 10 Oct and the caller waited 3.4–3.5s in silence for the model.
_SHORT_ANSWER = 6
#: Questions that open the floor rather than ask for a choice. "Bună ziua."
#: to "Cu ce vă pot ajuta?" is not an answer to acknowledge.
_OPEN_QUESTIONS = ("cu ce vă", "cu ce va", "cum vă pot", "cum va pot", "vă ascult", "va ascult")

#: The receptionist's closing question. A bare "Nu." to it is the caller
#: leaving, not an answer to think about — through the model it took
#: 2.6–3.7s to reach "La revedere" on every real call.
_ANYTHING_ELSE = (
    "altceva", "alte întrebări", "alte intrebari", "vă mai pot ajuta", "va mai pot ajuta",
    "mai aveți", "mai aveti", "mai doriți", "mai doriti",
)
#: What a "no, that is all" may be made of, besides the no itself. "Nu, nu
#: mai am, mulțumesc frumos." is a goodbye; "Nu, mai am o întrebare." is not
#: ("o" and "întrebare" are not in here).
_NO_THANKS = _NO | {
    "mulțumesc", "multumesc", "mersi", "atât", "atat", "e", "asta", "tot", "bine", "ok", "frumos", "mult",
    "mai", "am", "nimic", "nicio", "întrebări", "intrebari", "altceva",
}

#: Once the receptionist has asked whether there is anything else, every
#: answer of hers that does not end on a question ends on this one. 10 Oct:
#: after "Este totul clar sau mai aveți întrebări?" he asked the price, got
#: it, and the line went silent. With the question, the caller says "nu,
#: mulțumesc" and the call closes on a goodbye.
ANYTHING_ELSE_QUESTIONS = "Mai aveți alte întrebări?"
_CLOSING_ASKED = ("întrebări", "intrebari", "altceva", "vă mai pot ajuta", "va mai pot ajuta")


def in_closing(messages: list[dict[str, Any]]) -> bool:
    """The receptionist has already asked whether there is anything else."""
    return any(
        m.get("role") == "assistant" and any(k in _content_text(m).lower() for k in _CLOSING_ASKED)
        for m in messages
    )


def asked_for_more(messages: list[dict[str, Any]]) -> bool:
    """What she said last, our own fillers aside, asked for more questions.

    The caller's last questions come here, and they come with pauses: on 10
    Oct he answered "Mai aveți alte întrebări?" with "Da." — 2.4s — a
    question — 2.3s — another, and the fillers came in twice, 0.7s into his
    pauses ("Taci, mă"). Nothing is said before her answer to these, and the
    answer waits `PAUSER_GRACE`.
    """
    for m in reversed(messages):
        if m.get("role") == "assistant":
            line = _content_text(m)
            if line and not is_ours(line):
                return any(k in line.lower() for k in _CLOSING_ASKED)
    return False


#: "Da." / "Da, mai am o întrebare." to "Mai aveți alte întrebări?": the
#: question is still to come. Before 10 Oct it got "Foarte bine." at once
#: and he was 2.4s from asking it.
_ANNOUNCE = _YES | {
    "am", "mai", "o", "una", "întrebare", "intrebare", "aș", "as", "avea", "vrea", "să", "sa",
    "întreb", "intreb", "vă", "va", "e", "ceva", "încă", "inca",
}


def announces_question(text: str) -> bool:
    words = set(_words(text).split())
    return bool(words & _YES) and words <= _ANNOUNCE and "?" not in text


class _Outbox:
    """What goes to the voice: whole sentences, as Vapi cuts them anyway.

    Before a booking or a cancellation in this call, none that asks for more
    questions. Haiku 5.5 ended its very first answer with "Mai aveți alte
    întrebări?" (11 Oct) despite the prompt, and once said, the rest of the
    call is in closing: no filler before the diary, and every answer held
    `PAUSER_GRACE`. Kept if it is all she had to say.
    """

    def __init__(self, allowed: bool) -> None:
        self.allowed, self.buf, self.dropped, self.sent = allowed, "", "", False

    def take(self, text: str, final: bool = False) -> str:
        self.buf += text
        cut = len(self.buf) if final else max(self.buf.rfind(c) for c in ".?!") + 1
        out, self.buf = self.buf[:cut], self.buf[cut:]
        if not self.allowed:
            kept = []
            for sentence in re.split(r"(?<=[.?!])(?=\s)", out):
                if sentence.strip().endswith("?") and any(k in sentence.lower() for k in _CLOSING_ASKED):
                    self.dropped += sentence
                else:
                    kept.append(sentence)
            out = "".join(kept)
            if final and not self.sent and not out.strip():
                out = self.dropped
        if out.strip():
            self.sent = True
        return out


def needs_anything_else(answer: str) -> bool:
    low = answer.lower()
    return bool(answer.strip()) and not answer.rstrip().endswith("?") and "la revedere" not in low and not any(
        k in low for k in _CLOSING_ASKED
    )


#: An explicit farewell. "Mulțumesc" alone is not one — a caller who thanks
#: us after hearing the free slots has not left.
_FAREWELLS = (
    "la revedere", "revedere", "o zi bun", "o zi frumoas", "o zi plăcut", "o zi placut",
    "o seară bun", "o seara bun", "o seară frumoas", "o seara frumoas", "o seară plăcut", "o seara placut",
    "toate cele", "numai bine", " pa ", "pa pa",
)
#: "That is all" — a closing with nothing asked. "Nu, atât. Mulțumesc frumos."
#: was answered "Vă așteptăm mâine" and the line stayed open; "te rog închide
#: apelul" got a filler. Either is a goodbye, whether or not the word is said.
_CLOSERS = (
    " atât ", " atat ", "asta e tot", "asta-i tot", "asta ar fi tot", "nimic altceva", "am terminat",
    "închide apelul", "inchide apelul", "închideți", "inchideti", "poți închide", "poti inchide", "închide te rog", "inchide te rog",
    # "Nu mai am nicio întrebare." got "Imediat, vă rog." and then the model.
    "nu mai am întrebări", "nu mai am intrebari", "nu mai am nicio întrebare", "nu mai am nicio intrebare",
    "nicio întrebare", "nicio intrebare", "nicio altă întrebare", "nicio alta intrebare", "nu mai am nimic",
    "e totul clar", "totul e clar", "totul este clar", "este totul clar", "e clar", "am înțeles totul", "am inteles totul",
)
#: Said by Vapi itself (hooks in assistant.py) when the caller is silent:
#: the first after 8s, the second at 18s. On 10 Oct he stayed silent
#: 10–15s after "Este totul clar?" and nothing happened at all. Neither line
#: ends the call, and neither may contain "la revedere" (an end-call phrase):
#: on 20 Sept a silence hook hung up on him while the transcriber heard
#: nothing. Vapi's own 30s silence timeout is the only hang-up.
STILL_THERE = ("Mai sunteți pe fir?", "Alo, mă auziți?")
SIGN_OFF = (
    "Dacă mai aveți nevoie de ceva, ne puteți suna oricând. O zi frumoasă!",
    "Vă mulțumim pentru apel. Ne puteți suna oricând. O zi bună!",
)

#: If nothing has been said this long into a turn, the receptionist says a
#: word. "Ok. Mulțumesc frumos." waited 8.7s for the model on a real call (10
#: Oct, 07:02), in silence; it did not happen again. A normal turn that
#: needs no filler is answered in ~1–1.5s.
STALL_AFTER = 2.5
STALLS = ("Un moment, vă rog. ", "O clipă, vă rog. ")

GOODBYES = (
    "Cu plăcere! O zi frumoasă și dumneavoastră. La revedere!",
    "Cu plăcere, vă așteptăm. La revedere!",
    "Mulțumim și noi. O zi bună! La revedere!",
)
#: After a plain "Nu." to "altceva?" — nothing was thanked, so no "Cu plăcere".
CLOSING_GOODBYES = (
    "Vă mulțumim pentru apel. O zi frumoasă! La revedere!",
    "În regulă, vă mulțumim. O zi bună! La revedere!",
)


#: A greeting the model opens with, on a channel where the greeting was
#: already spoken. Twice on two calls the model answered "Bună ziua. Aș dori
#: un detartraj" with "Bună ziua." — a courtesy reflex the prompt did not
#: cure — so the first words of a turn are held back until it is clear
#: whether they are one.
_GREETING_ECHO = re.compile(r"^\s*(bună\s+(ziua|seara|dimineața)|salut(are)?|bun[ăa])[\s!.,]*", re.IGNORECASE)
_GREETING_HOLD = 24


_GREETINGS = ("bună ziua", "buna ziua", "bună seara", "buna seara", "bună dimineața", "buna dimineata", "salutare", "salut")


def strip_greeting_echo(text: str) -> str:
    return _GREETING_ECHO.sub("", text, count=1)


def may_still_greet(text: str) -> bool:
    """The opening could still turn out to be a greeting.

    Only then is it held. The model's first words come alone, ~0.6s before
    the rest (measured 10 Oct): "Marți av" waited for the second burst while
    it could only ever be an answer.
    """
    h = " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())
    return any(g.startswith(h) or h.startswith(g) for g in _GREETINGS)


#: Times in words. "la ora 09:00" was read so fast the caller asked for it
#: again; digits are the voice's to rush, words it reads at the pace of
#: speech. Only clock times and hours after "ora"/"la": prices, dates and
#: durations read fine as digits.
_HOURS = (
    "zero", "unu", "două", "trei", "patru", "cinci", "șase", "șapte", "opt", "nouă", "zece",
    "unsprezece", "douăsprezece", "treisprezece", "paisprezece", "cincisprezece", "șaisprezece",
    "șaptesprezece", "optsprezece", "nouăsprezece", "douăzeci", "douăzeci și unu", "douăzeci și două", "douăzeci și trei",
)
_TENS = {2: "douăzeci", 3: "treizeci", 4: "patruzeci", 5: "cincizeci"}


def _minutes(m: int) -> str:
    if m == 15:
        return "și un sfert"
    if m == 30:
        return "și jumătate"
    if m < 20:
        return "și " + _HOURS[m]
    tens, units = divmod(m, 10)
    return "și " + _TENS[tens] + (f" și {_HOURS[units]}" if units else "")


def _clock(match: re.Match) -> str:
    h, m = int(match.group(1)), int(match.group(2))
    if h > 23 or m > 59:
        return match.group(0)
    return _HOURS[h] + (f" {_minutes(m)}" if m else "")


def _bare_hour(match: re.Match) -> str:
    h = int(match.group(2))
    return match.group(1) + (_HOURS[h] if h <= 23 else match.group(2))


_CLOCK = re.compile(r"\b(\d{1,2})[:.](\d{2})\b")
_BARE_HOUR = re.compile(r"(\b(?:ora|la|de la|până la|pana la)\s+)(\d{1,2})\b(?![:.]\d)")
#: A tail that may still be growing into a time — held for the next delta.
#: Whole: the number from its first digit, with the "ora"/"la" before it,
#: and those words even half-written ("o", "l"). The tail used to start
#: anywhere, so "la 10:30." held only "30." and "la 10:" went out alone —
#: "la zece:30" — and "o" + "ra 9" left the 9 a digit (11 Oct, once the
#: model writes clock times in digits).
_NUMBER_TAIL = re.compile(r"((?:\b(?:ora|la)\s+)?(?<![\d:.])\d{1,2}(?:[:.]\d{0,2})?|\b(?:o|or|ora|l|la)\s*)$")


def speak_numbers(text: str) -> str:
    """Clock times and hours as the receptionist would say them."""
    return _BARE_HOUR.sub(_bare_hour, _CLOCK.sub(_clock, text))


#: How long a turn that reads unfinished waits before the model is called.
#: "marți sau miercuri, pe la." — the caller was still talking. Vapi's own
#: endpointing rule for this (a regex on the live transcript) was evaluated
#: on partial transcripts too, which end on these words all the time, and
#: cost about a second on every turn. Here it costs only the unfinished
#: ones: if the caller goes on, Vapi cancels this request and sends the
#: whole sentence; if they really stopped, the answer is a moment late.
UNFINISHED_GRACE = 0.9
#: Before a canned goodbye or "Sigur, vă aștept.": "Nu, atât." — pause —
#: "Deci rămâne mâine la 9, nu?" on a real call. The goodbye carries the
#: end-call phrase; spoken on that speculative request it would have hung
#: up mid-sentence. A moment's wait lets the continuation cancel it; 1s
#: made the goodbye itself slow (2s after his last word, 10 Oct).
GOODBYE_GRACE = 0.6
#: Longer when the turn ends in a hesitation: the caller is thinking, and
#: an answer to "Aș vrea să spun..." is worse than a longer pause.
HESITATION_GRACE = 2.5


def is_farewell(text: str, asked_before: str = "") -> bool:
    """A turn that is only a goodbye, with nothing else in it to answer.

    The one turn whose right answer needs no model: on a real call the model
    took 2.9s to produce "O zi frumoasă și dumneavoastră", and the caller
    waited 4.3s in silence for it. The reply here ends the call, because it
    contains Vapi's end-call phrase — exactly what the model's reply did.

    `asked_before` is the receptionist's last line: a bare "Nu." is a goodbye
    only when it answers "Mai aveți nevoie de altceva?".
    """
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    t = " " + " ".join(cleaned.split()) + " "
    words = t.split()
    if any(k in asked_before.lower() for k in _ANYTHING_ELSE) and words and set(words) <= _NO_THANKS and set(words) & _NO:
        return True
    if not any(f in t for f in _FAREWELLS) and not any(c in t for c in _CLOSERS):
        return False
    # Anything that asks for something means the goodbye is not the whole turn.
    return not any(w in t for w in _LOOKUP_WORDS + _CANCEL_WORDS + _PRICE_WORDS + (" cât ", " cat ", " când ", " unde ", " cum ", " dacă ", " daca ")) and "?" not in text


def closing_goodbye(text: str) -> str:
    """The goodbye for a farewell turn: "Cu plăcere" only answers a thank-you."""
    t = text.lower()
    if any(w in t for w in ("mulțumesc", "multumesc", "mersi")):
        return random.choice(GOODBYES)
    return random.choice(CLOSING_GOODBYES)


#: A word that is only a sound: "ăăă", "aaaa", "hmmm", "ăh". The caller is
#: thinking, not done.
_HESITATION = re.compile(r"^(ă+h*|â+|î+|a+h*|e+|hm+|mh+|mm+|uh+m*|um+|ăm+)$")

#: The caller asking for time. Answered with a short "Sigur, vă aștept." and
#: then silence — no filler, no model, nothing that talks over their thinking.
_THINKING = (
    "să mă gândesc", "sa ma gandesc", "mă gândesc", "ma gandesc", "să mă uit", "sa ma uit",
    "stați puțin", "stati putin", "stai puțin", "stai putin", "stați așa", "stati asa", "stai așa", "stai asa",
    "lăsați-mă", "lasati-ma", "lăsați mă", "lasa-ma", "lasă-mă", "lasă mă",
    "așteptați", "asteptati", "așteaptă", "asteapta", "o secundă", "o secunda", "o clipă", "o clipa", "un moment", "un pic",
)
THINKING_ACKS = ("Sigur, vă aștept. ", "Desigur, nicio grabă. ", "Sigur, spuneți când sunteți gata. ")


def hesitates(text: str) -> bool:
    """A turn that ends in a hesitation: "…", "ăăă", "aş vrea să spun...".

    Soniox marks a trailing hesitation with "..." and the caller went on
    twice on one call — while the receptionist was already talking.
    """
    stripped = text.rstrip()
    if stripped.endswith(("...", "…")):
        return True
    words = re.sub(r"[^\w\s-]", " ", text.lower()).split()
    return bool(words) and bool(_HESITATION.match(words[-1]))


#: A word said twice running: "foarte, foarte, foarte". The caller is
#: composing the sentence as they speak.
_REPEATED = re.compile(r"\b(\w{2,})\b[\s,]+\b\1\b", re.IGNORECASE)


def thinks_aloud(text: str) -> bool:
    """A turn with the marks of thinking in it, wherever they fall.

    `hesitates` reads the end of a turn. This reads the whole of it: a "..."
    in the middle, a sound-word, a word said twice running, a sentence the
    transcriber closed on a word no Romanian sentence ends on ("să vin să.
    Săptămâna asta, cât mai. Devreme."). Such a caller pauses to think, and
    a filler spoken into one of those pauses talks over them — twice on a
    real call, the second time on a sentence that read complete.
    """
    if "..." in text or "…" in text:
        return True
    lowered = text.lower()
    if _REPEATED.search(lowered):
        return True
    words = re.sub(r"[^\w\s-]", " ", lowered).split()
    if any(_HESITATION.match(w) for w in words):
        return True
    sentences = [p.strip() for p in re.split(r"[.!?;]", lowered) if p.strip()]
    for sentence in sentences[:-1]:
        last = sentence.split()[-1]
        if last in _UNFINISHED_TAIL:
            return True
    return False


#: Calls whose caller has thought aloud once. They pause to think on every
#: turn after, including the ones that read complete.
_thinkers: set[str] = set()

#: How long the filler waits on such a turn. If the caller goes on, Vapi
#: cancels the request and nothing was said. The model runs meanwhile, so
#: the answer itself is not late by it. 1.5s once (they went on at 1.2s and
#: 2.2s); on 10 Oct a single "Ăă" made him a thinker for the whole call, every
#: filler after came 2.5–3s after his last word, and he said "a răspuns cam
#: greu". At 0.7 the next call still opened with "lag": "Aș dori o. Am o
#: carie…" made him a thinker and his first two answers waited for it. 0.3
#: is about what Vapi's own 0.4s wait already covers.
THINKING_GRACE = 0.3


def grace_for(text: str, call_id: str, asked_before: str = "") -> float:
    """The extra wait before the filler on this turn, for this caller.

    Only a turn that could still be growing waits. A turn that ends in "?"
    is finished — the rule `looks_unfinished` already keeps — and so is an
    answer to a question of ours: a name, a yes, a time. Waiting on those
    cost 2.1–2.9s before her first sound on every turn of a real call,
    which is what the caller felt as slow.
    """
    words = re.sub(r"[^\w\s-]", " ", text.lower()).split()
    if thinks_aloud(text):
        if len(_thinkers) > 2000:
            _thinkers.clear()
        _thinkers.add(call_id)
    if call_id not in _thinkers:
        return 0.0
    if text.rstrip().endswith("?"):
        return 0.0
    answering = asked_before.rstrip().endswith("?")
    if set(words) <= _YES | _NO | _ACK_GLUE or (answering and len(words) <= 4):
        return 0.0
    return THINKING_GRACE


def wants_time(text: str) -> bool:
    """The caller asked for a moment, and asked for nothing else."""
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    t = " " + " ".join(cleaned.split()) + " "
    if not any(k in t for k in _THINKING):
        return False
    return not any(w in t for w in _LOOKUP_WORDS + _CANCEL_WORDS + _PRICE_WORDS) and "?" not in text


def looks_unfinished(text: str) -> bool:
    # A question is finished whatever word it ends on: "…pe care îl aveți?"
    # waited the grace period on a real call.
    if text.rstrip().endswith("?"):
        return False
    if hesitates(text):
        return True
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    words = cleaned.split()
    if not words:
        return True
    return words[-1] in _UNFINISHED_TAIL


#: What the receptionist asked last. A name given after "numele
#: dumneavoastră complet?" goes straight to the diary, and the caller heard
#: three seconds of nothing before the bridge on a real call.
_NAME_ASKED = ("numele", "nume complet", "cum vă numiți", "cum va numiti")


def filler_for(text: str, spoken_before: list[str], asked_before: str = "") -> str | None:
    """The acknowledgement for this turn, or None if the turn wants none."""
    # Words are matched with their surrounding spaces ("luni ", " loc "), so
    # punctuation is turned into spaces first: "luni." must still be Monday.
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    t = " " + " ".join(cleaned.split()) + " "
    words = t.split()
    # Short turns — a name, "niciuna", "la zece" — are answered by the model in
    # about a second; a filler there is noise, and on a fragment it is an
    # interruption. Three words is where a request begins to take shape.
    ws = set(words)
    # A yes or a no to a question of ours gets a word at once; said into
    # nothing ("Da." after "Am notat.") it gets none, as before.
    # "Mai sunteți pe fir?" — "Da." is not an answer to be thanked for.
    if asked_before.strip() in STILL_THERE + SIGN_OFF:
        return None
    if asked_before.rstrip().endswith("?") and ws & (_YES | _NO) and ws <= _YES | _NO | _ACK_GLUE:
        return _pick(FILLERS["ack_no" if ws & _NO else "ack_yes"], spoken_before)
    if ws <= _ACKS:
        return None
    # A closing word in a turn that also asks for something is not a closing:
    # "Totul este clar. Dar am o întrebare… cât costă?" got no filler and three
    # seconds of silence (10 Oct). The same rule `is_farewell` keeps.
    asks = "?" in text or any(w in t for w in _LOOKUP_WORDS + _CANCEL_WORDS + _PRICE_WORDS)
    if not asks and (any(w in t for w in _CLOSING_WORDS) or any(c in t for c in _CLOSERS)):
        return None
    if wants_time(text):
        return None
    if any(k in asked_before.lower() for k in _NAME_ASKED) and len(words) <= 4 and not any(w in t for w in _LOOKUP_WORDS + _PRICE_WORDS):
        return _pick(BRIDGE["book_appointment"], spoken_before)
    # A short answer to a question of ours is finished: "Prefer marți." It
    # gets an acknowledgement; if the model then goes to the diary, the
    # bridge follows it. Not "Vă rog să-mi acordați un moment, verific…":
    # the model knew Tuesday's hours already and the answer waited behind
    # it. Not one composed aloud: "Ăă, sincer, la 7." — 0.6s — "15." (10
    # Oct, 13:16).
    closed_question = asked_before.rstrip().endswith("?") and not any(q in asked_before.lower() for q in _OPEN_QUESTIONS)
    if closed_question and "?" not in text and len(words) <= _SHORT_ANSWER and not looks_unfinished(text) and not thinks_aloud(text):
        kind = "ack_no" if ws & _NO else "ack_yes" if ws & _AGREE else "ack_choice"
        return _pick(FILLERS[kind], spoken_before)
    if len(words) < 3 or looks_unfinished(text):
        return None
    if any(w in t for w in _CANCEL_WORDS):
        return _pick(FILLERS["cancel"], spoken_before)
    if needs_diary(t):
        return _pick(FILLERS["lookup"], spoken_before)
    # The hours, a price, the address: she knows them and says them. If the
    # model goes to a tool after all, the bridge says so when it does.
    return None


def needs_diary(t: str) -> bool:
    """The turn asks for something only the diary knows (`t` is padded, lower-case)."""
    # "Bună seara, cât costă…" names no evening.
    t = re.sub(r"\bbun[ăa] (seara|dimineața|dimineata)\b", " ", t)
    if any(w in t for w in _BOOKING_WORDS):
        return True
    return any(w in t for w in _WHEN_WORDS) and not any(w in t for w in _HOURS_WORDS)


_ACKS_SAID = frozenset(FILLERS["ack_yes"] + FILLERS["ack_no"] + FILLERS["ack_choice"])


def _head(phrase: str) -> str:
    return phrase.split()[0].lower().strip(",.…")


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
#: They name the appointment, never "o"/"îl": "O clipă, o trec în agendă"
#: right after "Alexandru Ciobanu." sounded like the wrong pronoun for him.
BRIDGE = {
    "find_available_slots": ("Un moment, verific agenda. ", "O clipă, mă uit în agendă. ", "Imediat, verific. "),
    "book_appointment": ("Un moment, notez programarea. ", "O clipă, trec programarea în agendă. ", "Imediat, notez programarea. "),
    "cancel_appointment": ("Un moment, anulez programarea. ", "Imediat, anulez programarea. "),
    "search_knowledge": ("O clipă, verific. ", "Imediat, verific. "),
}


def url_token(business_id: str) -> str:
    return hmac.new(settings.vapi_secret.encode(), business_id.encode(), hashlib.sha256).hexdigest()[:32]


def llm_url(business_id: str) -> str:
    """The base URL Vapi appends `/chat/completions` to."""
    return f"{settings.public_url.rstrip('/')}/voice/llm/{business_id}/{url_token(business_id)}"


def _last_assistant_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "assistant" and isinstance(m.get("content"), str):
            return m["content"]
    return ""


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content")
            if isinstance(content, list):
                content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
            return (content or "").strip()
    return ""


def _content_text(m: dict[str, Any]) -> str:
    content = m.get("content")
    if isinstance(content, list):
        content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return (content or "").strip()


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s-]", " ", text.lower()).split())


#: Everything the receptionist says that is not the model's: fillers, bridges,
#: the stall line, the thinking ack, and what Vapi's silence hooks say.
_OURS = sorted(
    {_words(p) for p in (*sum(FILLERS.values(), ()), *sum(BRIDGE.values(), ()), *STALLS, *THINKING_ACKS, *STILL_THERE, *SIGN_OFF)},
    key=len,
    reverse=True,
)


def is_ours(line: str) -> bool:
    """A line made only of our own phrases, possibly cut off mid-word.

    Such a line on Vapi's transcript between two of the caller's means the
    caller went on while the receptionist was saying "un moment": one turn,
    split by a pause, not two.
    """
    rest = _words(line)
    while rest:
        head = next((p for p in _OURS if rest == p or rest.startswith(p + " ")), None)
        if head:
            rest = rest[len(head):].strip()
            continue
        # cut off mid-phrase, mid-word even: "vă rog să-mi acordați un"
        return any(p.startswith(rest) for p in _OURS)
    return True


def caller_turn(messages: list[dict[str, Any]]) -> str:
    """What the caller said since the receptionist last said something real.

    "Aș vrea și eu o programare, săptămâna viitoare, vineri. Sau. Joi." —
    pause, "Un moment, vă rog." — "Și să fie după ora 2." (10 Oct, a caller
    who speaks slowly). Only the last piece reached the model, which never
    learned she wanted an appointment. The pieces are put back together.
    """
    parts: list[str] = []
    for m in reversed(messages):
        role = m.get("role")
        if role == "user":
            text = _content_text(m)
            if text:
                parts.append(text)
        elif role == "assistant":
            if parts and not is_ours(_content_text(m)):
                break
        else:
            break
    return " ".join(reversed(parts))


def heard(messages: list[dict[str, Any]]) -> list[str]:
    """Every transcript of the caller's on this call, oldest first."""
    return [t for m in messages if m.get("role") == "user" and (t := _content_text(m))]


def pauses_mid_sentence(messages: list[dict[str, Any]]) -> bool:
    """The caller went on after the receptionist had started to speak.

    Two of the caller's lines with nothing but our own phrases between them:
    they paused, the transcriber took it for the end, and they were not done.
    """
    previous_user, only_ours_since = False, True
    for m in messages:
        role = m.get("role")
        if role == "user":
            if previous_user and only_ours_since:
                return True
            previous_user, only_ours_since = True, True
        elif role == "assistant" and previous_user and not is_ours(_content_text(m)):
            only_ours_since = False
    return False


#: How long the receptionist waits before her first sound, for a caller who
#: has already been talked over once on this call. His mother (10 Oct) speaks
#: slowly with long pauses and was cut off mid-sentence; a fluent caller gets
#: none of this wait, since the signal only appears when someone paused.
#: Questions too: "…după aia cât. Costă?" — 1s — "La ce mi-ai făcut acolo
#: rezervare?" (10 Oct, his last questions). A question ends a sentence, not
#: necessarily the turn.
PAUSER_GRACE = 1.5


def patience_for(messages: list[dict[str, Any]], text: str) -> float:
    return PAUSER_GRACE if pauses_mid_sentence(messages) else 0.0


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
    text = caller_turn(messages) or _last_user_text(messages)
    call = body.get("call") or {}
    customer = call.get("customer") or body.get("customer") or {}

    ctx = ChannelContext(
        business_id=business_id,
        channel=Channel.VOICE,
        # One conversation per call. Vapi sends its own transcript every turn;
        # ours is the record, keyed by the call, and it is what the model sees.
        conversation_key=call.get("id") or f"vapi:{hashlib.sha1(json.dumps(messages[:2]).encode()).hexdigest()[:16]}",
        contact_phone=customer.get("number"),
        heard=heard(messages),
    )
    orchestrator: Orchestrator = request.app.state.orchestrator
    # Before her first sound, for a caller who pauses mid-sentence.
    hold = patience_for(messages, text)
    closing = in_closing(messages)
    model_name = body.get("model") or "recepta-voice"
    chunk_id = f"chatcmpl-{ctx.conversation_key[-12:]}"

    if not text:
        # Nothing to answer (a system-only warm-up); say nothing rather than invent.
        async def empty():
            yield _chunk(chunk_id, model_name, {"role": "assistant", "content": ""}, "stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(empty(), media_type="text/event-stream")

    if wants_time(text):
        ack = random.choice(THINKING_ACKS)

        async def wait():
            await asyncio.sleep(max(GOODBYE_GRACE, hold))
            yield _chunk(chunk_id, model_name, {"role": "assistant", "content": ack})
            yield _chunk(chunk_id, model_name, {}, "stop")
            yield "data: [DONE]\n\n"

        return StreamingResponse(wait(), media_type="text/event-stream")

    asked_before = _last_assistant_text(messages)

    if is_farewell(text, asked_before):
        goodbye = closing_goodbye(text)

        async def farewell():
            await asyncio.sleep(max(GOODBYE_GRACE, hold))
            yield _chunk(chunk_id, model_name, {"role": "assistant", "content": goodbye})
            yield _chunk(chunk_id, model_name, {}, "stop")
            yield "data: [DONE]\n\n"
            # Still part of the conversation the dashboard shows.
            store = orchestrator.deps.conversations
            await store.append(ctx, role="user", content=text)
            await store.append(ctx, role="assistant", content=[{"type": "text", "text": goodbye}], text=goodbye)

        return StreamingResponse(farewell(), media_type="text/event-stream")

    # The caller's last questions: no filler before her answer, and a moment
    # first, in case another question is on its way.
    more = asked_for_more(messages)
    if more:
        hold = max(hold, PAUSER_GRACE)
    filler = None if more else filler_for(text, _spoken.get(ctx.conversation_key, []), asked_before)
    await _record_greeting(orchestrator.deps.conversations, ctx, messages)

    grace = max(grace_for(text, ctx.conversation_key, asked_before), hold) if filler else 0.0

    async def stream():
        spoken = False
        yield _chunk(chunk_id, model_name, {"role": "assistant", "content": ""})
        if hesitates(text) or (more and announces_question(text)):
            await asyncio.sleep(HESITATION_GRACE)
        elif looks_unfinished(text):
            await asyncio.sleep(UNFINISHED_GRACE)
        # The model's text is held back a little before the voice gets it:
        # the first words until a greeting echo can be told from an answer,
        # and any tail that may still be growing into a time ("la ora 0",
        # "9", ":30" arrive as three deltas).
        held = ""
        opening = True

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
        loop = asyncio.get_running_loop()
        stall_at = loop.time() + STALL_AFTER
        # Nothing at all is said before this, for a caller who pauses mid-
        # sentence: if they go on, Vapi cancels the request and they were not
        # talked over.
        speak_at = loop.time() + hold
        voiced = False
        answer, failed = "", False
        outbox = _Outbox(allowed=closing)
        first_said = False

        async def until_speak() -> None:
            wait = speak_at - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)

        # A bridge may still follow an acknowledgement: "În regulă." — the
        # model goes to the diary — "Un moment, verific agenda."
        may_bridge = not filler or filler in _ACKS_SAID
        try:
            if filler:
                # A caller who thinks aloud gets a moment first; the model
                # is already running, so only her first sound moves.
                if grace:
                    await asyncio.sleep(grace)
                spoken = voiced = True
                _remember(ctx.conversation_key, filler)
                yield _chunk(chunk_id, model_name, {"content": filler + FLUSH})
            while True:
                if spoken:
                    event = await queue.get()
                else:
                    try:
                        wait = max(0.0, stall_at - asyncio.get_running_loop().time())
                        event = await asyncio.wait_for(queue.get(), timeout=wait)
                    except asyncio.TimeoutError:
                        spoken = voiced = True
                        may_bridge = False
                        phrase = _pick(STALLS, _spoken.get(ctx.conversation_key, []))
                        _remember(ctx.conversation_key, phrase)
                        yield _chunk(chunk_id, model_name, {"content": phrase + FLUSH})
                        continue
                if event is DONE:
                    break
                if isinstance(event, Exception):
                    failed = True
                    logger.error("voice llm turn failed (business=%s call=%s): %r", business_id, ctx.conversation_key, event)
                    yield _chunk(chunk_id, model_name, {"content": "Îmi pare rău, am o problemă tehnică. Vă rog să reveniți."})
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
                    if out:
                        if not voiced:
                            await until_speak()
                            voiced = True
                        # Her first sentence is spoken now, not when the
                        # answer ends: without the flush the voice started
                        # 1.1–1.4s after it, against 0.4s for a filler, which
                        # is flushed (11 Oct, once the hours lost theirs).
                        if not first_said:
                            out, first_said = out + FLUSH, True
                        yield _chunk(chunk_id, model_name, {"content": out})
                elif event["type"] == "tool":
                    if event["name"] in ("book_appointment", "cancel_appointment"):
                        outbox.allowed = True
                    # Nothing but an ack went out and the model went to the
                    # diary: say so rather than go quiet.
                    bridge = BRIDGE.get(event["name"]) if may_bridge else None
                    if bridge:
                        await until_speak()
                        spoken = voiced = True
                        may_bridge = False
                        phrase = _pick(bridge, _spoken.get(ctx.conversation_key, []))
                        _remember(ctx.conversation_key, phrase)
                        yield _chunk(chunk_id, model_name, {"content": phrase + FLUSH})
        finally:
            if not task.done():
                task.cancel()
        out = outbox.take(speak_numbers(strip_greeting_echo(held) if opening else held) if held else "", final=True)
        if out:
            if not voiced:
                await until_speak()
            yield _chunk(chunk_id, model_name, {"content": out})
        if closing and not failed and needs_anything_else(answer):
            yield _chunk(chunk_id, model_name, {"content": " " + ANYTHING_ELSE_QUESTIONS})
        yield _chunk(chunk_id, model_name, {}, "stop")
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
