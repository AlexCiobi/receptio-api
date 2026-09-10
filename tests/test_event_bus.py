"""The outbox must not run tomorrow's work today.

`schedule_reminder` writes the reminder as a future-dated event, which is what
makes it survive a restart. That only works if the reader honours the date:
`drain` selected every unprocessed row regardless of `due_at`, so the reminder
went out seconds after the booking — "vă reamintim programarea de mâine",
sent while the customer was still in the conversation.

This asserts the query keeps its date guard. It is a text assertion, and it
proves less than the run against the real database that found the bug; what it
protects against is the same shape of mistake — a column added to the schema,
written by one side, and quietly never read by the other.
"""

from __future__ import annotations

import pytest

from app import db
from app.events import bus


@pytest.fixture()
def captured_sql(monkeypatch) -> list[str]:
    statements: list[str] = []

    async def fake_fetch(query: str, *args):
        statements.append(query)
        return []

    monkeypatch.setattr(db, "fetch", fake_fetch)
    return statements


@pytest.mark.anyio
async def test_drain_filters_on_due_at(captured_sql: list[str]) -> None:
    await bus.drain()

    assert captured_sql, "drain did not query at all"
    query = captured_sql[0]
    assert "due_at" in query, "an event dated for tomorrow would run right now"
    assert "coalesce(due_at, created_at) <=" in query
    # Same expression the partial index in migration 0002 is built on; ordering
    # by anything else makes that index useless.
    assert "order by coalesce(due_at, created_at)" in query


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"
