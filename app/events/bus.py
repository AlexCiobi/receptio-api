"""Event bus.

Channels emit facts; automations react to them. The `events` table is an
outbox: a handler that throws leaves the row unprocessed and it is retried,
rather than the booking itself failing because a reminder could not be sent.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

from app import db

logger = logging.getLogger(__name__)

Handler = Callable[[str, dict], Awaitable[None]]

_handlers: dict[str, list[Handler]] = {}

MAX_ATTEMPTS = 5


def on(event_type: str):
    """Register a handler for an event type."""

    def register(fn: Handler) -> Handler:
        _handlers.setdefault(event_type, []).append(fn)
        return fn

    return register


async def emit(business_id: str, event_type: str, payload: dict) -> None:
    await db.execute(
        "insert into events (business_id, type, payload) values ($1, $2, $3::jsonb)",
        business_id,
        event_type,
        json.dumps(payload, ensure_ascii=False, default=str),
    )


async def _enabled(business_id: str, automation: str) -> dict | None:
    """An automation runs only if the business switched it on."""
    row = await db.fetchrow(
        """
        select config from automations
        where business_id = $1 and type = $2 and enabled
        """,
        business_id,
        automation,
    )
    if row is None:
        return None
    # asyncpg hands back jsonb as a string, not a dict.
    config = row["config"]
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            config = {}
    return config if isinstance(config, dict) else {}


async def is_enabled(business_id: str, automation: str) -> dict | None:
    return await _enabled(business_id, automation)


async def record_run(business_id: str, automation: str) -> None:
    """Mark that an automation did its work.

    Called after the side effect, never before: a counter that ticks up on
    intent rather than on delivery is exactly the number nobody can trust.
    """
    await db.execute(
        """
        update automations set runs = runs + 1, last_run_at = now()
        where business_id = $1 and type = $2
        """,
        business_id,
        automation,
    )


async def drain(limit: int = 20) -> int:
    """Process one batch of pending events. Returns how many were handled."""
    rows = await db.fetch(
        """
        select id, business_id, type, payload, attempts
        from events
        where processed_at is null
          and attempts < $2
          -- A reminder is written the moment the booking is made, dated for the
          -- day before the appointment. Without this line it was picked up on
          -- the very next pass, so the customer got "vă reamintim programarea de
          -- mâine" seconds after booking it.
          and coalesce(due_at, created_at) <= now()
        order by coalesce(due_at, created_at)
        limit $1
        """,
        limit,
        MAX_ATTEMPTS,
    )

    done = 0
    for row in rows:
        handlers = _handlers.get(row["type"], [])
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)

        try:
            for handler in handlers:
                await handler(str(row["business_id"]), payload)
        except Exception:
            logger.exception("event %s (%s) failed", row["id"], row["type"])
            await db.execute(
                "update events set attempts = attempts + 1, last_error = $2 where id = $1",
                row["id"],
                "handler raised",
            )
            continue

        await db.execute(
            "update events set processed_at = now() where id = $1", row["id"]
        )
        done += 1

    return done


async def run_forever(interval: float = 5.0) -> None:
    """Background worker. Started from the app lifespan."""
    logger.info("event worker started")
    while True:
        try:
            handled = await drain()
            if handled:
                logger.info("processed %s events", handled)
        except asyncio.CancelledError:
            logger.info("event worker stopped")
            raise
        except Exception:
            logger.exception("event worker loop failed")
        await asyncio.sleep(interval)
