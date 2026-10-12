"""A call answered by a model that hears and speaks itself (Gemini Live).

The other engine (brain.py) chains a transcriber, Claude and a voice; on his
real calls (12 Oct) each answer still came 3–4s after he stopped, Claude's
first sentence alone taking 1.1–1.5s. Here one model does the listening, the
deciding when he has finished, the answering and the speaking. What it knows
and how it books are still ours: the prompt and the tools come from
`app/voice/realtime.py`, which reads the same Knowledge Base and runs the same
`ToolDispatcher` as WhatsApp and the website.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

from google.genai import types
from livekit import api
from livekit.agents import NOT_GIVEN, Agent, AgentSession, JobContext, function_tool, inference, room_io
from livekit.plugins import google

from app.channels.voice.llm import SIGN_OFF, STILL_THERE
from app.config import settings
from app.core.deps import Dependencies
from app.models.conversation import Channel, ChannelContext
from app.repos import CallRepo, ContactRepo, ConversationRepo, InternalBooking, KnowledgeBaseRepo, RetrievalRepo
from app.voice.realtime import realtime_line

logger = logging.getLogger("receptio.phone")

#: Silence: she asks after 8s, signs off after the next quiet spell, the third
#: ends the call — as on the Vapi line.
AWAY_AFTER = 8.0
#: How much quiet ends the caller's turn, on Gemini's own detector. Vapi
#: waited 0.4s on top of Soniox; the pipeline 0.35s of VAD silence.
SILENCE_MS = int(__import__("os").environ.get("PHONE_SILENCE_MS", "400"))


def _model():
    if settings.phone_realtime == "google":
        return google.realtime.RealtimeModel(
            model=settings.phone_gemini_model,
            api_key=settings.google_api_key,
            voice=settings.phone_gemini_voice,
            temperature=0.6,
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                    silence_duration_ms=SILENCE_MS,
                    prefix_padding_ms=100,
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )
    # OpenAI's or xAI's realtime model through LiveKit's own gateway and credit.
    from openai.types.realtime import AudioTranscription
    from openai.types.realtime.realtime_audio_input_turn_detection import ServerVad

    is_openai = settings.phone_realtime.startswith("openai/")
    from livekit.agents.inference.realtime import RealtimeModel

    return RealtimeModel(
        model=settings.phone_realtime,
        voice=settings.phone_realtime_voice if is_openai else "eve",
        # A plain silence detector: OpenAI's "semantic" one is trained on
        # English turns. The phone line's noise is why the threshold is up.
        turn_detection=ServerVad(type="server_vad", threshold=0.6, prefix_padding_ms=200, silence_duration_ms=SILENCE_MS, create_response=True, interrupt_response=True)
        if is_openai
        else NOT_GIVEN,
        input_audio_transcription=AudioTranscription(model="gpt-4o-mini-transcribe", language="ro") if is_openai else NOT_GIVEN,
    )


def _tool(schema: dict[str, Any], run, call_id: str):
    name = schema["name"]

    async def handler(raw_arguments: dict[str, object]) -> str:
        started = time.monotonic()
        out = await run(name, dict(raw_arguments))
        logger.info("phone tool call=%s %s %s took %.2fs", call_id, name, dict(raw_arguments), time.monotonic() - started)
        return out

    return function_tool(handler, raw_schema=schema)


async def answer_realtime(ctx: JobContext, t0: float, business_id: str, caller: str | None) -> None:
    conversations = ConversationRepo()
    deps = Dependencies(
        kb=KnowledgeBaseRepo(),
        retrieval=RetrievalRepo(),
        conversations=conversations,
        contacts=ContactRepo(),
        booking=InternalBooking(),
    )
    call_id = f"lk:{ctx.room.name}"
    line = await realtime_line(deps, business_id, call_id, caller)
    store_ctx = ChannelContext(business_id=business_id, channel=Channel.VOICE, conversation_key=call_id, contact_phone=caller)

    model = _model()
    session = AgentSession(llm=model, user_away_timeout=AWAY_AFTER)
    agent = Agent(instructions=line.instructions, tools=[_tool(s, line.run, call_id) for s in line.tools])

    hangup = asyncio.Event()
    goodbye_said = False
    away_count = 0
    stopped_at: float | None = None

    @session.on("user_state_changed")
    def _user_state(ev) -> None:
        nonlocal away_count, stopped_at
        if ev.new_state == "speaking":
            away_count = 0
        elif ev.new_state == "listening" and ev.old_state == "speaking":
            stopped_at = time.monotonic()
        elif ev.new_state == "away":
            away_count += 1
            if away_count == 1:
                session.generate_reply(instructions=f"Întreabă scurt, exact așa: „{random.choice(STILL_THERE)}”")
            elif away_count == 2:
                session.generate_reply(instructions=f"Spune scurt, exact așa: „{random.choice(SIGN_OFF)}”")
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
        if ev.old_state == "speaking" and ev.new_state == "listening" and goodbye_said:
            hangup.set()

    @session.on("conversation_item_added")
    def _item(ev) -> None:
        nonlocal goodbye_said
        item = ev.item
        if getattr(item, "type", None) != "message" or item.role not in ("user", "assistant"):
            return
        text = (item.text_content or "").strip()
        if not text:
            return
        logger.info("phone %s call=%s %r", "heard" if item.role == "user" else "said", call_id, text)
        if item.role == "assistant" and "la revedere" in text.lower() and not getattr(item, "interrupted", False):
            goodbye_said = True
        content: Any = text if item.role == "user" else [{"type": "text", "text": text}]
        asyncio.ensure_future(conversations.append(store_ctx, role=item.role, content=content, text=text if item.role == "assistant" else None))

    async def record_call() -> None:
        lines = []
        for item in session.history.items:
            if getattr(item, "type", None) == "message" and item.role in ("user", "assistant") and item.text_content:
                lines.append(f"{'Recepționer' if item.role == 'assistant' else 'Client'}: {item.text_content}")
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

    ctx.add_shutdown_callback(record_call)

    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            audio_input=room_io.AudioInputOptions(sample_rate=16000, frame_size_ms=20),
            close_on_disconnect=True,
        ),
    )
    logger.info("phone: answering (realtime %s) call=%s caller=%s ready in %.2fs",
                settings.phone_realtime, call_id, caller, time.monotonic() - t0)
    session.generate_reply(
        instructions=f"Spune acum salutul de deschidere, exact: „{line.greeting}”",
        allow_interruptions=False,
    )

    await hangup.wait()
    await asyncio.sleep(0.4)
    logger.info("phone: hanging up call=%s", call_id)
    try:
        await ctx.api.room.delete_room(api.DeleteRoomRequest(room=ctx.room.name))
    except Exception:
        logger.exception("phone: delete_room failed for %s", ctx.room.name)
    ctx.shutdown("call ended")
