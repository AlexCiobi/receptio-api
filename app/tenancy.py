"""Creating a business, and giving it a Knowledge Base to start from.

Two callers, one piece of code: the playground clones a template into a
sandbox for a visitor, and `scripts/onboard.py` creates a real client. Both
copy the same four tables the same way; a column added to `kb_services` gets
copied for both or for neither.
"""

from __future__ import annotations

import secrets

from app import db

KB_TABLES: dict[str, str] = {
    "kb_profile": "greeting, hours, policies, escalation_sla, emergency_keywords",
    "kb_services": "name, description, duration_min, price_display, active, sort_order",
    "kb_staff": "name, role, specialties, active",
    "kb_faqs": "question, answer, category, active, sort_order",
}


async def copy_knowledge_base(source_id: str, target_id: str) -> None:
    """Copy the structured KB of one business onto another (documents excluded)."""
    for table, columns in KB_TABLES.items():
        await db.execute(
            f"insert into {table} (business_id, {columns}) select $2, {columns} from {table} where business_id = $1",
            source_id,
            target_id,
        )


async def template_id(slug: str) -> str | None:
    return await db.fetchval("select id from businesses where slug = $1 and is_template", slug)


def slugify(name: str) -> str:
    out = []
    for ch in name.lower():
        if ch.isalnum() and ch.isascii():
            out.append(ch)
        elif ch in "ăâ":
            out.append("a")
        elif ch == "î":
            out.append("i")
        elif ch in "șş":
            out.append("s")
        elif ch in "țţ":
            out.append("t")
        elif ch in " -_./":
            out.append("-")
    slug = "-".join(part for part in "".join(out).split("-") if part)
    return slug or f"afacere-{secrets.token_hex(3)}"
