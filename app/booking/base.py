"""Booking adapter interface.

Different clients keep their calendar in different places. The orchestrator only
ever talks to this protocol, so adding Google Calendar (or a clinic's own PMS)
is a new implementation, not a change to the agent.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from pydantic import BaseModel


class Slot(BaseModel):
    starts_at: datetime
    ends_at: datetime
    staff_id: str | None = None
    staff_name: str | None = None


class BookingResult(BaseModel):
    ok: bool
    appointment_id: str | None = None
    starts_at: datetime | None = None
    staff_name: str | None = None
    #: Human-readable reason when `ok` is False (slot taken, outside hours, ...).
    reason: str | None = None
    #: The person already held this time, with another staff member than the
    #: one asked for: the appointment returned is that one, nothing new.
    existing: bool = False


class BookingAdapter(Protocol):
    """Calendar operations the agent can perform on behalf of a business."""

    async def find_slots(
        self,
        business_id: str,
        service_id: str | None,
        earliest: datetime,
        limit: int = 8,
    ) -> list[Slot]:
        """Return the next open slots at or after `earliest`."""
        ...

    async def book(
        self,
        business_id: str,
        contact_id: str,
        service_id: str | None,
        starts_at: datetime,
        staff_id: str | None = None,
        source_channel: str = "manual",
    ) -> BookingResult:
        """Reserve a slot. Must be atomic against double-booking.

        `source_channel` is recorded, not acted on: the dashboard needs to know
        whether a booking came from a phone call, a WhatsApp message or the
        website, and the adapter is the only place that knows how to write it.
        """
        ...

    async def cancel(
        self,
        business_id: str,
        contact_id: str,
        appointment_id: str | None = None,
    ) -> BookingResult:
        """Cancel an appointment.

        Scoped to `contact_id` on purpose. The demo matched on customer name
        alone, which let any caller cancel a stranger's appointment by guessing
        a common name. A contact may only ever cancel their own bookings.
        """
        ...
