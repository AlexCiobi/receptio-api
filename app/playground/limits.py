"""Spending caps. A public link with a model behind it needs a ceiling."""

from __future__ import annotations

from app import db

#: User turns per sandbox, across voice and chat. Enough to book, cancel and
#: ask a dozen questions; not enough to be somebody's free assistant.
MAX_TURNS = 60

#: Fresh sandboxes one address may create in a day.
MAX_SANDBOXES_PER_IP = 10


async def turns_used(business_id: str) -> int:
    return await db.fetchval(
        """
        select count(*) from messages m
        join conversations c on c.id = m.conversation_id
        -- Tool results are stored as user turns too, with no text. Only what the
        -- visitor typed or said counts.
        where c.business_id = $1 and m.role = 'user' and m.text is not null
        """,
        business_id,
    )


async def sandboxes_from(ip: str | None) -> int:
    if not ip:
        return 0
    return await db.fetchval(
        """
        select count(*) from businesses
        where is_sandbox and created_by_ip = $1
          and created_at > now() - interval '24 hours'
        """,
        ip,
    )
