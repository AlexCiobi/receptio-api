"""Cancelling must work for the person who booked, on any channel.

Found through the playground: the agent booked, was asked to undo it, and said
"no appointment found" — `ctx.contact_id` had never been set by anyone, so
cancel could not name whose booking it was allowed to touch. It had never
worked, on any channel, and nothing before a real conversation showed it.
"""

from __future__ import annotations

import json

import pytest

from app.booking.base import BookingResult
from app.core.tools import BOOK, CANCEL, ToolDispatcher
from app.models.conversation import Channel, ChannelContext
from app.models.kb import KnowledgeBase


class _Booking:
    def __init__(self) -> None:
        self.cancelled_for: list[str] = []
        self.cancelled_ids: list[str | None] = []
        self.booked = 0

    async def book(self, business_id, contact_id, service_id, starts_at, staff_id, channel):
        self.booked += 1
        return BookingResult(ok=True, appointment_id="appt-1", starts_at=starts_at)

    async def cancel(self, business_id, contact_id, appointment_id=None):
        self.cancelled_for.append(contact_id)
        self.cancelled_ids.append(appointment_id)
        return BookingResult(ok=True)


def _dispatcher(booking: _Booking, ensured: list) -> ToolDispatcher:
    ctx = ChannelContext(business_id="b", channel=Channel.WEB, conversation_key="web:s1")

    async def ensure(name, phone):
        ensured.append((name, phone))
        return "contact-42"

    async def search(business_id, query):
        return []

    kb = KnowledgeBase(business_id="b", name="Test")
    return ToolDispatcher(ctx=ctx, kb=kb, booking=booking, search=search, ensure_contact=ensure)


@pytest.mark.anyio
async def test_cancel_after_book_targets_the_same_person() -> None:
    booking, ensured = _Booking(), []
    d = _dispatcher(booking, ensured)

    await d.dispatch(BOOK, {"starts_at": "2026-09-14T10:00", "service": "x", "customer_name": "Ion"})
    result = json.loads(await d.dispatch(CANCEL, {}))

    assert result["status"] == "ok"
    assert booking.cancelled_for == ["contact-42"]


@pytest.mark.anyio
async def test_cancel_without_a_prior_book_resolves_the_conversation_owner() -> None:
    booking, ensured = _Booking(), []
    d = _dispatcher(booking, ensured)

    result = json.loads(await d.dispatch(CANCEL, {}))

    assert result["status"] == "ok"
    assert ensured == [(None, None)], "the contact is looked up from the channel identity"
    assert booking.cancelled_for == ["contact-42"]


@pytest.mark.anyio
async def test_cancel_with_a_described_booking_takes_the_next_one() -> None:
    """23 Oct, WhatsApp: the model passed the booking's description as its id."""
    booking, ensured = _Booking(), []
    d = _dispatcher(booking, ensured)

    result = json.loads(await d.dispatch(CANCEL, {"appointment_id": "luni, 26 octombrie 2026, 11:00, Consultație"}))

    assert result["status"] == "ok"
    assert booking.cancelled_ids == [None]
