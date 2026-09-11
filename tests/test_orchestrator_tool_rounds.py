"""One tool call at a time, and a cut-off tool round is still a tool round.

From the first booking made through the published playground: the model
emitted six identical book_appointment calls in one response, ran out of
output tokens, and because stop_reason was then "max_tokens" rather than
"tool_use" the orchestrator treated the response as final — no text, so the
customer got the fallback apology and no appointment.
"""

from __future__ import annotations

import json

import pytest

from app.core import orchestrator as orch
from app.core.deps import Dependencies
from app.models.conversation import Channel, ChannelContext
from app.models.kb import KnowledgeBase


class _Block:
    def __init__(self, type: str, **kw) -> None:
        self.type = type
        self.__dict__.update(kw)


class _Response:
    def __init__(self, content, stop_reason, usage=None) -> None:
        self.content = content
        self.stop_reason = stop_reason
        self.usage = usage


class _Store:
    def __init__(self) -> None:
        self.rows = []

    async def append(self, ctx, role, content, text=None):
        self.rows.append((role, content))

    async def history(self, ctx):
        return [{"role": "user", "content": "15:00 e perfect."}]


class _KB:
    async def get(self, business_id):
        return KnowledgeBase(business_id=business_id, name="Salon Test")


class _Booking:
    def __init__(self) -> None:
        self.calls = 0

    async def book(self, *a, **k):
        from app.booking.base import BookingResult

        self.calls += 1
        return BookingResult(ok=True, appointment_id="a1")


class _Contacts:
    async def ensure(self, ctx, name, phone=None):
        return "c1"


class _Retrieval:
    async def search(self, business_id, query):
        return []


@pytest.mark.anyio
async def test_six_identical_calls_cut_off_by_max_tokens_still_book_once(monkeypatch) -> None:
    calls = []
    book = _Booking()

    class _Messages:
        async def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                blocks = [
                    _Block(
                        "tool_use",
                        id=f"t{i}",
                        name="book_appointment",
                        input={"starts_at": "2026-09-14T15:00", "service": "Balayage", "customer_name": "Maria"},
                    )
                    for i in range(6)
                ]
                return _Response(blocks, "max_tokens")
            return _Response([_Block("text", text="Gata, programat.")], "end_turn")

    class _Client:
        def __init__(self, **kw) -> None:
            self.messages = _Messages()

    monkeypatch.setattr(orch, "AsyncAnthropic", _Client)
    deps = Dependencies(
        kb=_KB(), retrieval=_Retrieval(), conversations=_Store(), contacts=_Contacts(), booking=book
    )
    o = orch.Orchestrator(deps)
    ctx = ChannelContext(business_id="b", channel=Channel.WEB, conversation_key="web:s")

    reply = await o.respond(ctx, "15:00 e perfect.")

    assert reply.text == "Gata, programat."
    assert book.calls == 1, "identical calls in one response must run once"
    assert calls[0]["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    # Every tool_use got a result, so the API accepts the follow-up.
    results = calls[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == [f"t{i}" for i in range(6)]
    assert len({json.dumps(r["content"]) for r in results}) == 1
