"""Running the Analyst's SQL inside the walls of migrations/0019_analyst.sql."""

from __future__ import annotations

import datetime as dt
import decimal
import uuid
from dataclasses import dataclass
from typing import Any

from app import db
from app.analyst.sql_guard import MAX_ROWS, check

#: A query that takes longer is stopped by Postgres, not by us.
STATEMENT_TIMEOUT = "8s"


@dataclass
class Result:
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool


async def run_readonly(business_id: str, sql: str) -> Result:
    """One checked SELECT, as `receptio_analyst`, over one business's rows.

    `business_id` comes from the dashboard session, never from the model.
    Raises `sql_guard.Rejected` for a query that may not run and asyncpg's
    errors for one Postgres refused; the caller tells the model either way.
    """
    query = check(sql)
    async with db.pool().acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute("select set_config('analyst.business_id', $1, true)", str(business_id))
            await conn.execute(f"set local statement_timeout = '{STATEMENT_TIMEOUT}'")
            await conn.execute("set local search_path = analyst")
            await conn.execute("set local role receptio_analyst")
            stmt = await conn.prepare(query)
            columns = [a.name for a in stmt.get_attributes()]
            records = await stmt.fetch()
    rows = [[plain(v) for v in r] for r in records[:MAX_ROWS]]
    return Result(sql=query, columns=columns, rows=rows, truncated=len(records) > MAX_ROWS)


def plain(value: Any) -> Any:
    """A Postgres value as something JSON can carry and a person can read."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, decimal.Decimal):
        return float(round(value, 4)) if value.is_finite() else None
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return _interval(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    return str(value)


def _interval(value: dt.timedelta) -> str:
    days, seconds = value.days, value.seconds
    hours, minutes = seconds // 3600, (seconds % 3600) // 60
    parts = []
    if days:
        parts.append(f"{days} zile")
    if hours:
        parts.append(f"{hours} h")
    if minutes or not parts:
        parts.append(f"{minutes} min")
    return " ".join(parts)
