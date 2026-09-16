"""A turn writes to the conversation only when it completes.

Vapi sends a request at every pause in the caller's speech and cancels it
when they go on — five requests for one sentence, on a real call. Writing
the user message up front put each partial transcript into the history the
model reads: "Aoleu cum…", then "Aoleu cum… Bună ziua…", then the whole
thing, as three consecutive user turns. A cancelled turn now leaves nothing
behind — unless a tool ran, because then the booking is real.
"""

from __future__ import annotations

import asyncio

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
    def __init__(self, content, stop_reason) -> None:
        self.content, self.stop_reason, self.usage = content, stop_reason, None


class _Store:
    def __init__(self) -> None:
        self.rows = []

    async def append(self, ctx, role, content, text=None):
        self.rows.append((role, text if text is not None else content))

    async def history(self, ctx):
        return []


class _KB:
    async def get(self, business_id):
        return KnowledgeBase(business_id=business_id, name="Test")


class _Retrieval:
    async def search(self, b, q):
        return []


class _Contacts:
    async def ensure(self, ctx, name, phone=None):
        return "c1"


class _Booking:
    async def book(self, *a, **k):
        from app.booking.base import BookingResult

        return BookingResult(ok=True, appointment_id="a1")


def _client(script):
    """`script` is a list of responses, one per model round; a round may be
    'hang' to block until cancelled."""

    class _Stream:
        def __init__(self, item) -> None:
            self.item = item

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        @property
        async def text_stream(self):
            if self.item == "hang":
                await asyncio.sleep(3600)
            for b in self.item.content:
                if b.type == "text":
                    yield b.text

        async def get_final_message(self):
            return self.item

    class _Messages:
        def __init__(self) -> None:
            self.i = 0

        def stream(self, **kwargs):
            item = script[self.i]
            self.i += 1
            return _Stream(item)

    class _Client:
        def __init__(self, **kw) -> None:
            self.messages = _Messages()

    return _Client


def _deps(store):
    return Dependencies(kb=_KB(), retrieval=_Retrieval(), conversations=store, contacts=_Contacts(), booking=_Booking())


@pytest.mark.anyio
async def test_completed_turn_is_written_in_order(monkeypatch) -> None:
    store = _Store()
    monkeypatch.setattr(orch, "AsyncAnthropic", _client([_Response([_Block("text", text="Bună!")], "end_turn")]))
    o = orch.Orchestrator(_deps(store))
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="call-1")

    events = [e async for e in o.respond_stream(ctx, "Bună ziua")]

    assert events[-1]["type"] == "done"
    assert [r[0] for r in store.rows] == ["user", "assistant"]
    assert store.rows[0][1] == "Bună ziua"


@pytest.mark.anyio
async def test_cancelled_turn_with_no_tool_leaves_nothing(monkeypatch) -> None:
    store = _Store()
    monkeypatch.setattr(orch, "AsyncAnthropic", _client(["hang"]))
    o = orch.Orchestrator(_deps(store))
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="call-2")

    async def consume():
        async for _ in o.respond_stream(ctx, "Aoleu cum vorbește"):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert store.rows == [], "a partial transcript must not enter the history"


@pytest.mark.anyio
async def test_cancelled_turn_after_a_tool_keeps_the_record(monkeypatch) -> None:
    store = _Store()
    book = _Block("tool_use", id="t1", name="book_appointment",
                  input={"starts_at": "2026-09-18T13:00", "service": "x", "customer_name": "Stela"})
    monkeypatch.setattr(orch, "AsyncAnthropic", _client([_Response([book], "tool_use"), "hang"]))
    o = orch.Orchestrator(_deps(store))
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="call-3")

    async def consume():
        async for _ in o.respond_stream(ctx, "Stela Munteanu"):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The booking happened; the model must see it next turn.
    assert [r[0] for r in store.rows] == ["user", "assistant", "user"]
