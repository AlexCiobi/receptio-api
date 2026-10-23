"""Our own voice line: a LiveKit agent answering calls, no Vapi in the path.

Run it with the phone virtualenv (requirements-phone.txt):

    .venv-phone/bin/python -m app.channels.phone.agent dev

It connects out to LiveKit Cloud and waits; there is no public URL to
expose. A call on the business's `own_voice_number` comes in over LiveKit's
SIP, LiveKit opens a room for it and dispatches this agent there. The agent
transcribes with Soniox (EU), answers through the same orchestrator as every
other channel (`brain.py`), and speaks through LiveKit's TTS.

Why a line of our own (12 Oct): on Vapi, direct answers reached his phone in
3.5–4.2s; a competitor answers in 1.7–3.1s. Vapi runs in us-west-2 and
called our brain in Frankfurt on every turn, decided the end of the caller's
turn itself, and held text at the voice. The Vapi line is kept as it was
(git tag `vapi-final-2026-10-11`, still live on +1 219 285 7454).
"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from dataclasses import replace
import json
import logging
import os
import random
import time
from typing import Any, AsyncIterable

from dotenv import load_dotenv

# LiveKit and its plugins read their keys from the environment, not from
# our settings object: the same .env the API uses.
load_dotenv()

# The python.org build of Python on the Mac ships without root certificates;
# LiveKit's HTTP and WebSocket clients then fail TLS. certifi's bundle,
# set before aiohttp builds its default context.
import certifi  # noqa: E402

os.environ.setdefault("SSL_CERT_FILE", certifi.where())

from livekit import api, rtc  # noqa: E402
from livekit.agents import (
    stt,
    tts,
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobProcess,
    ModelSettings,
    cli,
    inference,
    llm,
    room_io,
)
from livekit.agents.inference import stt as inference_stt
from livekit.agents.types import FlushSentinel
from livekit.agents import vad as vad_base
from livekit.agents.vad import VADEventType
from livekit.plugins import noise_cancellation, silero

from app import db
from app.channels.phone.brain import FLUSH, Brain, spoken_form
from app.channels.voice.llm import SIGN_OFF, STILL_THERE
from app.config import settings
from app.core.deps import Dependencies
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel
from app.repos import (
    BusinessRepo,
    CallRepo,
    ContactRepo,
    ConversationRepo,
    InternalBooking,
    KnowledgeBaseRepo,
    RetrievalRepo,
)
from app.voice.line import Line, line_for

logger = logging.getLogger("receptio.phone")

#: How often the model is warmed during a call; see `keep_warm` in the Vapi
#: router: a request more than ~6s after the last one waited 0.8s longer.
KEEP_WARM_EVERY = 3.0
#: Silence: she asks after 8s, signs off after the next quiet spell, and the
#: third ends the call (~30s in all, as on the Vapi line).
AWAY_AFTER = 8.0


class _Orchestrated(llm.LLM):
    """Stands where LiveKit expects a model. Never called: `llm_node` answers."""

    @property
    def model(self) -> str:
        return settings.voice_model

    @property
    def provider(self) -> str:
        return "receptio"

    def chat(self, **kwargs: Any) -> llm.LLMStream:  # pragma: no cover
        raise NotImplementedError("the receptionist answers in ReceptioAgent.llm_node")


def _messages(chat_ctx: llm.ChatContext) -> list[dict[str, Any]]:
    """LiveKit's chat context in the shape the Vapi-line rules read."""
    out = []
    for item in chat_ctx.items:
        if getattr(item, "type", None) != "message" or item.role not in ("user", "assistant"):
            continue
        text = (item.text_content or "").strip()
        if text:
            out.append({"role": item.role, "content": text})
    return out


#: The longest silence left inside what she says, and before her first word.
#: His third call (12 Oct): "face pauză foarte mare între propoziții, mai ales
#: la început" — the recording had 1.2s, 0.5s and 0.8s between the greeting's
#: sentences; the voice itself leaves ~1s at each full stop.
MAX_PAUSE = 0.3
LEAD_SILENCE = 0.05
SILENT_RMS = 120


def _level(frame: rtc.AudioFrame) -> float:
    """RMS of a frame, with numpy: this runs on every 10 ms of the caller's audio."""
    import numpy as np

    a = np.frombuffer(frame.data, dtype=np.int16)
    return float(np.sqrt(np.mean(a.astype(np.float32) ** 2))) if a.size else 0.0


def _rms(frame: rtc.AudioFrame) -> float:
    data = frame.data
    n = len(data)
    return (sum(x * x for x in data) / n) ** 0.5 if n else 0.0


class ReceptioAgent(Agent):
    def __init__(self, brain: Brain) -> None:
        super().__init__(instructions="Recepționer. Răspunsurile vin din orchestrator.")
        self.brain = brain
        #: The caller's audio of the last few seconds, for the name re-hearing.
        self.heard_audio: deque[tuple[float, rtc.AudioFrame]] = deque()
        #: When she last stopped speaking, and when the caller last started.
        self.listening_since: float | None = None
        self.caller_started: float | None = None
        #: End of the last re-heard piece: a name said in two goes is heard in two pieces.
        self.segment_since: float | None = None
        #: Loudness of the caller's audio (RMS per frame), and of the caller's
        #: own speech as learnt from accepted turns.
        self.levels: deque[tuple[float, float]] = deque()
        self.caller_level: float | None = None
        #: (from, to, RMS) in seconds of audio given to the transcriber.
        self.word_levels: deque[tuple[float, float, float]] = deque()
        self.audio_pos = 0.0
        #: The loudest voice heard lately, while `caller_level` is still unknown.
        self.peak = 0.0

    def stt_node(self, audio: AsyncIterable[rtc.AudioFrame], model_settings: ModelSettings):
        """Deepgram's events, with an answer to "what name?" heard again by ElevenLabs Scribe.

        14 Oct, his call: Deepgram wrote "Alexandru Ciobanu" as "Alexandru,
        săptămâni", then "Săptămâna", and the booking went in under that. On
        Romanian names over a phone line it got 6 of 16 right, Scribe 14
        (Cartesia's Whisper 12). Done here, on the transcript itself, so the
        turn, the early reply and the booking all start from the right name;
        while a name is awaited Deepgram's interim text is held back, so the
        turn waits for the re-heard final (~0.7s more, on that turn only).
        """

        async def keep(frames: AsyncIterable[rtc.AudioFrame]) -> AsyncIterable[rtc.AudioFrame]:
            async for frame in frames:
                now = time.monotonic()
                self.heard_audio.append((now, frame))
                level = _level(frame)
                self.levels.append((now, level))
                self.peak = max(level, self.peak * 0.5 ** (frame.samples_per_channel / frame.sample_rate / PEAK_HALF_LIFE))
                # The same loudness on the transcriber's own clock (seconds of
                # audio it was given), where its word timings live.
                duration = frame.samples_per_channel / frame.sample_rate
                self.word_levels.append((self.audio_pos, self.audio_pos + duration, level))
                self.audio_pos += duration
                while self.word_levels and self.audio_pos - self.word_levels[0][0] > NAME_AUDIO_KEEP:
                    self.word_levels.popleft()
                while now - self.heard_audio[0][0] > NAME_AUDIO_KEEP:
                    self.heard_audio.popleft()
                while now - self.levels[0][0] > NAME_AUDIO_KEEP:
                    self.levels.popleft()
                yield frame

        async def events():
            async for ev in Agent.default.stt_node(self, keep(audio), model_settings):
                if isinstance(ev, stt.SpeechEvent) and ev.alternatives:
                    # Sounds written down as words ("Ă, ă-", "Eee?", "Hă?") are
                    # not words: they neither stop her nor make a turn.
                    said = without_fillers(ev.alternatives[0].text)
                    if not said:
                        continue
                    # A voice much quieter than the caller's is someone near
                    # them, not the caller: it neither stops her nor makes a turn.
                    said = self._callers_words(ev, said)
                    if not said or not self._loud_enough(ev, said):
                        continue
                    if said != ev.alternatives[0].text:
                        ev = replace(ev, alternatives=[replace(ev.alternatives[0], text=said), *ev.alternatives[1:]])
                if isinstance(ev, stt.SpeechEvent) and settings.phone_stt != "elevenlabs" and settings.elevenlabs_api_key and self._awaiting_name():
                    if ev.type in (stt.SpeechEventType.INTERIM_TRANSCRIPT, stt.SpeechEventType.PREFLIGHT_TRANSCRIPT):
                        continue
                    if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT and ev.alternatives and ev.alternatives[0].text.strip():
                        ev = await self._reheard(ev)
                yield ev

        return events()

    def gated(self, frame: rtc.AudioFrame) -> rtc.AudioFrame:
        """The frame as the VAD should get it: silence if it is a voice much quieter than the caller.

        The caller is the voice nearest the phone, the loudest one. Once a
        turn has taught us their level, that is the measure; before it, the
        loudest voice of the last seconds (its frames peak ~1.7x above the
        level `_loud_enough` learns).
        """
        ref = self.caller_level or 0.6 * self.peak
        if GATE * ref < GATE_FLOOR or _level(frame) >= GATE * ref:
            return frame
        return rtc.AudioFrame(bytes(frame.data.nbytes), frame.sample_rate, frame.num_channels, frame.samples_per_channel)

    def _callers_words(self, ev: stt.SpeechEvent, said: str) -> str:
        """The final text without the words said much quieter than the caller.

        A voice near the caller can land in the same transcript as the
        caller's own question ("…ai luat pâinea? Bine, vin imediat. Aveți loc
        liber mâine?"). Deepgram times every word; each word's loudness is
        measured on the audio it covers.
        """
        words = ev.alternatives[0].words or []
        if ev.type != stt.SpeechEventType.FINAL_TRANSCRIPT or not self.caller_level or not words:
            return said
        quiet = []
        for w in words:
            start, end = getattr(w, "start_time", None), getattr(w, "end_time", None)
            if not isinstance(start, (int, float)) or not isinstance(end, (int, float)) or end <= start:
                return said
            covered = sorted(v for a, b, v in self.word_levels if b > start and a < end)
            if not covered:
                return said
            level = covered[int(len(covered) * 0.9) - 1 if len(covered) > 1 else 0]
            quiet.append(level < QUIET_VOICE * self.caller_level)
        drop = quiet_phrases(quiet)
        kept = [str(w) for w, d in zip(words, drop) if not d]
        dropped = [str(w) for w, d in zip(words, drop) if d]
        if not dropped:
            return said
        logger.info("quiet words dropped: %r kept %r", " ".join(dropped), " ".join(kept))
        return without_fillers(" ".join(kept))

    def _loud_enough(self, ev: stt.SpeechEvent, said: str) -> bool:
        """Whether this transcript came from the caller, judged by loudness.

        14 Oct, his calls: his mother speaking near the phone cut her off; a
        sim with a voice 12 dB under the caller's reproduced it (she stopped
        mid-sentence and answered "Înțeleg…" to "ai luat pâinea?"). LiveKit's
        background-voice cancellation (Krisp BVC) was on and let it through.
        The caller speaks into the phone; people around reach it much
        quieter. The caller's level is learnt from the turns accepted so far.
        """
        now = time.monotonic()
        since = self.caller_started if self.caller_started and now - self.caller_started < 8 else now - 1.5
        window = sorted(v for t, v in self.levels if t >= since - 0.1)
        if not window:
            return True
        level = window[int(len(window) * 0.9) - 1 if len(window) > 1 else 0]
        if self.caller_level and level < QUIET_VOICE * self.caller_level:
            logger.info("quiet voice ignored: %r level %.0f, caller %.0f", said, level, self.caller_level)
            return False
        if ev.type == stt.SpeechEventType.FINAL_TRANSCRIPT:
            self.caller_level = level if not self.caller_level else 0.7 * self.caller_level + 0.3 * level
        return True

    def _awaiting_name(self) -> bool:
        """She has just asked for a name, or offered hours: the answer must be heard exactly.

        14 Oct, his call: "la 12 și jumătate" came back from Deepgram as "la
        12 minute" and 12:00 was booked. Times get the same re-hearing as names.
        """
        return wants_exact_answer(_last_assistant_said(self.chat_ctx))

    def _answer_frames(self) -> list[rtc.AudioFrame]:
        # From when she stopped (or the caller started over her, if earlier),
        # but after a piece already re-heard on this turn.
        began = [t for t in (self.listening_since, self.caller_started) if t]
        since = min(began) if began else time.monotonic() - NAME_AUDIO_KEEP
        if self.segment_since:
            since = max(since, self.segment_since)
        return [f for t, f in self.heard_audio if t >= since - 0.3]

    async def _reheard(self, ev: stt.SpeechEvent) -> stt.SpeechEvent:
        frames = self._answer_frames()
        self.segment_since = t0 = time.monotonic()
        heard = await _scribe(frames)
        alt = ev.alternatives[0]
        logger.info("name re-heard in %.2fs: deepgram=%r scribe=%r", time.monotonic() - t0, alt.text, heard)
        if not heard or not plausible_rehearing(alt.text, heard):
            return ev
        return replace(ev, alternatives=[replace(alt, text=heard), *ev.alternatives[1:]])

    async def tts_node(self, text: AsyncIterable[str], model_settings: ModelSettings) -> AsyncIterable[rtc.AudioFrame]:
        silent = 0.0
        started = False
        if settings.phone_tts == "cartesia":
            # Only the voice gets the marked sounds; the call's history, the
            # model and the transcript keep the plain words.
            text = _with_phonemes(text)
        async for frame in Agent.default.tts_node(self, text, model_settings):
            duration = frame.samples_per_channel / frame.sample_rate
            if _rms(frame) < SILENT_RMS:
                silent += duration
                if silent > (MAX_PAUSE if started else LEAD_SILENCE):
                    continue
            else:
                started, silent = True, 0.0
            yield frame

    async def llm_node(
        self, chat_ctx: llm.ChatContext, tools: list[llm.Tool], model_settings: ModelSettings
    ) -> AsyncIterable[str | FlushSentinel]:
        async for piece in self.brain.reply(_messages(chat_ctx)):
            yield FlushSentinel() if piece is FLUSH else piece


#: A hesitation or a noise written down as a word: "ă", "ăăă", "eee", "hă",
#: "hmm", "mmm", "aaa", "ooo". 14 Oct, his call with his mother making noises
#: on purpose: Scribe wrote "Ă, ă-", "Eee?", "Hă?", each one cut her off or
#: opened a turn of its own (Deepgram's filler_words=False dropped these).
_FILLER = re.compile(r"^(?:ă+|â+|î+|e{2,}h?|a{2,}h?|o{2,}|u{2,}|[aăeu]h+|h+[ăaeâm]*|h?m{2,}|hm+|ăhm*|uhm*)$", re.IGNORECASE)


def without_fillers(text: str) -> str:
    """The text without hesitations and noises; "" if nothing else was said."""
    kept = [w for w in text.split() if not _FILLER.match(re.sub(r"[^\w]", "", w) or "ă")]
    out = " ".join(kept).strip(" ,-–")
    return out if re.search(r"\w", out) else ""


#: Seconds of the caller's audio kept for the name re-hearing.
NAME_AUDIO_KEEP = 12.0
#: She has just asked for the caller's name ("Pe ce nume…?", "numele complet?").
ASKS_NAME = re.compile(r"\bnume(le)?\b[^.!?]*\?", re.IGNORECASE)
#: A transcript whose speech is under this share of the caller's own level
#: is someone near the caller (~7 dB quieter or more).
QUIET_VOICE = 0.45
#: Inside a transcript, only this many quiet words in a row are someone else.
QUIET_RUN = 3
#: To the VAD (not the transcriber), a frame under this share of the caller's
#: level is silence. 23 Oct, his demo on speakerphone with people talking
#: around: the VAD heard their voices without a break, his turn never ended
#: and she said nothing for 18 s.
GATE = 0.35
#: Under this the whole line is quiet: nothing to tell apart, nothing gated.
GATE_FLOOR = 250.0
#: How fast the loudest voice heard is forgotten, before a turn has taught
#: us the caller's own level (half-life, seconds).
PEAK_HALF_LIFE = 8.0
#: The longest a turn waits for a re-hearing.
SCRIBE_WAIT = 1.8

#: She offered hours or asked for one ("la douăsprezece sau la douăsprezece și jumătate", "La ce oră?").
OFFERS_TIME = re.compile(
    r"\b(oră|ora|ore|jumătate|nouă|zece|unsprezece|douăsprezece|treisprezece|paisprezece|"
    r"cincisprezece|șaisprezece|șaptesprezece|optsprezece)\b|\b\d{1,2}:\d{2}\b",
    re.IGNORECASE,
)
#: …but not "Pe numele Alexandru Ciobanu, da?": a yes is expected there.
CONFIRMS_NAME = re.compile(r"pe numele [^?]*, da\?", re.IGNORECASE)
#: "Care vă convine?" after hours offered in the sentence before.
PICK_ONE = re.compile(r"\b(vă convine|preferați)\b", re.IGNORECASE)
#: …nor after a booking done or "anything else?": a new question comes next.
DONE_ASKING = re.compile(
    r"\b(v-am programat|v-am mutat|am mutat|am anulat)\b|\b(mai aveți|mai doriți|vă mai pot)\b[^.!?]*\?\s*$",
    re.IGNORECASE,
)


def wants_exact_answer(asked: str | None) -> bool:
    """Whether her last line asked for a name or offered hours (see `_awaiting_name`)."""
    if not asked or not asked.rstrip().endswith("?"):
        return False
    # 16 Oct, his call: "Gata, v-am programat… la zece… Mai aveți alte
    # întrebări?" counted as offering an hour; his next question waited
    # 0.8s for a re-hearing it did not need.
    if DONE_ASKING.search(asked):
        return False
    if ASKS_NAME.search(asked) and not CONFIRMS_NAME.search(asked):
        return True
    # Only the question itself: on 16 Oct "nouă", "zece" and "ore" in the
    # hours or the prices before "Doriți o programare?" had every answer
    # re-heard, ~1s each.
    question = re.split(r"(?<=[.!])\s+", asked.strip())[-1]
    return bool(OFFERS_TIME.search(question) or PICK_ONE.search(question))


def plausible_rehearing(deepgram: str, scribe: str) -> bool:
    """Whether Scribe's text can stand in for Deepgram's.

    16 Oct sim: on a "Mulțumesc!" Scribe wrote "Bună ziua! Cum te simți
    astăzi? Mulțumesc, mă simt bine." Its fixes are a word or two more
    ("Alexandru ciobană." -> "Alexandru Ciobanu", "Laura, deci dacă aveți
    liber?" -> "Ăăă, la ora zece dacă aveți liber"), never a new sentence.
    """
    return len(scribe.split()) <= 2 * len(deepgram.split()) + 3


def quiet_phrases(quiet: list[bool]) -> list[bool]:
    """Which words to take out: runs of at least QUIET_RUN quiet words.

    16 Oct, his call: "și" and "consultația?" of his own "Cât costă și cât
    durează consultația?" came out quiet (a word in passing, the end of the
    sentence trailing off) and were taken out. Someone nearby says a phrase
    ("ai luat pâinea?").
    """
    drop = [False] * len(quiet)
    i = 0
    while i < len(quiet):
        j = i
        while j < len(quiet) and quiet[j]:
            j += 1
        if j - i >= QUIET_RUN:
            drop[i:j] = [True] * (j - i)
        i = max(j, i + 1)
    return drop


def _last_assistant_said(chat_ctx: llm.ChatContext) -> str | None:
    for item in reversed(chat_ctx.items):
        if getattr(item, "type", None) == "message" and item.role == "assistant" and item.text_content:
            return item.text_content
    return None


async def _scribe(frames: list[rtc.AudioFrame]) -> str | None:
    """ElevenLabs Scribe on these frames; None if it fails or takes too long."""
    if not frames:
        return None
    import io
    import wave

    import aiohttp

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(frames[0].num_channels)
        w.setsampwidth(2)
        w.setframerate(frames[0].sample_rate)
        for f in frames:
            w.writeframes(f.data.tobytes())
    form = aiohttp.FormData()
    form.add_field("file", buf.getvalue(), filename="name.wav", content_type="audio/wav")
    form.add_field("model_id", "scribe_v1")
    form.add_field("language_code", "ron")
    form.add_field("tag_audio_events", "false")
    try:
        # Usually 0.6-1.2s. On 16 Oct one took 3s and the turn waited for all
        # of it; past this, Deepgram's words are kept.
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=SCRIBE_WAIT)) as http:
            async with http.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": settings.elevenlabs_api_key},
                data=form,
            ) as r:
                if r.status != 200:
                    logger.warning("scribe: %s %s", r.status, (await r.text())[:200])
                    return None
                text = ((await r.json()).get("text") or "").strip()
                return text or None
    except Exception:
        logger.warning("scribe failed", exc_info=True)
        return None


async def _with_phonemes(text: AsyncIterable[str]) -> AsyncIterable[str]:
    async for piece in text:
        yield spoken_form(piece, {}, phonemes=True) if isinstance(piece, str) else piece


def _stt(line: Line, vad):
    if settings.phone_stt == "soniox" and settings.soniox_api_key:
        from livekit.plugins import soniox

        return soniox.STT(
            api_key=settings.soniox_api_key,
            # EU endpoint: needs a key from an EU-region Soniox project.
            base_url="wss://stt-rt.eu.soniox.com/transcribe-websocket",
            params=soniox.STTOptions(
                model="stt-rt-v5",
                language_hints=["ro"],
                language_hints_strict=True,
                enable_language_identification=False,
                sample_rate=16000,
                context=soniox.ContextObject(
                    general=[soniox.ContextGeneralItem(key=k, value=v) for k, v in line.context.items()],
                    terms=line.vocabulary,
                ),
                # The Vapi line's settings, reached after real calls: the
                # low-latency profile, and low sensitivity so a caller who
                # stammers is not answered mid-sentence. Breaths and
                # unfinished sentences are held on our side (brain.py).
                endpoint_latency_adjustment_level=2,
                endpoint_sensitivity=0.0,
                max_endpoint_delay_ms=1500,
            ),
        )
    if settings.phone_stt == "xai":
        # 12 Oct, all the transcribers LiveKit offers on his fifth call's own
        # recording: xAI heard every sentence and "Alexandru Ciobanu" every
        # time ("N-a zis Alexandru Giovan, a zis Alexandru Ciobanu"); Deepgram
        # garbled the name, Speechmatics was right but 1-1.3s slow and missed
        # a bare "Da.", AssemblyAI garbled the sentences. Final text ~0.7s
        # after the caller stops; finalized on our VAD's end of speech too.
        inference_stt._resolve_vad_for_model = lambda model, v: v
        return inference.STT(model="xai/stt-1", language="ro", vad=vad)
    if settings.phone_stt == "speechmatics":
        # His fifth call, both transcribers on his own recording: Speechmatics
        # heard "Alexandru Ciobanu" every time and his first sentence word for
        # word; Deepgram wrote "Ciovan", "Jovan", "cioba nu" and "mă doare
        # forță tare, Măsea, și vreme liber". Finalized on our VAD's end of
        # speech (LiveKit supports that for Speechmatics), with the clinic's
        # services and staff as vocabulary.
        return inference.STT(
            model="speechmatics/enhanced",
            language="ro",
            extra_kwargs={
                "max_delay": 0.7,
                "max_delay_mode": "flexible",
                "additional_vocab": [{"content": w} for w in line.vocabulary[:100]],
            },
            vad=vad,
        )
    # Deepgram Nova-3 through LiveKit's own credit, while Soniox has no funds
    # (12 Oct). Measured on our four recorded questions: its interim text is
    # complete by the time the caller stops (+0.06s), and LiveKit ends the turn
    # on that interim text; its final text came 1.7s later, Speechmatics' at
    # 0.8–1.2s. Both heard all four right ("după la amiază" aside).
    #
    # Finalized on our own VAD's end of speech, not on Deepgram's silence: on
    # his first real call (12 Oct) "La 11." came back only when he hung up,
    # 10s later, with no interim text either. The line's background noise
    # never read as silence to Deepgram; the "session.finalize" LiveKit sends
    # at the end of a stream returned it in 30 ms. LiveKit only allows this
    # for Speechmatics; the gateway honours it for Deepgram too.
    if settings.phone_stt == "elevenlabs" and settings.elevenlabs_api_key:
        # 14 Oct: Deepgram heard "12 și jumătate" as "12 minute", "costă" as
        # "cozi", "treisprezece" as "ce expresie" and names wrong (6 of 16);
        # ElevenLabs Scribe got 14 of 16 names. Its realtime model, finalized
        # on our VAD like Deepgram (a flush is its "commit").
        from livekit.plugins import elevenlabs

        class OwnScribe(elevenlabs.STT):
            def stream(self, **kwargs):
                return _finalize_on_vad(super().stream(**kwargs), vad)

        return OwnScribe(
            api_key=settings.elevenlabs_api_key,
            model="scribe_v2_realtime",
            language_code="ro",
            keyterms=_keyterms(line),
        )
    if settings.deepgram_api_key:
        # The same model and settings on our own Deepgram account: LiveKit's
        # inference credit ran out on 13 Oct and every transcription got 429.
        from livekit.plugins import deepgram

        class OwnDeepgram(deepgram.STT):
            def stream(self, **kwargs):
                return _finalize_on_vad(super().stream(**kwargs), vad)

        return OwnDeepgram(
            api_key=settings.deepgram_api_key,
            model="nova-3",
            language="ro",
            interim_results=True,
            endpointing_ms=25,
            filler_words=False,
            # The clinic's own words: on 14 Oct "un detartraj săptămâna asta"
            # came back "la unde tear tragi subțuna asta".
            keyterm=_keyterms(line),
        )
    inference_stt._resolve_vad_for_model = lambda model, v: v
    return inference.STT(
        model="deepgram/nova-3",
        language="ro",
        # No "hm"/"ăă" written down as words: they would count towards the
        # two words that may interrupt her.
        extra_kwargs={"endpointing": 25, "interim_results": True, "filler_words": False},
        vad=vad,
    )


def _keyterms(line: Line) -> list[str]:
    """The words Deepgram should expect: services, doctors' surnames, booking words."""
    # Only the clinic's own words. Everyday words pull everything towards
    # them: with "săptămâna asta" in the list, "Ciobanu" came back
    # "săptămâni" and "Săptămâna" (14 Oct, his call).
    terms = [w.replace("Dr. ", "") for w in line.vocabulary if w.lower() not in ("programare", "reprogramare", "anulare")]
    seen, out = set(), []
    for t in terms:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:50]


def _finalize_on_vad(stream, vad):
    """Ask Deepgram for its final text the moment our VAD hears the caller stop.

    What LiveKit's gateway did for us (see above), done on our side for a
    direct Deepgram stream: its `flush()` sends Deepgram's "Finalize".
    """
    heard = vad.stream()
    push_frame, aclose = stream.push_frame, stream.aclose

    def push(frame) -> None:
        push_frame(frame)
        heard.push_frame(frame)

    async def watch() -> None:
        async for ev in heard:
            if ev.type == VADEventType.END_OF_SPEECH:
                stream.flush()

    task = asyncio.create_task(watch())

    async def close() -> None:
        task.cancel()
        await heard.aclose()
        await aclose()

    stream.push_frame, stream.aclose = push, close
    return stream


def _elevenlabs_ready() -> bool:
    """Whether his ElevenLabs voice can be used through the API right now.

    12 Oct: the account is on the free plan, and ElevenLabs answers 402
    "Free users cannot use library voices via the API" for his voice. Tried
    once per process (a two-letter line); the moment the account has credit,
    the next call speaks with his voice, with nobody switching anything.
    """
    global _EL_READY
    if _EL_READY is None:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{settings.voice_id}?output_format=pcm_16000",
            data=json.dumps({"text": "Da.", "model_id": "eleven_multilingual_v2"}).encode(),
            headers={"xi-api-key": settings.elevenlabs_api_key, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                _EL_READY = r.status == 200
        except urllib.error.HTTPError as e:
            logger.warning("ElevenLabs voice not usable (%s): using Cartesia", e.code)
            _EL_READY = False
        except Exception:
            logger.warning("ElevenLabs check failed: using Cartesia", exc_info=True)
            _EL_READY = False
    return _EL_READY


_EL_READY: bool | None = None


def _cartesia_ready() -> bool:
    """Whether our own Cartesia account still has credit.

    16 Oct, his call: the free plan's credit was spent ("Model credits limit
    reached", 402). Every sentence went to Cartesia first, failed, then to
    the gateway; the greeting came ~0.75s late. Tried once per process (a
    two-letter line), so the account is used again by itself once its
    credit renews.
    """
    global _CARTESIA_READY
    if _CARTESIA_READY is None:
        import urllib.error
        import urllib.request

        req = urllib.request.Request(
            "https://api.cartesia.ai/tts/bytes",
            data=json.dumps({
                "model_id": "sonic-3",
                "transcript": "Da.",
                "voice": {"mode": "id", "id": settings.phone_voice},
                "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 16000},
                "language": "ro",
            }).encode(),
            headers={
                "X-API-Key": settings.cartesia_api_key,
                "Cartesia-Version": "2025-04-16",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                _CARTESIA_READY = r.status == 200
        except urllib.error.HTTPError as e:
            logger.warning("own Cartesia not usable (%s): the gateway speaks first", e.code)
            _CARTESIA_READY = False
        except Exception:
            logger.warning("own Cartesia check failed: the gateway speaks first", exc_info=True)
            _CARTESIA_READY = False
    return _CARTESIA_READY


_CARTESIA_READY: bool | None = None
#: "Alice", one of ElevenLabs' default voices (the free plan allows only
#: those); none is verified for Romanian.
FREE_PLAN_VOICE = "Xb7hH8MSUJpSbSDYk0k2"


def _tts():
    if settings.phone_tts == "elevenlabs" and settings.elevenlabs_api_key and _elevenlabs_ready():
        from livekit.plugins import elevenlabs

        return tts.FallbackAdapter([elevenlabs.TTS(
            api_key=settings.elevenlabs_api_key,
            voice_id=settings.voice_id,
            model="eleven_multilingual_v2",
            language="ro",
            voice_settings=elevenlabs.VoiceSettings(stability=0.5, similarity_boost=0.75, speed=1.05),
        ), inference.TTS(model="cartesia/sonic-3", voice=settings.phone_voice, language="ro")])
    if settings.phone_tts == "elevenlabs" and settings.elevenlabs_api_key:
        # 13 Oct: LiveKit's credit and our Cartesia account both spent, his
        # voice locked behind ElevenLabs' paid plan. One of ElevenLabs' own
        # voices works on the free plan: the line speaks until he pays, then
        # the check above picks his voice on the next call.
        return _free_voice()
    # The same voice through LiveKit's own credit; and behind whatever comes
    # first, as a fallback: on 13 Oct the free Cartesia account ran out
    # ("Model credits limit reached") in the middle of a call, the voice
    # pushed no audio and the session closed.
    gateway = inference.TTS(model="cartesia/sonic-3", voice=settings.phone_voice, language="ro")
    if settings.cartesia_api_key:
        # Our own Cartesia key: no gateway in between. One Cartesia context
        # per reply, so the first clause (brain.py) is not read as a
        # sentence of its own.
        from livekit.plugins import cartesia

        own = cartesia.TTS(
            api_key=settings.cartesia_api_key,
            model="sonic-3",
            voice=settings.phone_voice,
            language="ro",
            # A touch quicker: at 1.0 Andrada left ~1s between sentences.
            speed=1.05,
        )
        # Our own account first: the gateway spends LiveKit's inference
        # credit, which since 14 Oct is kept for the fast model. Once it is
        # spent, the gateway goes first.
        voices = [own, gateway] if _cartesia_ready() else [gateway, own]
        if settings.elevenlabs_api_key:
            # Last: another voice is better than silence if both run out.
            voices.append(_free_voice())
        return tts.FallbackAdapter(voices)
    return gateway


def _free_voice():
    from livekit.plugins import elevenlabs

    return elevenlabs.TTS(
        api_key=settings.elevenlabs_api_key,
        voice_id=FREE_PLAN_VOICE,
        model="eleven_multilingual_v2",
        language="ro",
        voice_settings=elevenlabs.VoiceSettings(stability=0.5, similarity_boost=0.75, speed=1.05),
    )


def e164(number: str | None) -> str | None:
    """"+12402518147" whatever LiveKit hands over.

    The first real call (12 Oct) came in with `sip.trunkPhoneNumber` =
    "12402518147", no plus; the lookup missed, the agent hung up, and the
    caller heard "the number is busy".
    """
    if not number:
        return None
    digits = "".join(ch for ch in number if ch.isdigit())
    return f"+{digits}" if digits else None


def _dialled(participant: rtc.RemoteParticipant, metadata: str) -> str | None:
    """The number the caller dialled; a test caller names it in the job metadata."""
    number = participant.attributes.get("sip.trunkPhoneNumber")
    if not number:
        try:
            number = (json.loads(metadata or "{}") or {}).get("number")
        except ValueError:
            number = None
    return e164(number)


#: Without Soniox's semantic endpointing the end of the caller's turn is a
#: silence: this long, plus `endpointing.min_delay`. 0.35 split his
#: sentences at every breath on real calls ("Mă doare foarte" | "tare…"). Unfinished sentences and
#: hesitations wait longer in brain.py, as on the Vapi line.
VAD_SILENCE = 0.45


#: Speech probability above which Silero calls it speech (default 0.5). On
#: his third real call (12 Oct) the line's hiss after his name kept Silero
#: "speaking" for 14s, so his turn never ended and she asked "Alo, mă
#: auziți?". Noise cancellation (below) cleans the line first; this is the
#: second guard.
VAD_ACTIVATION = 0.5


class GatedVAD(vad_base.VAD):
    """Silero, hearing only the voices about as loud as the caller (`ReceptioAgent.gated`)."""

    def __init__(self, inner: vad_base.VAD, agent: "ReceptioAgent") -> None:
        super().__init__(capabilities=inner.capabilities)
        self._inner, self._agent = inner, agent

    def stream(self) -> vad_base.VADStream:
        stream = self._inner.stream()
        push = stream.push_frame
        stream.push_frame = lambda frame: push(self._agent.gated(frame))
        return stream


def _vad():
    return silero.VAD.load(min_silence_duration=VAD_SILENCE, activation_threshold=VAD_ACTIVATION, min_speech_duration=0.1)


def prewarm(proc: JobProcess) -> None:
    if settings.phone_tts == "elevenlabs" and settings.elevenlabs_api_key:
        _elevenlabs_ready()
    if settings.phone_tts == "cartesia" and settings.cartesia_api_key:
        _cartesia_ready()
    proc.userdata["vad"] = _vad()
    # A second one, inside the transcriber: it finalizes on the end of speech.
    proc.userdata["stt_vad"] = _vad()


server = AgentServer(
    setup_fnc=prewarm,
    # A process kept ready: without it each call waited ~1.3s for one to start
    # (12 Oct, "no warmed process available"), while the phone rang.
    num_idle_processes=2,
    ws_url=settings.livekit_url or None,
    api_key=settings.livekit_api_key or None,
    api_secret=settings.livekit_api_secret or None,
)


@server.rtc_session(agent_name=settings.phone_agent_name)
async def answer(ctx: JobContext) -> None:
    t0 = time.monotonic()
    await asyncio.gather(ctx.connect(), db.connect())
    participant = await ctx.wait_for_participant()
    caller = e164(participant.attributes.get("sip.phoneNumber"))
    number = _dialled(participant, ctx.job.metadata)
    businesses = BusinessRepo()
    business = await businesses.by_own_voice_number(number) if number else None
    if business is None:
        logger.warning("phone: no business for number %r (room %s)", number, ctx.room.name)
        await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
        ctx.shutdown("number not configured")
        return

    business_id = str(business["id"])
    if settings.phone_engine == "realtime" and (settings.phone_realtime != "google" or settings.google_api_key):
        from app.channels.phone.realtime_agent import answer_realtime

        await answer_realtime(ctx, t0, business_id, caller)
        return
    conversations = ConversationRepo()
    kb = KnowledgeBaseRepo()
    orchestrator = Orchestrator(
        Dependencies(
            kb=kb,
            retrieval=RetrievalRepo(),
            conversations=conversations,
            contacts=ContactRepo(),
            booking=InternalBooking(),
        ),
        lean_model=settings.phone_lean_model or None,
    )
    line = await line_for(business_id, kb)
    call_id = f"lk:{ctx.room.name}"
    brain = Brain(orchestrator, business_id, call_id, caller, line.replacements)

    receptionist = ReceptioAgent(brain)
    session = AgentSession(
        stt=_stt(line, GatedVAD(ctx.proc.userdata["stt_vad"], receptionist)),
        tts=_tts(),
        vad=GatedVAD(ctx.proc.userdata["vad"], receptionist),
        llm=_Orchestrated(),
        turn_handling={
            # Soniox decides that the sentence is over (semantic endpointing),
            # as it did on the Vapi line; the margin on top is small because
            # unfinished sentences and hesitations wait in brain.py.
            "turn_detection": "stt" if settings.phone_stt == "soniox" and settings.soniox_api_key else "vad",
            "endpointing": {"min_delay": 0.2, "max_delay": 2.5},
            # She stops when the caller speaks over her, after a real word,
            # not a cough; a short "da" while she talks does not cut her off.
            # Plain VAD, and nothing near the edges of her turn is thrown away:
            # with the adaptive detector's default "backchannel boundary" (1s
            # at each end of her turn), a question asked as she finished was
            # dropped as an "aha" and never transcribed, twice in five
            # simulated calls (12 Oct). Callers do exactly that.
            "interruption": {
                "mode": "vad",
                "min_duration": 0.4,
                # Only words stop her, not sounds. 13 Oct: his mother coughed
                # and made noises on purpose, and each one cut the
                # receptionist off mid-sentence; she then stayed quiet until
                # the next turn. A cough, a sneeze or a room transcribes to no
                # words. One word, not two: at two, LiveKit threw away a "Da"
                # said as she finished "Pe numele …, da?" (13 Oct), and she
                # waited 8s for an answer he had given.
                "min_words": 1,
                "backchannel_boundary": None,
                "resume_false_interruption": True,
                # A sound that stopped her but brought no words: she picks
                # up again, quickly.
                "false_interruption_timeout": 1.0,
            },
            "preemptive_generation": {"enabled": True},
        },
        user_away_timeout=AWAY_AFTER,
    )

    hangup = asyncio.Event()
    away_count = 0
    stopped_at: float | None = None

    @session.on("user_state_changed")
    def _user_state(ev) -> None:
        nonlocal away_count, stopped_at
        if ev.new_state == "speaking":
            away_count = 0
            receptionist.caller_started = time.monotonic()
        elif ev.new_state == "listening" and ev.old_state == "speaking":
            stopped_at = time.monotonic()
        elif ev.new_state == "away":
            away_count += 1
            if away_count == 1:
                session.say(random.choice(STILL_THERE))
            elif away_count == 2:
                session.say(random.choice(SIGN_OFF))
            else:
                hangup.set()
                return
            session.reset_away_timer()

    @session.on("agent_state_changed")
    def _agent_state(ev) -> None:
        nonlocal stopped_at
        if ev.new_state == "speaking" and stopped_at is not None:
            logger.info("phone gap call=%s caller-stopped→she-speaks=%.2fs", call_id, time.monotonic() - stopped_at)
            stopped_at = None
        if ev.old_state == "speaking" and ev.new_state != "speaking":
            receptionist.listening_since = time.monotonic()
            receptionist.segment_since = None
        # Once her goodbye has been spoken through, not when it was cut off.
        if ev.old_state == "speaking" and ev.new_state == "listening" and brain.hangup_after:
            hangup.set()

    @session.on("user_input_transcribed")
    def _heard(ev) -> None:
        if ev.is_final:
            logger.info("phone heard call=%s %r", call_id, ev.transcript)

    @session.on("metrics_collected")
    def _metrics(ev) -> None:
        m = ev.metrics
        kind = type(m).__name__
        fields = {k: round(v, 3) for k, v in vars(m).items() if isinstance(v, float) and k in ("ttfb", "end_of_utterance_delay", "transcription_delay", "on_user_turn_completed_delay", "duration")}
        if fields:
            logger.info("phone metrics call=%s %s %s", call_id, kind, fields)

    async def record_call() -> None:
        lines = []
        for item in session.history.items:
            if getattr(item, "type", None) == "message" and item.role in ("user", "assistant") and item.text_content:
                who = "Recepționer" if item.role == "assistant" else "Client"
                lines.append(f"{who}: {item.text_content}")
        try:
            await CallRepo().record(
                business_id=business_id,
                vapi_call_id=call_id,
                from_number=caller,
                transcript="\n".join(lines) or None,
                summary=None,
                outcome="hangup-by-agent" if hangup.is_set() else "caller-hung-up",
                duration_s=int(time.monotonic() - t0) or None,
                recording_url=None,
            )
        except Exception:
            logger.exception("phone: could not record call %s", call_id)
        await db.disconnect()

    ctx.add_shutdown_callback(record_call)

    async def keep_warm() -> None:
        # Both prompts a turn may use: with the tools and without (brain.wants_lean).
        while True:
            await asyncio.gather(
                orchestrator.warm(business_id, Channel.VOICE),
                orchestrator.warm(business_id, Channel.VOICE, lean=True),
            )
            await asyncio.sleep(KEEP_WARM_EVERY)

    warm = asyncio.create_task(keep_warm())
    ctx.add_shutdown_callback(lambda: _cancel(warm))

    await session.start(
        agent=receptionist,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(
                sample_rate=16000,
                frame_size_ms=20,
                # The caller's line noise, taken out before the VAD and the
                # transcriber hear it. Not BVC by default: it took a caller on
                # speakerphone for a background voice (see `phone_noise`).
                noise_cancellation=noise_cancellation.BVCTelephony() if settings.phone_noise == "bvc" else noise_cancellation.NC(),
            ),
            close_on_disconnect=True,
        ),
    )
    await brain.record_greeting(line.greeting)
    logger.info("phone: answering call=%s business=%s caller=%s ready in %.2fs", call_id, line.name, caller, time.monotonic() - t0)
    session.say(brain._say(line.greeting), allow_interruptions=False)

    await hangup.wait()
    await asyncio.sleep(0.4)  # the last syllable leaves the line
    logger.info("phone: hanging up call=%s", call_id)
    try:
        await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
    except Exception:
        logger.exception("phone: delete_room failed for %s", ctx.room.name)
    ctx.shutdown("call ended")


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()


if __name__ == "__main__":
    cli.run_app(server)
