"""The text channels on our own model, and Claude whenever it does not answer.

27 Oct: qwen3.8:27b on the RTX 3090 at his place, behind a tunnel, passed
the DentPlus scenarios. The PC can be off, the home internet down: then the
customer must still get Claude's answer, not an apology.
"""

from __future__ import annotations

import pytest

from app.config import settings
from app.core import orchestrator as orch
from app.core.deps import Dependencies
from app.models.conversation import Channel, ChannelContext
from app.models.kb import KnowledgeBase

LOCAL_URL = "https://llm.test"


class _Block:
    def __init__(self, type: str, **kw) -> None:
        self.type = type
        self.__dict__.update(kw)


class _Response:
    def __init__(self, content, stop_reason) -> None:
        self.content = content
        self.stop_reason = stop_reason
        self.usage = None


class _Store:
    async def append(self, ctx, role, content, text=None):
        pass

    async def history(self, ctx):
        return []


class _KB:
    async def get(self, business_id):
        return KnowledgeBase(business_id=business_id, name="Clinica Test")


class _Booking:
    async def cancel(self, *a, **k):
        from app.booking.base import BookingResult

        return BookingResult(ok=True, appointment_id="a1")


class _Contacts:
    async def ensure(self, ctx, name, phone=None):
        return "c1"


class _Retrieval:
    async def search(self, business_id, query):
        return []


class _Stream:
    def __init__(self, response) -> None:
        self._response = response

    async def __aenter__(self):
        if isinstance(self._response, Exception):
            raise self._response
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    async def text_stream(self):
        for b in self._response.content:
            if b.type == "text":
                yield b.text

    async def get_final_message(self):
        return self._response


def _setup(monkeypatch, local_replies, claude_replies, channel=Channel.WHATSAPP):
    """An orchestrator whose two clients answer from the given lists, and their call logs."""
    calls = {"local": [], "claude": []}

    class _Client:
        def __init__(self, base_url=None, **kw) -> None:
            which = "local" if base_url == LOCAL_URL else "claude"
            replies = local_replies if which == "local" else claude_replies

            class _Messages:
                def stream(self, **kwargs):
                    calls[which].append(kwargs)
                    return _Stream(replies.pop(0))

            self.messages = _Messages()

    monkeypatch.setattr(orch, "AsyncAnthropic", _Client)
    monkeypatch.setattr(settings, "local_llm_url", LOCAL_URL)
    deps = Dependencies(
        kb=_KB(), retrieval=_Retrieval(), conversations=_Store(), contacts=_Contacts(), booking=_Booking()
    )
    ctx = ChannelContext(business_id="b1", channel=channel, conversation_key="k1")
    return orch.Orchestrator(deps), ctx, calls


def _text(t: str) -> _Response:
    return _Response([_Block("text", text=t)], "end_turn")


@pytest.mark.anyio
async def test_whatsapp_goes_to_our_model_without_thinking(monkeypatch) -> None:
    o, ctx, calls = _setup(monkeypatch, [_text("Detartrajul costă 350 RON.")], [])

    reply = await o.respond(ctx, "Cât costă un detartraj?")

    assert reply.text == "Detartrajul costă 350 RON."
    assert not calls["claude"]
    (params,) = calls["local"]
    assert params["model"] == settings.local_llm_model
    assert params["thinking"] == {"type": "disabled"}
    assert params["extra_body"] == {"temperature": settings.local_llm_temperature}
    assert "output_config" not in params


@pytest.mark.anyio
async def test_pc_off_claude_answers_and_the_next_message_skips_the_pc(monkeypatch) -> None:
    o, ctx, calls = _setup(
        monkeypatch,
        [ConnectionError("tunnel down")],
        [_text("Răspunsul lui Claude."), _text("Din nou Claude.")],
    )

    first = await o.respond(ctx, "Bună ziua")
    second = await o.respond(ctx, "Și sâmbăta?")

    assert first.text == "Răspunsul lui Claude."
    assert second.text == "Din nou Claude."
    assert len(calls["local"]) == 1  # the second message did not wait on a dead PC
    assert calls["claude"][0]["thinking"] == {"type": "adaptive"}


@pytest.mark.anyio
async def test_the_phone_can_be_given_back_to_claude(monkeypatch) -> None:
    o, ctx, calls = _setup(monkeypatch, [], [_text("Da.")], channel=Channel.VOICE)
    monkeypatch.setattr(settings, "local_llm_channels", "whatsapp,web")

    await o.respond(ctx, "Aveți parcare?")

    assert not calls["local"]
    assert calls["claude"][0]["model"] == settings.voice_model


@pytest.mark.anyio
async def test_a_turn_our_model_began_with_a_tool_is_finished_by_claude_without_thinking(monkeypatch) -> None:
    cancel = _Response([_Block("tool_use", id="call_1", name="cancel_appointment", input={})], "tool_use")
    o, ctx, calls = _setup(
        monkeypatch,
        [cancel, ConnectionError("PC went to sleep")],
        [_text("Programarea a fost anulată.")],
    )

    reply = await o.respond(ctx, "Vreau să anulez programarea.")

    assert reply.text == "Programarea a fost anulată."
    assert reply.tools_used == ["cancel_appointment"]
    assert '"status": "ok"' in calls["claude"][0]["messages"][-1]["content"][0]["content"]
    # The assistant turn holding the tool call has no thinking block of Claude's.
    assert calls["claude"][0]["thinking"] == {"type": "disabled"}
