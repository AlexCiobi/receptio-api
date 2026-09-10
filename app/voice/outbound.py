"""Outbound calls.

Reminders and confirmations the business initiates, rather than a customer
ringing in. Same assistant, different opening line and a caller who did not
choose to be on the phone — which is why the guard rails below exist.
"""

from __future__ import annotations

import logging
from datetime import datetime, time
from zoneinfo import ZoneInfo

import httpx

from app import db
from app.config import settings
from app.voice.assistant import build_assistant

logger = logging.getLogger(__name__)

VAPI_API = "https://api.vapi.ai"

#: Romanian law and plain decency: no unsolicited commercial calls outside these
#: hours. Checked in the business's own timezone, not the server's.
CALL_WINDOW = (time(9, 0), time(20, 0))


class OutboundError(RuntimeError):
    pass


async def _business(business_id: str):
    return await db.fetchrow(
        """
        select id, name, timezone, vapi_phone_number_id
        from businesses where id = $1
        """,
        business_id,
    )


def within_calling_hours(when: datetime, tz: str) -> bool:
    local = when.astimezone(ZoneInfo(tz))
    if local.weekday() == 6:  # Sunday
        return False
    return CALL_WINDOW[0] <= local.time() <= CALL_WINDOW[1]


async def place_call(
    business_id: str,
    to_number: str,
    purpose: str,
    opening: str,
    *,
    force: bool = False,
) -> dict:
    """Ring a customer.

    `purpose` is stored on the call so the dashboard can say why it happened;
    `opening` is the first thing the assistant says, which for an outbound call
    must state who is calling and why before anything else.
    """
    if not settings.vapi_api_key:
        raise OutboundError("VAPI_API_KEY nu e configurat.")

    business = await _business(business_id)
    if business is None:
        raise OutboundError("Afacere necunoscută.")
    if not business["vapi_phone_number_id"]:
        raise OutboundError("Afacerea nu are număr de telefon configurat.")

    now = datetime.now(ZoneInfo(business["timezone"]))
    if not force and not within_calling_hours(now, business["timezone"]):
        raise OutboundError(
            "În afara intervalului permis pentru apeluri (09:00-20:00, fără duminică)."
        )

    # Refuse anyone who has asked not to be called. Checked here rather than at
    # the caller's discretion, so no future automation can skip it.
    opted_out = await db.fetchval(
        """
        select do_not_call from contacts
        where business_id = $1 and phone = $2
        """,
        business_id,
        to_number,
    )
    if opted_out:
        raise OutboundError("Contactul a cerut să nu fie apelat.")

    assistant = await build_assistant(business_id)
    assistant["firstMessage"] = opening
    assistant["firstMessageMode"] = "assistant-speaks-first"

    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            f"{VAPI_API}/call",
            headers={"Authorization": f"Bearer {settings.vapi_api_key}"},
            json={
                "phoneNumberId": business["vapi_phone_number_id"],
                "customer": {"number": to_number},
                "assistant": assistant,
            },
        )

    if response.status_code >= 400:
        logger.error("vapi outbound failed %s: %s", response.status_code, response.text[:300])
        raise OutboundError("Apelul nu a putut fi inițiat.")

    data = response.json()

    await db.execute(
        """
        insert into calls (business_id, vapi_call_id, from_number, direction, outcome)
        values ($1, $2, $3, 'outbound', $4)
        on conflict (vapi_call_id) do nothing
        """,
        business_id,
        data.get("id"),
        to_number,
        purpose,
    )

    return data


async def remind_appointment(appointment_id: str) -> dict:
    """Call a customer about tomorrow's appointment."""
    row = await db.fetchrow(
        """
        select a.id, a.starts_at, a.business_id,
               c.phone, c.name as contact_name,
               b.name as business_name, b.timezone,
               s.name as service
        from appointments a
        join contacts c on c.id = a.contact_id
        join businesses b on b.id = a.business_id
        left join kb_services s on s.id = a.service_id
        where a.id = $1 and a.status = 'confirmed'
        """,
        appointment_id,
    )
    if row is None:
        raise OutboundError("Programarea nu există sau e anulată.")
    if not row["phone"]:
        raise OutboundError("Contactul nu are număr de telefon.")

    local = row["starts_at"].astimezone(ZoneInfo(row["timezone"]))
    opening = (
        f"Bună ziua, sunt asistentul de la {row['business_name']}. "
        f"Vă sun pentru programarea de mâine, {local:%d %B} la ora {local:%H:%M}"
        + (f", pentru {row['service']}" if row["service"] else "")
        + ". Rămâne valabilă?"
    )

    return await place_call(
        str(row["business_id"]),
        row["phone"],
        purpose="reminder",
        opening=opening,
    )
