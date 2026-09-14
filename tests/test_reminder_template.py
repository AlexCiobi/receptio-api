"""The reminder must go out as a WhatsApp template, not free text.

Free text is only allowed within 24 hours of the customer's last message. A
reminder sent the day before the appointment is outside that window in every
realistic case, and Meta rejects it — silently, from the customer's side. The
code sent free text; on a real account no reminder would ever have arrived.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import db, notify
from app.channels.whatsapp.client import WhatsAppClient, _template_param
from app.events.handlers import automations


@pytest.mark.anyio
async def test_reminder_goes_through_the_template_path(monkeypatch) -> None:
    calls = {}
    starts = datetime.now(timezone.utc) + timedelta(hours=20)

    async def fetchrow(query, *args):
        if "from appointments a" in query:
            return {
                "id": "a1", "starts_at": starts, "contact_id": "c1", "business_id": "b1",
                "contact_name": "Ana", "service": "Detartraj", "staff": "Dr. Pop",
            }
        if "from businesses" in query:
            return {
                "name": "Clinica Test", "phone": "0700 000 000", "timezone": "Europe/Bucharest",
                "review_url": None, "escalation_phone": None, "escalation_email": None,
            }
        return None

    async def fetchval(query, *args):
        return "confirmed"

    async def reach_template(business_id, contact_id, parameters, text, subject=""):
        calls["parameters"] = parameters
        calls["text"] = text
        return True

    async def reach(*a, **k):
        raise AssertionError("the reminder must not be sent as free text")

    async def record_run(*a):
        pass

    # Daytime in Bucharest, so the quiet-hours deferral does not kick in.
    monkeypatch.setattr(automations, "_next_sending_time", lambda now, tz: None)
    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(db, "fetchval", fetchval)
    monkeypatch.setattr(notify, "reach_template", reach_template)
    monkeypatch.setattr(notify, "reach", reach)
    monkeypatch.setattr(automations.bus, "record_run", record_run)

    await automations.send_reminder("b1", {"appointment_id": "a1"})

    assert calls["parameters"][0] == "Clinica Test"
    assert calls["parameters"][3] == "0700 000 000"
    assert len(calls["parameters"]) == 4, "the approved template has four placeholders"
    assert "Clinica Test" in calls["text"] and "0700 000 000" in calls["text"]
    assert "{" not in calls["text"], "the fallback text is rendered, not a template"


@pytest.mark.anyio
async def test_template_payload_shape(monkeypatch) -> None:
    sent = {}

    async def _post(self, payload):
        sent.update(payload)
        return True

    monkeypatch.setattr(WhatsAppClient, "_post", _post)
    client = WhatsAppClient("123", "token")
    ok = await client.send_template("+40700", "recepta_reminder", "ro", ["A", "B"])

    assert ok
    assert sent["type"] == "template"
    assert sent["template"]["name"] == "recepta_reminder"
    assert sent["template"]["language"] == {"code": "ro"}
    assert sent["template"]["components"][0]["parameters"] == [
        {"type": "text", "text": "A"},
        {"type": "text", "text": "B"},
    ]


def test_parameters_are_flattened_for_meta() -> None:
    assert _template_param("Str. Florilor 12,\n  București") == "Str. Florilor 12, București"
