"""Sandbox deletion, as an outbox handler."""

from __future__ import annotations

import logging

from app import db
from app.events import bus

logger = logging.getLogger(__name__)


@bus.on("sandbox.expire")
async def expire(business_id: str, payload: dict) -> None:
    # `is_sandbox` in the predicate is the guard: this handler can never delete
    # a real business, whatever ends up in the events table.
    await db.execute("delete from businesses where id = $1 and is_sandbox", business_id)
    logger.info("sandbox %s expired and deleted", business_id)
