"""Automations, as handlers on the event bus.

Each is opt-in per business via the `automations` table, so a client who does
not want review requests simply never has that row enabled. Adding a new
automation means adding a handler here — no change to any channel.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from app import db, notify
from app.events import bus

logger = logging.getLogger(__name__)


async def _business(business_id: str):
    return await db.fetchrow(
        """
        select name, phone, timezone, review_url,
               escalation_phone, escalation_email
        from businesses where id = $1
        """,
        business_id,
    )


async def _appointment(appointment_id: str):
    return await db.fetchrow(
        """
        select a.id, a.starts_at, a.contact_id, a.business_id,
               c.name as contact_name, s.name as service, t.name as staff
        from appointments a
        join contacts c on c.id = a.contact_id
        left join kb_services s on s.id = a.service_id
        left join kb_staff t on t.id = a.staff_id
        where a.id = $1
        """,
        appointment_id,
    )


#: The WhatsApp template every client registers with Meta under the name in
#: `businesses.whatsapp_reminder_template` (category: utility, language: ro).
#: Meta's placeholders are {{1}}…{{4}}; this is the same body with named
#: fields, used to render the SMS/email fallback and the dashboard record.
#: Keep the two in step: the parameters are sent positionally.
REMINDER_TEMPLATE_BODY = (
    "Bună ziua! Vă reamintim programarea la {name} pe {date}, ora {time}. "
    "Dacă nu mai puteți ajunge, vă rugăm să ne anunțați la {phone}. Vă mulțumim!"
)

#: Nobody wants a reminder at two in the morning. A message can be read later,
#: which is why reminders go out as messages: outbound calls were built once
#: (app/voice/outbound.py, removed 22 Sept 2026, in git history) and dropped —
#: WhatsApp costs a fraction, and the customer can cancel in the same thread.
QUIET_START, QUIET_END = time(8, 0), time(21, 0)


def _next_sending_time(now: datetime, tz: str) -> datetime | None:
    """When this message may go out, or None if it may go now.

    The outbox does not guarantee a handler runs at the moment the event falls
    due; it runs on the next pass of the worker. On a host that sleeps when idle
    that pass can be hours late and land in the middle of the night, so lateness
    is deferred to the morning rather than delivered at whatever hour the
    service happened to wake up.
    """
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    if QUIET_START <= local.time() <= QUIET_END:
        return None

    morning = local.replace(
        hour=QUIET_START.hour, minute=QUIET_START.minute, second=0, microsecond=0
    )
    if local.time() > QUIET_END:
        morning += timedelta(days=1)
    return morning.astimezone(now.tzinfo)


@bus.on("booking.created")
async def confirm_booking(business_id: str, payload: dict) -> None:
    """Tell the customer the appointment is in the diary."""
    config = await bus.is_enabled(business_id, "booking_confirmation")
    if config is None:
        return

    appointment = await _appointment(payload["appointment_id"])
    business = await _business(business_id)
    if appointment is None or business is None:
        return

    local = appointment["starts_at"].astimezone(ZoneInfo(business["timezone"]))
    parts = [
        f"Programarea la {business['name']} este confirmată:",
        f"{local:%d.%m.%Y}, ora {local:%H:%M}",
    ]
    if appointment["service"]:
        parts.append(f"Serviciu: {appointment['service']}")
    if appointment["staff"]:
        parts.append(f"Cu: {appointment['staff']}")
    if business["phone"]:
        parts.append(f"Pentru modificări: {business['phone']}")

    await notify.reach(
        business_id,
        str(appointment["contact_id"]),
        "\n".join(parts),
        subject=f"Confirmare programare — {business['name']}",
    )
    await bus.record_run(business_id, "booking_confirmation")


@bus.on("booking.created")
async def schedule_reminder(business_id: str, payload: dict) -> None:
    """Queue a reminder for the day before.

    Written as a future-dated event rather than a sleeping task, so a restart
    does not lose it.
    """
    config = await bus.is_enabled(business_id, "appointment_reminder")
    if config is None:
        return

    appointment = await _appointment(payload["appointment_id"])
    if appointment is None:
        return

    hours_before = int(config.get("hours_before", 24))
    due = appointment["starts_at"] - timedelta(hours=hours_before)
    if due <= datetime.now(due.tzinfo):
        return  # booked inside the reminder window; nothing to remind about

    await db.execute(
        """
        insert into events (business_id, type, payload, due_at)
        values ($1, 'appointment.reminder_due', $2::jsonb, $3)
        """,
        business_id,
        db.json({"appointment_id": payload["appointment_id"]}),
        due,
    )


@bus.on("appointment.reminder_due")
async def send_reminder(business_id: str, payload: dict) -> None:
    appointment = await _appointment(payload["appointment_id"])
    business = await _business(business_id)
    if appointment is None or business is None:
        return

    status = await db.fetchval(
        "select status from appointments where id = $1", appointment["id"]
    )
    if status != "confirmed":
        return  # cancelled since; reminding would be worse than silence

    now = datetime.now(appointment["starts_at"].tzinfo)
    if appointment["starts_at"] <= now:
        return  # the appointment has already started; a reminder now is noise

    later = _next_sending_time(now, business["timezone"])
    if later is not None and later < appointment["starts_at"]:
        # Too late at night to send, and there is still morning left before the
        # appointment: hand it back to the outbox instead of waking someone up.
        await db.execute(
            """
            insert into events (business_id, type, payload, due_at)
            values ($1, 'appointment.reminder_due', $2::jsonb, $3)
            """,
            business_id,
            db.json({"appointment_id": payload["appointment_id"]}),
            later,
        )
        return

    local = appointment["starts_at"].astimezone(ZoneInfo(business["timezone"]))
    # The day before is outside WhatsApp's 24-hour window, so this goes as
    # the approved template — see REMINDER_TEMPLATE_BODY for the text the
    # client registers with Meta. The parameters here fill its placeholders,
    # in order; `text` is the same message for SMS, email and the record.
    contact_phone = business["phone"] or ""
    await notify.reach_template(
        business_id,
        str(appointment["contact_id"]),
        [business["name"], f"{local:%d.%m.%Y}", f"{local:%H:%M}", contact_phone],
        REMINDER_TEMPLATE_BODY.format(
            name=business["name"], date=f"{local:%d.%m.%Y}", time=f"{local:%H:%M}", phone=contact_phone
        ),
        subject=f"Reminder — {business['name']}",
    )
    await bus.record_run(business_id, "appointment_reminder")


@bus.on("appointment.completed")
async def request_review(business_id: str, payload: dict) -> None:
    """Ask for a review after the visit, once, and not immediately."""
    config = await bus.is_enabled(business_id, "review_request")
    if config is None:
        return

    business = await _business(business_id)
    if business is None or not business["review_url"]:
        return

    already = await db.fetchval(
        """
        select 1 from events
        where business_id = $1 and type = 'review.requested'
          and payload->>'contact_id' = $2
          and created_at > now() - interval '90 days'
        limit 1
        """,
        business_id,
        payload["contact_id"],
    )
    if already:
        return  # asking the same person every visit is how you lose them

    await notify.reach(
        business_id,
        payload["contact_id"],
        f"Mulțumim că ați ales {business['name']}. "
        f"Dacă aveți un minut, o recenzie ne ajută mult: {business['review_url']}",
        subject="Cum a fost?",
    )
    await bus.emit(business_id, "review.requested", {"contact_id": payload["contact_id"]})
    await bus.record_run(business_id, "review_request")


@bus.on("booking.cancelled")
async def notify_cancellation(business_id: str, payload: dict) -> None:
    config = await bus.is_enabled(business_id, "booking_confirmation")
    if config is None:
        return

    appointment = await _appointment(payload["appointment_id"])
    business = await _business(business_id)
    if appointment is None or business is None:
        return

    await notify.reach(
        business_id,
        str(appointment["contact_id"]),
        f"Programarea de la {business['name']} a fost anulată. "
        "Ne puteți contacta oricând pentru una nouă.",
        subject="Programare anulată",
    )
    await bus.record_run(business_id, "booking_confirmation")


@bus.on("call.escalated")
async def alert_owner(business_id: str, payload: dict) -> None:
    """Tell the business a human is needed, while it still matters.

    Sent to the escalation contact set in Setări, not to the number printed on
    the door: in a clinic that one rings at the reception desk which is already
    busy with the person standing in front of it.
    """
    business = await _business(business_id)
    if business is None:
        return

    text = (
        "Un client are nevoie de cineva. "
        f"Motiv: {payload.get('reason', 'nespecificat')}. "
        f"Telefon: {payload.get('contact_phone', 'necunoscut')}"
    )

    phone = business["escalation_phone"] or business["phone"]
    if phone:
        await notify.send_whatsapp(business_id, phone, text)
    if business["escalation_email"]:
        await notify.send_email(
            business["escalation_email"], f"Escaladare — {business['name']}", text
        )
