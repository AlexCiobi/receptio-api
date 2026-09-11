"""One sandbox per visitor: a copy of a template business that expires.

A sandbox is a real row in `businesses` with a real Knowledge Base, so every
part of the product — booking, automations, RLS, the exclusion constraint —
runs against it unchanged. What makes it disposable is `expires_at` and the
`sandbox.expire` event written alongside it: when the outbox reaches that
event, the business row is deleted and the cascade takes everything with it.
"""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone

from app import db

logger = logging.getLogger(__name__)

TTL = timedelta(hours=24)
DEFAULT_CALLER = "+40700000001"

TEMPLATE_SLUGS = ("template-clinica", "template-salon", "template-restaurant", "template-service")

#: The automations a prospect should see fire. Review requests are left off:
#: they run after `appointment.completed`, which nothing in a demo emits.
ENABLED_AUTOMATIONS = ("booking_confirmation", "appointment_reminder")


async def templates() -> list[dict]:
    rows = await db.fetch(
        """
        select b.slug, b.name, b.address, b.phone,
               coalesce(
                 (select array_agg(s.name order by s.sort_order)
                  from kb_services s where s.business_id = b.id and s.active),
                 '{}'
               ) as services
        from businesses b
        where b.is_template
        order by array_position($1::text[], b.slug)
        """,
        list(TEMPLATE_SLUGS),
    )
    return [dict(r) for r in rows]


async def create(template_slug: str, caller_phone: str | None, ip: str | None) -> dict:
    """Clone a template into a fresh sandbox. Returns the new business row."""
    template = await db.fetchrow(
        "select id from businesses where slug = $1 and is_template", template_slug
    )
    if template is None:
        raise LookupError(template_slug)

    slug = f"sandbox-{secrets.token_hex(6)}"
    expires = datetime.now(timezone.utc) + TTL

    copied = "name, phone, address, email, timezone, locale, review_url"
    row = await db.fetchrow(
        f"""
        insert into businesses ({copied}, slug, is_sandbox, template_slug,
                                expires_at, created_by_ip, sandbox_caller_phone)
        select {copied}, $2, true, $3, $4, $5, $6 from businesses where id = $1
        returning id, name, phone, timezone, widget_key, expires_at, sandbox_caller_phone
        """,
        template["id"],
        slug,
        template_slug,
        expires,
        ip,
        caller_phone or DEFAULT_CALLER,
    )
    new_id = row["id"]

    await db.execute(
        """
        insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
        select $2, greeting, hours, policies, escalation_sla, emergency_keywords
        from kb_profile where business_id = $1
        """,
        template["id"],
        new_id,
    )
    await db.execute(
        """
        insert into kb_services (business_id, name, description, duration_min, price_display, active, sort_order)
        select $2, name, description, duration_min, price_display, active, sort_order
        from kb_services where business_id = $1
        """,
        template["id"],
        new_id,
    )
    await db.execute(
        """
        insert into kb_staff (business_id, name, role, specialties, active)
        select $2, name, role, specialties, active
        from kb_staff where business_id = $1
        """,
        template["id"],
        new_id,
    )
    await db.execute(
        """
        insert into kb_faqs (business_id, question, answer, category, active, sort_order)
        select $2, question, answer, category, active, sort_order
        from kb_faqs where business_id = $1
        """,
        template["id"],
        new_id,
    )

    # The insert trigger seeded the rows switched off, as for any business.
    await db.execute(
        "update automations set enabled = true where business_id = $1 and type = any($2::text[])",
        new_id,
        list(ENABLED_AUTOMATIONS),
    )

    # Future-dated, like a reminder: the outbox deletes it when the time comes,
    # and a restart in between loses nothing.
    await db.execute(
        """
        insert into events (business_id, type, payload, due_at)
        values ($1, 'sandbox.expire', '{}'::jsonb, $2)
        """,
        new_id,
        expires,
    )

    logger.info("sandbox %s created from %s", slug, template_slug)
    return dict(row)


async def by_key(sandbox_key: str):
    """The live sandbox for a key, or None if there is none or it has expired."""
    return await db.fetchrow(
        """
        select id, name, phone, timezone, expires_at, template_slug, sandbox_caller_phone
        from businesses
        where widget_key = $1 and is_sandbox and expires_at > now()
        """,
        sandbox_key,
    )


async def reset(business_id: str) -> None:
    """Wipe what the visitor did; keep what the business knows."""
    for table in ("outbound_messages", "appointments", "conversations", "contacts"):
        await db.execute(f"delete from {table} where business_id = $1", business_id)
    # Pending reminders for appointments that no longer exist. The expiry
    # event stays: the sandbox itself is still alive.
    await db.execute(
        "delete from events where business_id = $1 and type <> 'sandbox.expire'",
        business_id,
    )


async def state(business_id: str) -> dict:
    """What the live panel shows: the diary, and what the customer was sent."""
    appointments = await db.fetch(
        """
        select a.id, a.starts_at, a.ends_at, a.status, a.source_channel,
          c.name as contact_name, c.phone as contact_phone, s.name as service, t.name as staff
        from appointments a join contacts c on c.id = a.contact_id
        left join kb_services s on s.id = a.service_id left join kb_staff t on t.id = a.staff_id
        where a.business_id = $1 order by a.starts_at
        """,
        business_id,
    )
    messages = await db.fetch(
        """
        select m.id, m.channel, m.subject, m.text, m.sent_at, c.phone as to_phone
        from outbound_messages m
        left join contacts c on c.id = m.contact_id
        where m.business_id = $1
        order by m.sent_at
        """,
        business_id,
    )
    pending = await db.fetch(
        """
        select e.id, e.type, e.due_at, a.starts_at
        from events e
        left join appointments a on a.id = (e.payload->>'appointment_id')::uuid
        where e.business_id = $1
          and e.processed_at is null
          and e.type = 'appointment.reminder_due'
        order by e.due_at
        """,
        business_id,
    )
    return {
        "appointments": [dict(r) for r in appointments],
        "messages": [dict(r) for r in messages],
        "pending": [dict(r) for r in pending],
    }


async def purge_expired() -> int:
    """Belt to the outbox's braces: whatever expired while the host slept."""
    result = await db.execute(
        "delete from businesses where is_sandbox and expires_at < now()"
    )
    # asyncpg returns "DELETE n".
    try:
        return int(result.split()[-1])
    except (ValueError, IndexError):
        return 0
