"""The doctor offered is the doctor booked.

On a real call the diary offered "luni, ora 9, cu Dr. Marin", the caller said
yes, and the booking came back with Dr. Ionescu: `book_appointment` wanted a
`staff_id` the model never sees — the diary names people — so the model left
it out and the booking fell to whoever was free.
"""

from __future__ import annotations

import json

import pytest

from app.booking.base import BookingResult
from app.core.tools import BOOK, ToolDispatcher, build_tools
from app.models.conversation import Channel, ChannelContext
from app.models.kb import KnowledgeBase, StaffMember


class _Booking:
    def __init__(self) -> None:
        self.staff_ids: list = []

    async def book(self, business_id, contact_id, service_id, starts_at, staff_id, channel):
        self.staff_ids.append(staff_id)
        return BookingResult(ok=True, appointment_id="appt-1", starts_at=starts_at, staff_name="Dr. Marin")


def _kb() -> KnowledgeBase:
    return KnowledgeBase(
        business_id="b", name="Test",
        staff=[StaffMember(id="s-ionescu", name="Dr. Ionescu"), StaffMember(id="s-marin", name="Dr. Marin")],
    )


def _dispatcher(booking: _Booking) -> ToolDispatcher:
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="voice:c", contact_phone="+40700000001")

    async def ensure(name, phone):
        return "contact-42"

    async def search(business_id, query):
        return []

    return ToolDispatcher(ctx=ctx, kb=_kb(), booking=booking, search=search, ensure_contact=ensure)


def test_the_tool_takes_the_doctor_by_name_as_the_diary_gives_it() -> None:
    book = next(t for t in build_tools(_kb()) if t["name"] == BOOK)
    props = book["input_schema"]["properties"]
    assert "staff" in props and "staff_id" not in props
    assert "Dr. Ionescu" in props["staff"]["description"] or "find_available_slots" in props["staff"]["description"]


@pytest.mark.anyio
async def test_the_offered_doctor_is_the_one_booked() -> None:
    booking = _Booking()
    d = _dispatcher(booking)
    await d.dispatch(BOOK, {"service": "Detartraj", "starts_at": "2026-09-21T09:00", "customer_name": "A B", "staff": "Dr. Marin"})
    await d.dispatch(BOOK, {"service": "Detartraj", "starts_at": "2026-09-21T10:00", "customer_name": "A B", "staff": "doctor marin"})
    out = json.loads(await d.dispatch(BOOK, {"service": "Detartraj", "starts_at": "2026-09-21T11:00", "customer_name": "A B"}))
    assert booking.staff_ids == ["s-marin", "s-marin", None]
    assert out["staff_name"] == "Dr. Marin"
