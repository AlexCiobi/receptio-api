"""Postgres connection pool.

The service connects as `service_role`, which bypasses RLS, so every query in
`app/repos` must scope by `business_id` itself. RLS is the dashboard's
protection, not the backend's.
"""

from __future__ import annotations

import logging
from typing import Any

import asyncpg

from app.config import settings

logger = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None


async def connect() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is not set")
        _pool = await asyncpg.create_pool(
            settings.database_url,
            min_size=1,
            max_size=8,
            command_timeout=20,
            # Supabase's pooler does not support prepared statements.
            statement_cache_size=0,
        )
        logger.info("postgres pool ready")
    return _pool


async def disconnect() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("database pool not started")
    return _pool


async def fetch(query: str, *args: Any) -> list[asyncpg.Record]:
    async with pool().acquire() as c:
        return await c.fetch(query, *args)


async def fetchrow(query: str, *args: Any) -> asyncpg.Record | None:
    async with pool().acquire() as c:
        return await c.fetchrow(query, *args)


async def fetchval(query: str, *args: Any) -> Any:
    async with pool().acquire() as c:
        return await c.fetchval(query, *args)


async def execute(query: str, *args: Any) -> str:
    async with pool().acquire() as c:
        return await c.execute(query, *args)


def json(value: Any) -> str:
    """Serialise a dict for a jsonb parameter."""
    import json as _json

    return _json.dumps(value, ensure_ascii=False, default=str)
