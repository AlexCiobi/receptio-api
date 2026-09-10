"""A session id is not a phone number, and a web booking is not a WhatsApp one.

Both bugs were found by making a real booking through the widget on the deployed
service and then reading the row it wrote: `contacts.phone` held
`web:verif-prod-1789067799`, and `appointments.source_channel` said `whatsapp`
because the channel was hardcoded there when WhatsApp was the only one.

The first is the dangerous one. `notify.reach` sends to whatever is in `phone`,
so a reminder for that customer would have been addressed to a session id.
"""

from __future__ import annotations

import inspect

from app.booking.base import BookingAdapter
from app.core.prompt import _CHANNEL_STYLE
from app.core.tools import BOOK, build_tools
from app.models.conversation import Channel
from app.models.kb import KnowledgeBase
from app.repos import InternalBooking, _as_phone


def test_real_numbers_are_recognised() -> None:
    """The shapes people actually type, spaces and dashes included."""
    for value in ["+40721000001", "0721 000 001", "0721-000-001", " 0721000001 "]:
        assert _as_phone(value) == value.strip(), value


def test_session_keys_are_not_phone_numbers() -> None:
    for value in ["web:sess-1789067799", "voice:call_abc", "", None, "Radu Ionescu"]:
        assert _as_phone(value) is None, value


def test_booking_adapters_record_the_channel() -> None:
    """Both adapters, or the dashboard's channel breakdown lies for one of them."""
    expected = inspect.signature(BookingAdapter.book).parameters
    assert "source_channel" in expected

    from app.booking.google_calendar import GoogleCalendarBooking

    for adapter in (InternalBooking, GoogleCalendarBooking):
        assert "source_channel" in inspect.signature(adapter.book).parameters, adapter


def test_the_web_channel_asks_for_a_phone_number() -> None:
    """It is the only channel that does not already know one."""
    kb = KnowledgeBase(
        business_id="b",
        name="Test",
        timezone="Europe/Bucharest",
    )
    book = next(tool for tool in build_tools(kb) if tool["name"] == BOOK)

    assert "customer_phone" in book["input_schema"]["properties"]
    assert "customer_phone" in _CHANNEL_STYLE[Channel.WEB]
    # Voice and WhatsApp get the number from the channel itself; asking there
    # would be asking someone to read back the number they are calling from.
    assert "customer_phone" not in _CHANNEL_STYLE[Channel.VOICE]
    assert "customer_phone" not in _CHANNEL_STYLE[Channel.WHATSAPP]
