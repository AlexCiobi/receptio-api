"""A lean turn asks without the tools, and a lean miss leaves nothing behind.

Our own voice line asks the hours and the prices without the tools: Haiku's
first word came ~0.7s sooner (12 Oct). When the model answers the marker
instead, the channel asks again with the tools, so the miss must not be
written into the conversation the model reads next.
"""

from __future__ import annotations

import pytest

from app.core import orchestrator as orch
from app.core.prompt import LEAN_ESCAPE
from app.models.conversation import Channel, ChannelContext
from tests.test_turn_writes_are_buffered import _Block, _Response, _Store, _client, _deps


def _recording_client(script, seen):
    base = _client(script)

    class _Client(base):
        def __init__(self, **kw) -> None:
            super().__init__(**kw)
            inner = self.messages.stream

            def stream(**kwargs):
                seen.append(kwargs)
                return inner(**kwargs)

            self.messages.stream = stream

    return _Client


@pytest.mark.anyio
async def test_a_lean_turn_offers_no_tools(monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(orch, "AsyncAnthropic", _recording_client([_Response([_Block("text", text="De luni până vineri.")], "end_turn")], seen))
    store = _Store()
    o = orch.Orchestrator(_deps(store))
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="call-lean")

    events = [e async for e in o.respond_stream(ctx, "Care e programul?", lean=True)]

    assert "tools" not in seen[0] and "tool_choice" not in seen[0]
    assert LEAN_ESCAPE in seen[0]["system"][-1]["text"]
    assert "".join(e["delta"] for e in events if e["type"] == "text") == "De luni până vineri."
    assert [r[0] for r in store.rows] == ["user", "assistant"]


@pytest.mark.anyio
async def test_a_lean_miss_writes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(orch, "AsyncAnthropic", _client([_Response([_Block("text", text=LEAN_ESCAPE)], "end_turn")]))
    store = _Store()
    o = orch.Orchestrator(_deps(store))
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="call-miss")

    events = [e async for e in o.respond_stream(ctx, "Aveți loc joi?", lean=True)]

    assert [e["type"] for e in events] == ["lean_miss"]
    assert store.rows == []
