"""Vapi gets the phone's words from our orchestrator, in OpenAI's shape.

The URL is the credential: business id plus an HMAC of it under VAPI_SECRET.
A wrong token is a 403 before anything is read. A good one streams the reply
as chat.completion.chunk events and ends with [DONE], and a tool call the
model reaches for is voiced as a bridge sentence rather than a silence.
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from app.channels.voice import llm
from app.config import settings
from app.models.conversation import Reply


class _Orchestrator:
    def __init__(self) -> None:
        self.seen = []

    async def respond_stream(self, ctx, text):
        self.seen.append((ctx, text))
        yield {"type": "tool", "name": "find_available_slots"}
        yield {"type": "text", "delta": "Avem loc "}
        yield {"type": "text", "delta": "luni la nouă."}
        yield {"type": "done", "reply": Reply(text="Avem loc luni la nouă.", tools_used=["find_available_slots"])}


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    import app.main as main_module

    importlib.reload(main_module)
    main_module.app.state.orchestrator = _Orchestrator()
    return TestClient(main_module.app)


def _frames(text: str) -> list[dict | str]:
    out = []
    for frame in text.strip().split("\n\n"):
        data = frame.split("data: ", 1)[1]
        out.append("[DONE]" if data == "[DONE]" else json.loads(data))
    return out


def test_wrong_token_is_refused(client: TestClient) -> None:
    r = client.post("/voice/llm/b1/not-the-token/chat/completions", json={"messages": []})
    assert r.status_code == 403


def test_turn_is_streamed_in_openai_shape_with_a_bridge(client: TestClient) -> None:
    url = llm.llm_url("b1")
    assert url.startswith("https://api.example/voice/llm/b1/")
    r = client.post(
        url.replace("https://api.example", "") + "/chat/completions",
        json={
            "model": "recepta-voice",
            "stream": True,
            "messages": [
                {"role": "system", "content": "Recepționer."},
                {"role": "assistant", "content": "Bună ziua."},
                {"role": "user", "content": "Vreau un detartraj luni."},
            ],
            "call": {"id": "call-42", "customer": {"number": "+40700000001"}},
        },
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")

    frames = _frames(r.text)
    assert frames[-1] == "[DONE]"
    deltas = [f["choices"][0]["delta"].get("content", "") for f in frames[:-1]]
    joined = "".join(deltas)
    assert joined.endswith(" <flush /> Avem loc luni la nouă."), joined
    assert joined.split(" <flush />")[0].strip() in {b.strip() for b in llm.BRIDGE["find_available_slots"]}
    assert frames[-2]["choices"][0]["finish_reason"] == "stop"
    assert all(f["object"] == "chat.completion.chunk" for f in frames[:-1])

    ctx, text = client.app.state.orchestrator.seen[0]
    assert text == "Vreau un detartraj luni."
    assert ctx.conversation_key == "call-42"
    assert ctx.contact_phone == "+40700000001"
    assert ctx.channel == "voice"


def test_assistant_points_vapi_at_our_llm(monkeypatch) -> None:
    """The assistant Vapi receives runs its model on our side, with no prompt in it."""
    import asyncio

    from app.models.kb import KnowledgeBase
    from app.voice import assistant as mod

    class _KB:
        async def get(self, business_id):
            return KnowledgeBase(business_id=business_id, name="Clinica Test", greeting="Bună ziua.")

    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    monkeypatch.setattr(mod, "KnowledgeBaseRepo", _KB)

    a = asyncio.run(mod.build_assistant("b1"))
    assert a["model"]["provider"] == "custom-llm"
    assert a["model"]["url"] == llm.llm_url("b1")
    assert "tools" not in a["model"]
    assert "Folosește DOAR" not in a["model"]["messages"][0]["content"], "the prompt stays on our side"
    assert a["transcriber"] == {"provider": "azure", "language": "ro-RO"}
    assert "tool-calls" not in a["serverMessages"]


def test_filler_only_on_lookup_turns_and_rationed() -> None:
    llm._turns.clear()
    llm._last_filler_turn.clear()
    call = "call-ration"
    assert llm._filler_allowed(call, "Vreau o programare mâine") is True
    assert llm._filler_allowed(call, "Cât durează detartrajul?") is False, "not a look-up"
    assert llm._filler_allowed(call, "Aveți liber joi?") is False, "too soon after the last one"
    assert llm._filler_allowed(call, "Și vineri dimineață?") is True, "three turns later"
    assert llm._filler_allowed(call, "Mulțumesc, o seară frumoasă!") is False
    assert llm._filler_allowed("other-call", "Vreau să anulez programarea") is True


def test_goodbyes_never_get_a_filler() -> None:
    for text in (
        "Mulțumesc, o seară plăcută!",
        "O seară frumoasă, la revedere.",
        "Nu, atât, mulțumesc.",
        "Bine, o zi bună!",
        "Mersi mult, pa.",
    ):
        assert llm._needs_lookup(text) is False, text
    for text in ("Aveți liber mâine seara?", "Vreau o programare joi", "Când aveți loc?", "Aș vrea să anulez"):
        assert llm._needs_lookup(text) is True, text
