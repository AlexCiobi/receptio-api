"""Outbound messaging: WhatsApp, SMS, email.

One place, so an automation says "tell this person X" without knowing which
pipe it goes down. Every sender is a no-op with a log line when its provider is
unconfigured, which keeps automations testable before any account exists.
"""

from __future__ import annotations

import logging

import httpx

from app import db
from app.channels.whatsapp.client import WhatsAppClient
from app.config import settings

logger = logging.getLogger(__name__)


async def send_whatsapp(business_id: str, to: str, text: str) -> bool:
    row = await db.fetchrow(
        "select whatsapp_phone_number_id, whatsapp_token from businesses where id = $1",
        business_id,
    )
    if row is None or not row["whatsapp_phone_number_id"]:
        logger.info("[mock WhatsApp] %s: %s", to, text)
        return True
    client = WhatsAppClient(row["whatsapp_phone_number_id"], row["whatsapp_token"])
    return await client.send(to, text)


async def send_sms(to: str, text: str) -> bool:
    if not (settings.twilio_sid and settings.twilio_token and settings.twilio_from):
        logger.info("[mock SMS] %s: %s", to, text)
        return True
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_sid}/Messages.json",
            auth=(settings.twilio_sid, settings.twilio_token),
            data={"To": to, "From": settings.twilio_from, "Body": text},
        )
    if r.status_code >= 400:
        logger.error("sms failed %s: %s", r.status_code, r.text[:200])
        return False
    return True


async def send_email(to: str, subject: str, body: str) -> bool:
    if not settings.resend_api_key:
        logger.info("[mock email] %s | %s | %s", to, subject, body[:80])
        return True
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.email_from,
                "to": [to],
                "subject": subject,
                "text": body,
            },
        )
    if r.status_code >= 400:
        logger.error("email failed %s: %s", r.status_code, r.text[:200])
        return False
    return True


async def _record(
    business_id: str, contact_id: str | None, channel: str, text: str, subject: str
) -> None:
    """Keep what went out. A log line is not a record anyone can show."""
    await db.execute(
        """
        insert into outbound_messages (business_id, contact_id, channel, subject, text)
        values ($1, $2, $3, $4, $5)
        """,
        business_id,
        contact_id,
        channel,
        subject or None,
        text,
    )


async def send_whatsapp_template(
    business_id: str, to: str, parameters: list[str]
) -> bool:
    """The business's approved reminder template, with these parameters."""
    row = await db.fetchrow(
        """
        select whatsapp_phone_number_id, whatsapp_token,
               whatsapp_reminder_template, whatsapp_template_language
        from businesses where id = $1
        """,
        business_id,
    )
    if row is None or not row["whatsapp_phone_number_id"]:
        logger.info("[mock WhatsApp template] %s: %s", to, parameters)
        return True
    client = WhatsAppClient(row["whatsapp_phone_number_id"], row["whatsapp_token"])
    return await client.send_template(
        to, row["whatsapp_reminder_template"], row["whatsapp_template_language"], parameters
    )


async def reach_template(
    business_id: str,
    contact_id: str,
    parameters: list[str],
    text: str,
    subject: str = "",
) -> bool:
    """Like `reach`, for a message that may fall outside WhatsApp's 24h window.

    On WhatsApp the approved template goes out with `parameters`; on SMS and
    email `text` — the same message, rendered — goes out instead. `text` is
    also what is recorded, so the dashboard shows words, not placeholders.
    """
    row = await db.fetchrow(
        "select phone, email from contacts where id = $1 and business_id = $2",
        contact_id,
        business_id,
    )
    if row is None:
        return False
    if not row["phone"] and not row["email"]:
        logger.info("contact %s has no way to be reached", contact_id)
        await _record(business_id, contact_id, "none", text, subject)
        return False

    if row["phone"] and await send_whatsapp_template(business_id, row["phone"], parameters):
        await _record(business_id, contact_id, "whatsapp", text, subject)
        return True
    if row["phone"] and await send_sms(row["phone"], text):
        await _record(business_id, contact_id, "sms", text, subject)
        return True
    if row["email"] and await send_email(row["email"], subject or "Mesaj", text):
        await _record(business_id, contact_id, "email", text, subject)
        return True
    return False


async def reach(business_id: str, contact_id: str, text: str, subject: str = "") -> bool:
    """Send on whichever channel we actually have for this person.

    WhatsApp first because it is where the conversation already happened, then
    SMS, then email. Falling back rather than fanning out: three copies of the
    same reminder is how a helpful message becomes spam.

    Every outcome is written to `outbound_messages`, including the one where
    there was nobody to send to — that row is what tells the owner a website
    booking was made by someone who left no number.
    """
    row = await db.fetchrow(
        "select phone, email from contacts where id = $1 and business_id = $2",
        contact_id,
        business_id,
    )
    if row is None:
        return False
    if not row["phone"] and not row["email"]:
        # A website visitor who never left a number. Saying so is more useful
        # than a silent False three layers down.
        logger.info("contact %s has no way to be reached", contact_id)
        await _record(business_id, contact_id, "none", text, subject)
        return False

    if row["phone"] and await send_whatsapp(business_id, row["phone"], text):
        await _record(business_id, contact_id, "whatsapp", text, subject)
        return True
    if row["phone"] and await send_sms(row["phone"], text):
        await _record(business_id, contact_id, "sms", text, subject)
        return True
    if row["email"] and await send_email(row["email"], subject or "Mesaj", text):
        await _record(business_id, contact_id, "email", text, subject)
        return True
    return False
