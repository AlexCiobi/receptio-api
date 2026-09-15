"""Google Calendar booking adapter.

Implements the same `BookingAdapter` protocol as the internal scheduler, so
switching a client onto their own Google Calendar is a configuration change,
not a code change. The orchestrator never learns which one it is talking to.

Needs OAuth credentials per business; until those exist this raises rather than
pretending to have booked something.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx

from app import db
from app.booking.base import BookingResult, Slot

logger = logging.getLogger(__name__)

API = "https://www.googleapis.com/calendar/v3"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class GoogleCalendarBooking:
    DEFAULT_MINUTES = 30

    async def _credentials(self, business_id: str) -> dict:
        row = await db.fetchrow(
            """
            select google_calendar_id, google_refresh_token
            from businesses where id = $1
            """,
            business_id,
        )
        if row is None or not row["google_refresh_token"]:
            raise RuntimeError("Google Calendar nu e conectat pentru această afacere.")
        return dict(row)

    async def _access_token(self, refresh_token: str) -> str:
        from app.config import settings

        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(
                TOKEN_URL,
                data={
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
        r.raise_for_status()
        return r.json()["access_token"]

    async def find_slots(
        self,
        business_id: str,
        service_id: str | None,
        earliest: datetime,
        limit: int = 8,
    ) -> list[Slot]:
        creds = await self._credentials(business_id)
        token = await self._access_token(creds["google_refresh_token"])

        minutes = (
            await db.fetchval(
                "select duration_min from kb_services where id = $1", service_id
            )
            if service_id
            else None
        ) or self.DEFAULT_MINUTES

        window_end = earliest + timedelta(days=7)

        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"{API}/freeBusy",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "timeMin": earliest.isoformat(),
                    "timeMax": window_end.isoformat(),
                    "items": [{"id": creds["google_calendar_id"]}],
                },
            )
        r.raise_for_status()

        busy = [
            (datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"]))
            for b in r.json()["calendars"][creds["google_calendar_id"]]["busy"]
        ]

        # Opening hours still come from the Knowledge Base: the calendar knows
        # when they are booked, not when they are open.
        from app.repos import InternalBooking, _within_hours

        hours = await InternalBooking()._hours(business_id)

        out: list[Slot] = []
        cursor = earliest.replace(second=0, microsecond=0)
        cursor += timedelta(minutes=(30 - cursor.minute % 30) % 30)

        while cursor < window_end and len(out) < limit:
            finish = cursor + timedelta(minutes=minutes)
            if _within_hours(cursor, hours) and not any(
                cursor < b_end and finish > b_start for b_start, b_end in busy
            ):
                out.append(Slot(starts_at=cursor, ends_at=finish))
            cursor += timedelta(minutes=30)

        return out

    async def book(
        self,
        business_id: str,
        contact_id: str,
        service_id: str | None,
        starts_at: datetime,
        staff_id: str | None = None,
        source_channel: str = "manual",
    ) -> BookingResult:
        creds = await self._credentials(business_id)
        token = await self._access_token(creds["google_refresh_token"])

        minutes = (
            await db.fetchval(
                "select duration_min from kb_services where id = $1", service_id
            )
            if service_id
            else None
        ) or self.DEFAULT_MINUTES

        contact = await db.fetchrow(
            "select name, phone, email from contacts where id = $1", contact_id
        )
        service = (
            await db.fetchval("select name from kb_services where id = $1", service_id)
            if service_id
            else None
        )

        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"{API}/calendars/{creds['google_calendar_id']}/events",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "summary": f"{service or 'Programare'} — {contact['name'] or 'client'}",
                    "description": f"Telefon: {contact['phone'] or '-'}\nPrin Receptio.",
                    "start": {"dateTime": starts_at.isoformat()},
                    "end": {
                        "dateTime": (starts_at + timedelta(minutes=minutes)).isoformat()
                    },
                },
            )

        if r.status_code >= 400:
            logger.error("google booking failed %s: %s", r.status_code, r.text[:200])
            return BookingResult(ok=False, reason="Calendarul nu a acceptat programarea.")

        event = r.json()

        # Mirror it locally so the dashboard and the exclusion constraint still
        # see it; Google is the source of truth for the diary, we keep the trail.
        row = await db.fetchrow(
            """
            insert into appointments
              (business_id, contact_id, service_id, starts_at, ends_at,
               source_channel, external_ref)
            values ($1, $2, $3, $4, $5, $7, $6)
            returning id
            """,
            business_id,
            contact_id,
            service_id,
            starts_at,
            starts_at + timedelta(minutes=minutes),
            event.get("id"),
            source_channel,
        )

        return BookingResult(
            ok=True, appointment_id=str(row["id"]), starts_at=starts_at
        )

    async def cancel(
        self,
        business_id: str,
        contact_id: str,
        appointment_id: str | None = None,
    ) -> BookingResult:
        creds = await self._credentials(business_id)
        token = await self._access_token(creds["google_refresh_token"])

        row = await db.fetchrow(
            """
            select id, external_ref from appointments
            where business_id = $1 and contact_id = $2 and status = 'confirmed'
              and ($3::uuid is null or id = $3::uuid)
            order by starts_at limit 1
            """,
            business_id,
            contact_id,
            appointment_id,
        )
        if row is None:
            return BookingResult(ok=False, reason="Nu am găsit programarea.")

        if row["external_ref"]:
            async with httpx.AsyncClient(timeout=20) as client:
                await client.delete(
                    f"{API}/calendars/{creds['google_calendar_id']}/events/{row['external_ref']}",
                    headers={"Authorization": f"Bearer {token}"},
                )

        await db.execute(
            "update appointments set status = 'cancelled' where id = $1", row["id"]
        )
        return BookingResult(ok=True, appointment_id=str(row["id"]))
