"""The Analyst's own rows: threads, messages, datasets, proposals.

The API connects as service_role, which bypasses RLS, so every query here is
scoped by `business_id` by hand, as in app/repos.py.
"""

from __future__ import annotations

import json
from typing import Any

from app import db
from app.repos import _serialise


async def business(business_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        """
        select id::text as id, name, timezone, is_sandbox, analyst_enabled,
               whatsapp_phone_number_id is not null as has_whatsapp
        from businesses where id = $1
        """,
        business_id,
    )
    return dict(row) if row else None


async def create_thread(business_id: str, user_id: str | None, title: str) -> str:
    return str(
        await db.fetchval(
            "insert into analyst_threads (business_id, user_id, title) values ($1, $2, $3) returning id",
            business_id,
            user_id,
            title[:120],
        )
    )


async def thread_exists(business_id: str, thread_id: str) -> bool:
    return bool(
        await db.fetchval(
            "select exists(select 1 from analyst_threads where id = $1 and business_id = $2)",
            thread_id,
            business_id,
        )
    )


async def threads(business_id: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        select id::text as id, title, updated_at from analyst_threads
        where business_id = $1 order by updated_at desc limit $2
        """,
        business_id,
        limit,
    )
    return [{"id": r["id"], "title": r["title"], "updated_at": r["updated_at"].isoformat()} for r in rows]


async def history(thread_id: str) -> list[dict[str, Any]]:
    """Every message of the thread, exactly as it was sent and received."""
    rows = await db.fetch(
        "select role, content from analyst_messages where thread_id = $1 order by seq", thread_id
    )
    return [{"role": r["role"], "content": json.loads(r["content"])} for r in rows]


async def append_many(thread_id: str, business_id: str, rows: list[dict[str, Any]]) -> list[str]:
    """Write a turn's messages in order, in one transaction. Returns their ids."""
    ids: list[str] = []
    async with db.pool().acquire() as conn:
        async with conn.transaction():
            seq = await conn.fetchval(
                "select coalesce(max(seq), 0) from analyst_messages where thread_id = $1", thread_id
            )
            for row in rows:
                seq += 1
                ids.append(
                    str(
                        await conn.fetchval(
                            """
                            insert into analyst_messages
                              (thread_id, business_id, seq, role, content, text, ui, usage)
                            values ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8::jsonb)
                            returning id
                            """,
                            thread_id,
                            business_id,
                            seq,
                            row["role"],
                            db.json(_serialise(row["content"])),
                            row.get("text"),
                            db.json(row["ui"]) if row.get("ui") is not None else None,
                            db.json(row["usage"]) if row.get("usage") is not None else None,
                        )
                    )
                )
            await conn.execute("update analyst_threads set updated_at = now() where id = $1", thread_id)
    return ids


async def transcript(business_id: str, thread_id: str) -> list[dict[str, Any]]:
    """What the owner saw: their questions and the answers, with tables and proposals."""
    rows = await db.fetch(
        """
        select id::text as id, role, text, ui, created_at from analyst_messages
        where thread_id = $1 and business_id = $2 and text is not null
        order by seq
        """,
        thread_id,
        business_id,
    )
    feedback = {
        r["message_id"]: r["rating"]
        for r in await db.fetch(
            "select message_id::text as message_id, rating from analyst_feedback where business_id = $1 and message_id = any($2::uuid[])",
            business_id,
            [r["id"] for r in rows],
        )
    }
    out = []
    for r in rows:
        ui = json.loads(r["ui"]) if r["ui"] else []
        out.append(
            {
                "id": r["id"],
                "role": r["role"],
                "text": r["text"],
                "ui": await _fresh_proposals(business_id, ui),
                "rating": feedback.get(r["id"]),
                "created_at": r["created_at"].isoformat(),
            }
        )
    return out


async def _fresh_proposals(business_id: str, ui: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Proposal cards with their status now, not when they were written."""
    ids = [p["id"] for item in ui if item.get("kind") == "proposals" for p in item["items"]]
    if not ids:
        return ui
    current = {p["id"]: p for p in await proposals(business_id, ids)}
    return [
        {**item, "items": [current.get(p["id"], p) for p in item["items"]]} if item.get("kind") == "proposals" else item
        for item in ui
    ]


async def save_dataset(
    thread_id: str, business_id: str, title: str | None, sql: str, columns: list[str], rows: list[list[Any]], truncated: bool
) -> str:
    return str(
        await db.fetchval(
            """
            insert into analyst_datasets (thread_id, business_id, title, sql, columns, rows, row_count, truncated)
            values ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8) returning id
            """,
            thread_id,
            business_id,
            title,
            sql,
            db.json(columns),
            db.json(rows),
            len(rows),
            truncated,
        )
    )


async def dataset(business_id: str, thread_id: str, dataset_id: str) -> dict[str, Any] | None:
    row = await db.fetchrow(
        """
        select id::text as id, title, columns, rows, row_count, truncated from analyst_datasets
        where id = $1 and thread_id = $2 and business_id = $3
        """,
        dataset_id,
        thread_id,
        business_id,
    )
    if row is None:
        return None
    return {**dict(row), "columns": json.loads(row["columns"]), "rows": json.loads(row["rows"])}


async def contacts(business_id: str, ids: list[str]) -> dict[str, dict[str, Any]]:
    rows = await db.fetch(
        "select id::text as id, name, phone from contacts where business_id = $1 and id = any($2::uuid[])",
        business_id,
        ids,
    )
    return {r["id"]: dict(r) for r in rows}


async def save_proposals(thread_id: str, business_id: str, items: list[dict[str, Any]]) -> list[str]:
    ids = []
    async with db.pool().acquire() as conn:
        async with conn.transaction():
            for item in items:
                ids.append(
                    str(
                        await conn.fetchval(
                            """
                            insert into analyst_proposals (thread_id, business_id, contact_id, channel, text, reason)
                            values ($1, $2, $3, 'whatsapp', $4, $5) returning id
                            """,
                            thread_id,
                            business_id,
                            item["contact_id"],
                            item["text"],
                            item.get("reason"),
                        )
                    )
                )
    return ids


async def proposals(business_id: str, ids: list[str]) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        select p.id::text as id, p.contact_id::text as contact_id, c.name as contact_name,
               c.phone as contact_phone, p.text, p.reason, p.status
        from analyst_proposals p
        left join contacts c on c.id = p.contact_id
        where p.business_id = $1 and p.id = any($2::uuid[])
        order by p.created_at
        """,
        business_id,
        ids,
    )
    return [dict(r) for r in rows]


async def set_proposal(business_id: str, proposal_id: str, status: str, text: str | None = None) -> None:
    await db.execute(
        """
        update analyst_proposals
           set status = $3,
               text = coalesce($4, text),
               decided_at = coalesce(decided_at, now()),
               sent_at = case when $3 = 'sent' then now() else sent_at end
         where id = $1 and business_id = $2
        """,
        proposal_id,
        business_id,
        status,
        text,
    )


async def whatsapp_window_open(business_id: str, contact_id: str) -> bool:
    """Whether the contact wrote on WhatsApp in the last 24 hours (Meta's rule)."""
    return bool(
        await db.fetchval(
            """
            select exists(
              select 1 from messages m
              join conversations v on v.id = m.conversation_id
              where v.business_id = $1 and v.contact_id = $2 and v.channel = 'whatsapp'
                and m.role = 'user' and m.created_at > now() - interval '24 hours')
            """,
            business_id,
            contact_id,
        )
    )


async def rate(business_id: str, message_id: str, rating: int) -> bool:
    result = await db.execute(
        """
        insert into analyst_feedback (message_id, business_id, rating)
        select id, business_id, $3 from analyst_messages where id = $1 and business_id = $2 and role = 'assistant'
        on conflict (message_id) do update set rating = excluded.rating, created_at = now()
        """,
        message_id,
        business_id,
        rating,
    )
    return result.endswith("1")


async def questions_this_month(business_id: str) -> int:
    return int(
        await db.fetchval(
            """
            select count(*) from analyst_messages
            where business_id = $1 and role = 'user' and text is not null
              and created_at >= date_trunc('month', now())
            """,
            business_id,
        )
    )
