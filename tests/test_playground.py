"""The playground is a public link with a model behind it.

Two things must hold no matter what a visitor does: an expired sandbox answers
nothing, and a live one stops answering after its share of turns. Both are
decided before the orchestrator is reached, so neither needs a database or a
model here — `db` is replaced and the orchestrator is a stub that would fail
the test if it were ever called.
"""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import db
from app.playground import limits

LIVE = {
    "id": "00000000-0000-0000-0000-000000000001",
    "name": "Clinica Test",
    "phone": "0700",
    "timezone": "Europe/Bucharest",
    "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
    "template_slug": "template-clinica",
    "sandbox_caller_phone": "+40700000001",
}


class _Orchestrator:
    async def respond(self, ctx, text):
        raise AssertionError("the orchestrator must not be reached")


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    import app.main as main_module

    importlib.reload(main_module)
    main_module.app.state.orchestrator = _Orchestrator()
    return TestClient(main_module.app)


def _fake_db(monkeypatch, *, sandbox_row, turns: int) -> None:
    async def fetchrow(query: str, *args):
        return sandbox_row

    async def fetchval(query: str, *args):
        return turns

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(db, "fetchval", fetchval)


def _message(client: TestClient, key: str = "k" * 16):
    return client.post(
        f"/playground/{key}/message",
        json={"channel": "web", "session": "sess-12345678", "text": "Bună"},
    )


def test_expired_sandbox_is_gone(client: TestClient, monkeypatch) -> None:
    # `by_key` filters on expires_at > now() in SQL, so an expired sandbox is
    # simply not returned.
    _fake_db(monkeypatch, sandbox_row=None, turns=0)
    response = _message(client)
    assert response.status_code == 404
    assert "expirat" in response.json()["detail"]


def test_turn_limit_stops_the_model_being_called(client: TestClient, monkeypatch) -> None:
    _fake_db(monkeypatch, sandbox_row=LIVE, turns=limits.MAX_TURNS)
    response = _message(client)
    assert response.status_code == 429


def test_one_turn_under_the_limit_still_answers(client: TestClient, monkeypatch) -> None:
    async def respond(ctx, text):
        from app.models.conversation import Reply

        assert ctx.channel == "web"
        assert ctx.contact_phone is None, "web visitors have no caller id"
        return Reply(text="Bună ziua!", tools_used=[])

    _fake_db(monkeypatch, sandbox_row=LIVE, turns=limits.MAX_TURNS - 1)
    client.app.state.orchestrator.respond = respond
    response = _message(client)
    assert response.status_code == 200
    assert response.json()["text"] == "Bună ziua!"


def test_voice_turn_carries_the_sandbox_caller_id(client: TestClient, monkeypatch) -> None:
    seen = {}

    async def respond(ctx, text):
        from app.models.conversation import Reply

        seen["phone"] = ctx.contact_phone
        return Reply(text="Da.")

    _fake_db(monkeypatch, sandbox_row=LIVE, turns=0)
    client.app.state.orchestrator.respond = respond
    client.post(
        f"/playground/{'k' * 16}/message",
        json={"channel": "voice", "session": "call-12345678", "text": "Alo"},
    )
    assert seen["phone"] == LIVE["sandbox_caller_phone"]


def test_sandbox_creation_is_capped_per_ip(client: TestClient, monkeypatch) -> None:
    async def fetchval(query: str, *args):
        return limits.MAX_SANDBOXES_PER_IP

    monkeypatch.setattr(db, "fetchval", fetchval)
    response = client.post(
        "/playground/sandbox",
        json={"template": "template-clinica"},
        headers={"x-forwarded-for": "203.0.113.7, 10.0.0.1"},
    )
    assert response.status_code == 429


def test_turn_count_ignores_tool_results() -> None:
    """Tool results are stored as user turns with no text; they are not turns."""
    import inspect

    source = inspect.getsource(limits.turns_used)
    assert "m.text is not null" in source
