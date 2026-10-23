"""An inbound WhatsApp message must reach the orchestrator and be answered.

The router acknowledged Meta with 200 and processed in the background, where
`repos.dedup` did not exist and `business.id` was attribute access on an
asyncpg row. Both raised, both were caught and logged, and every WhatsApp
message ever sent to the product was dropped after a polite 200. No test
went past the signature check; this one does.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json

import pytest
from fastapi.testclient import TestClient

from app.channels.whatsapp import router as wa
from app.config import settings
from app.models.conversation import Reply

SECRET = "app-secret"


class _Businesses:
    async def by_whatsapp_phone_number_id(self, pnid):
        # What asyncpg returns: a mapping, not an object.
        return {"id": "b1", "slug": "dentplus", "name": "Clinica", "whatsapp_token": "tok"}


class _Dedup:
    def __init__(self) -> None:
        self.ids = set()

    async def seen(self, mid):
        if mid in self.ids:
            return True
        self.ids.add(mid)
        return False


class _Repos:
    def __init__(self) -> None:
        self.businesses = _Businesses()
        self.dedup = _Dedup()


class _Orchestrator:
    def __init__(self) -> None:
        self.calls = []

    async def respond(self, ctx, text):
        self.calls.append((ctx, text))
        return Reply(text="Detartrajul costă 350 de lei.")


class _Client:
    sent = []

    def __init__(self, pnid, token) -> None:
        self.pnid, self.token = pnid, token

    async def mark_read(self, mid):
        pass

    async def send(self, to, body):
        _Client.sent.append((self.pnid, self.token, to, body))
        return True


def _signed(payload: dict) -> tuple[bytes, str]:
    body = json.dumps(payload).encode()
    return body, "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def test_inbound_text_is_answered(monkeypatch) -> None:
    monkeypatch.setattr(settings, "whatsapp_app_secret", SECRET)
    monkeypatch.setattr(wa, "WhatsAppClient", _Client)
    import app.main as main_module

    importlib.reload(main_module)
    monkeypatch.setattr(wa, "WhatsAppClient", _Client)
    main_module.app.state.repos = _Repos()
    main_module.app.state.orchestrator = _Orchestrator()
    client = TestClient(main_module.app)

    payload = {
        "object": "whatsapp_business_account",
        "entry": [{"id": "waba", "changes": [{"field": "messages", "value": {
            "metadata": {"phone_number_id": "pn1"},
            "contacts": [{"profile": {"name": "Ana"}, "wa_id": "40700000001"}],
            "messages": [{"from": "40700000001", "id": "wamid.1", "type": "text", "text": {"body": "Cât costă un detartraj?"}}],
        }}]}],
    }
    body, sig = _signed(payload)
    r = client.post("/webhooks/whatsapp", content=body, headers={"content-type": "application/json", "X-Hub-Signature-256": sig})
    assert r.status_code == 200

    # TestClient runs background tasks before returning.
    orch = main_module.app.state.orchestrator
    assert len(orch.calls) == 1, "the message never reached the orchestrator"
    ctx, text = orch.calls[0]
    assert text == "Cât costă un detartraj?"
    assert ctx.business_id == "b1" and ctx.channel == "whatsapp"
    # Stored the way the phone line stores the same person, so a booking made
    # by phone is theirs here too.
    assert ctx.contact_phone == "+40700000001"
    assert _Client.sent[-1] == ("pn1", "tok", "40700000001", "Detartrajul costă 350 de lei.")

    # The same id again is a Meta retry: acknowledged, not answered twice.
    r = client.post("/webhooks/whatsapp", content=body, headers={"content-type": "application/json", "X-Hub-Signature-256": sig})
    assert r.status_code == 200
    assert len(orch.calls) == 1
