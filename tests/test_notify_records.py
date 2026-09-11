"""Whatever `reach` decides, a row says so.

The case that matters most is the one where nothing was sent: a website
visitor who booked without leaving a number. Before, that was a log line and
a False; now it is a row with channel 'none' the owner can see.
"""

from __future__ import annotations

import pytest

from app import db, notify


@pytest.mark.anyio
async def test_unreachable_contact_is_recorded_as_none(monkeypatch) -> None:
    inserts: list[tuple] = []

    async def fetchrow(query: str, *args):
        return {"phone": None, "email": None}

    async def execute(query: str, *args):
        inserts.append(args)
        return "INSERT 0 1"

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(db, "execute", execute)

    ok = await notify.reach("biz", "contact", "Confirmare", subject="S")

    assert ok is False
    assert len(inserts) == 1
    business_id, contact_id, channel, subject, text = inserts[0]
    assert (channel, text, subject) == ("none", "Confirmare", "S")


@pytest.mark.anyio
async def test_whatsapp_send_is_recorded_as_whatsapp(monkeypatch) -> None:
    inserts: list[tuple] = []

    async def fetchrow(query: str, *args):
        return {"phone": "+40700000001", "email": None}

    async def execute(query: str, *args):
        inserts.append(args)
        return "INSERT 0 1"

    async def send_whatsapp(business_id, to, text):
        return True

    monkeypatch.setattr(db, "fetchrow", fetchrow)
    monkeypatch.setattr(db, "execute", execute)
    monkeypatch.setattr(notify, "send_whatsapp", send_whatsapp)

    assert await notify.reach("biz", "contact", "Salut") is True
    assert inserts[0][2] == "whatsapp"
