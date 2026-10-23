"""The WhatsApp bot knows the name and bookings the phone line wrote.

23 Oct: he booked by phone, then wrote on WhatsApp, and the bot treated him
as a stranger: Meta's "40700000002" never matched the phone line's
"+40700000002", and the bot was never told what the diary held.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from app.channels.whatsapp.router import e164
from app.core.prompt import caller_context


def test_meta_number_gets_the_plus() -> None:
    assert e164("40700000002") == "+40700000002"
    assert e164("+40700000002") == "+40700000002"


def test_caller_block_names_the_booking() -> None:
    starts = datetime(2026, 10, 26, 10, 30, tzinfo=ZoneInfo("Europe/Bucharest"))
    block = caller_context(
        "Alexandru Ciobanu",
        [{"starts_at": starts, "service_name": "Consultație", "staff_name": "Dr. Ionescu"}],
        "Europe/Bucharest",
    )
    assert block is not None
    assert "„Alexandru Ciobanu”" in block["text"]
    assert "luni, 26 octombrie 2026, ora 10:30, Consultație, cu Dr. Ionescu" in block["text"]


def test_unknown_number_adds_nothing() -> None:
    assert caller_context(None, [], "Europe/Bucharest") is None
