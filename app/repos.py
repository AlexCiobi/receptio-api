"""Postgres implementations of the ports the orchestrator depends on.

Every query scopes by `business_id` explicitly: the service connects as
`service_role` and so bypasses RLS. One tenant's data must never be reachable
from another tenant's conversation, and here that is the query's job.
"""

from __future__ import annotations

import asyncio
import time

import asyncpg
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from app import db
from app.booking.base import BookingResult, Slot
from app.models.conversation import ChannelContext
from app.models.kb import Faq, KnowledgeBase, Policies, Service, StaffMember

logger = logging.getLogger(__name__)


class BusinessRepo:
    """Tenant lookup. `phone_number_id` is how an inbound WhatsApp call routes."""

    async def by_whatsapp_phone_number_id(self, phone_number_id: str):
        return await db.fetchrow(
            """
            select id, slug, name, whatsapp_token
            from businesses
            where whatsapp_phone_number_id = $1
            """,
            phone_number_id,
        )

    async def by_voice_number(self, number: str):
        """Route an inbound call by the number that was dialled."""
        return await db.fetchrow(
            """
            select id, slug, name from businesses
            where voice_number = $1 or vapi_phone_number_id = $1
            """,
            number,
        )

    async def by_widget_key(self, key: str):
        return await db.fetchrow(
            "select id, slug, name from businesses where widget_key = $1", key
        )


class DedupRepo:
    """Have we already handled this provider message id?

    Meta retries a webhook it thinks was slow, and the retry carries the same
    message id. One row per id, with a timestamp so old ones can be swept.
    """

    async def seen(self, provider_message_id: str) -> bool:
        inserted = await db.fetchval(
            """
            insert into inbound_dedup (provider_message_id) values ($1)
            on conflict (provider_message_id) do nothing
            returning 1
            """,
            provider_message_id,
        )
        return inserted is None


class KnowledgeBaseRepo:
    """Assembles the single source of truth every channel reads from."""

    #: A Knowledge Base changes when the owner edits it, which is rarely; it
    #: is read on every turn of every conversation. Fifteen seconds of
    #: staleness is invisible to a caller; the round trips are not.
    TTL_S = 15.0

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, KnowledgeBase]] = {}

    async def get(self, business_id: str) -> KnowledgeBase:
        hit = self._cache.get(business_id)
        if hit and time.monotonic() - hit[0] < self.TTL_S:
            return hit[1]
        kb = await self._load(business_id)
        self._cache[business_id] = (time.monotonic(), kb)
        return kb

    async def _load(self, business_id: str) -> KnowledgeBase:
        # Six independent reads, issued together: from a laptop in Bucharest to
        # the database in Frankfurt they took 0.7s in series, on every turn of
        # every conversation. The caller on the phone hears each of those.
        biz, profile, services, staff, faqs, has_docs = await asyncio.gather(
            db.fetchrow(
                """
                select id, name, phone, address, email, timezone, locale
                from businesses where id = $1
                """,
                business_id,
            ),
            db.fetchrow(
                """
                select greeting, hours, policies, escalation_sla, emergency_keywords
                from kb_profile where business_id = $1
                """,
                business_id,
            ),
            db.fetch(
                """
                select id, name, description, duration_min, price_display
                from kb_services
                where business_id = $1 and active
                order by sort_order, name
                """,
                business_id,
            ),
            db.fetch(
                """
                select id, name, role, specialties
                from kb_staff where business_id = $1 and active order by name
                """,
                business_id,
            ),
            db.fetch(
                """
                select question, answer, category
                from kb_faqs where business_id = $1 and active order by sort_order
                """,
                business_id,
            ),
            db.fetchval(
                "select 1 from kb_chunks where business_id = $1 limit 1", business_id
            ),
        )
        if biz is None:
            raise LookupError(f"unknown business {business_id}")
        has_docs = bool(has_docs)

        raw_policies = _as_dict(profile["policies"] if profile else None)

        return KnowledgeBase(
            business_id=str(biz["id"]),
            name=biz["name"],
            phone=biz["phone"],
            address=biz["address"],
            email=biz["email"],
            timezone=biz["timezone"],
            locale=biz["locale"],
            greeting=profile["greeting"] if profile else None,
            hours=_as_dict(profile["hours"] if profile else None),
            services=[
                Service(
                    id=str(s["id"]),
                    name=s["name"],
                    description=s["description"],
                    duration_min=s["duration_min"],
                    price_display=s["price_display"],
                )
                for s in services
            ],
            staff=[
                StaffMember(
                    id=str(m["id"]),
                    name=m["name"],
                    role=m["role"],
                    specialties=list(m["specialties"] or []),
                )
                for m in staff
            ],
            faqs=[
                Faq(question=f["question"], answer=f["answer"], category=f["category"])
                for f in faqs
            ],
            policies=Policies(
                cancellation=raw_policies.get("cancellation"),
                deposit=raw_policies.get("deposit"),
                late_arrival=raw_policies.get("late_arrival"),
                other={
                    k: v
                    for k, v in raw_policies.items()
                    if k not in {"cancellation", "deposit", "late_arrival"}
                    and isinstance(v, str)
                },
            ),
            escalation_sla=profile["escalation_sla"] if profile else None,
            emergency_keywords=list(
                (profile["emergency_keywords"] if profile else None) or []
            ),
            has_documents=has_docs,
        )


class RetrievalRepo:
    """Lexical search over indexed documents.

    Romanian full-text search rather than embeddings: for the handful of policy
    pages a clinic has, it is adequate, needs no embedding vendor, and the
    `kb_chunks.embedding` column is already there when it stops being enough.
    """

    async def search(self, business_id: str, query: str) -> list[dict[str, Any]]:
        rows = await db.fetch(
            """
            select c.content,
                   d.title,
                   ts_rank(c.content_tsv, plainto_tsquery('romanian', $2)) as rank
            from kb_chunks c
            join kb_documents d on d.id = c.document_id
            where c.business_id = $1
              and c.content_tsv @@ plainto_tsquery('romanian', $2)
            order by rank desc
            limit 4
            """,
            business_id,
            query,
        )
        return [
            {"title": r["title"], "content": r["content"][:900]} for r in rows
        ]


class ConversationRepo:
    """Conversation history, stored as full Anthropic content blocks.

    The demo persisted only prose, so the model had no memory that a tool had
    run and would happily book the same slot twice.
    """

    MAX_TURNS = 24
    #: Older messages are a past conversation. On 28 Oct (a Wednesday) the
    #: model answered "Mâine, sâmbătă, avem ore libere" copied from Friday's
    #: messages, without looking at the diary: nothing in the history says
    #: when a line was written.
    MAX_AGE_HOURS = 12

    async def _conversation_id(self, ctx: ChannelContext) -> str:
        row = await db.fetchrow(
            """
            insert into conversations (business_id, channel, external_key, contact_id)
            values ($1, $2, $3, $4)
            on conflict (business_id, channel, external_key) do update
              set last_active_at = now(),
                  contact_id = coalesce(conversations.contact_id, excluded.contact_id)
            returning id
            """,
            ctx.business_id,
            str(ctx.channel),
            ctx.conversation_key,
            ctx.contact_id,
        )
        return str(row["id"])

    async def history(self, ctx: ChannelContext) -> list[dict[str, Any]]:
        cid = await self._conversation_id(ctx)
        rows = await db.fetch(
            """
            select role, content from messages
            where conversation_id = $1
              and created_at > now() - make_interval(hours => $3)
            order by created_at desc, id desc
            limit $2
            """,
            cid,
            self.MAX_TURNS,
            self.MAX_AGE_HOURS,
        )
        return repair_history(
            [{"role": r["role"], "content": _as_json(r["content"])} for r in reversed(rows)]
        )

    async def append(
        self,
        ctx: ChannelContext,
        role: str,
        content: Any,
        text: str | None = None,
    ) -> None:
        cid = await self._conversation_id(ctx)
        payload = _serialise(content)

        await db.execute(
            """
            insert into messages (conversation_id, role, content, text)
            values ($1, $2, $3::jsonb, $4)
            """,
            cid,
            role,
            json.dumps(payload, ensure_ascii=False),
            text if text is not None else (content if isinstance(content, str) else None),
        )

    async def mark_escalated(self, ctx: ChannelContext) -> None:
        await db.execute(
            """
            update conversations set escalated_at = now()
            where business_id = $1 and channel = $2 and external_key = $3
            """,
            ctx.business_id,
            str(ctx.channel),
            ctx.conversation_key,
        )


#: A phone number as a person would type it, in any of the shapes Romanians use.
#: Deliberately loose — this decides which column a value goes in, not whether a
#: message will be delivered.
_PHONE = re.compile(r"^[+0-9][0-9 ().-]{5,}$")


def _as_phone(value: str | None) -> str | None:
    if value and _PHONE.match(value.strip()):
        return value.strip()
    return None


class ContactRepo:
    async def name_for(self, business_id: str, phone: str | None) -> str | None:
        """The name on file for this number, if the person is known."""
        number = _as_phone(phone)
        if not number:
            return None
        return await db.fetchval(
            "select name from contacts where business_id = $1 and phone = $2 and name is not null",
            business_id,
            number,
        )

    async def upcoming(self, business_id: str, phone: str | None) -> list:
        """This number's confirmed appointments still ahead, whichever channel booked them."""
        number = _as_phone(phone)
        if not number:
            return []
        return await db.fetch(
            """
            select a.id, a.starts_at, t.name as staff_name, s.name as service_name
            from appointments a
            join contacts ct on ct.id = a.contact_id
            left join kb_staff t on t.id = a.staff_id
            left join kb_services s on s.id = a.service_id
            where a.business_id = $1 and ct.phone = $2 and a.status = 'confirmed' and a.starts_at > now()
            order by a.starts_at
            limit 5
            """,
            business_id,
            number,
        )

    async def ensure(
        self, ctx: ChannelContext, name: str | None, phone: str | None = None
    ) -> str:
        """Find or create the person we are talking to.

        Identity and reachability are separate. On WhatsApp and voice the channel
        knows the number, so both are the same value. On the website it knows
        only a session id, which is enough to recognise someone across a
        conversation and useless for sending them anything — so it goes in
        `channel_key`, and `phone` stays empty until they give us one.
        """
        number = _as_phone(phone) or _as_phone(ctx.contact_phone)
        channel_key = None if number else ctx.conversation_key

        if number:
            # The same session may already be a contact without a number — a
            # website visitor who asked something before booking. Give that row
            # the number rather than inserting a second one that would collide
            # on channel_key.
            row = await db.fetchrow(
                """
                update contacts set phone = $3, name = coalesce($2, name)
                where business_id = $1 and channel_key = $4 and phone is null
                  and not exists (select 1 from contacts where business_id = $1 and phone = $3)
                returning id
                """,
                ctx.business_id,
                name or ctx.contact_name,
                number,
                ctx.conversation_key,
            )
        if number and row is None:
            row = await db.fetchrow(
                """
                insert into contacts (business_id, name, phone, channel_key)
                values ($1, $2, $3, $4)
                on conflict (business_id, phone) do update
                  set name = coalesce(excluded.name, contacts.name),
                      channel_key = coalesce(contacts.channel_key, excluded.channel_key)
                returning id
                """,
                ctx.business_id,
                name or ctx.contact_name,
                number,
                ctx.conversation_key,
            )
        elif not number:
            row = await db.fetchrow(
                """
                insert into contacts (business_id, name, channel_key)
                values ($1, $2, $3)
                -- The unique index is partial, and Postgres will only infer it
                -- when the predicate is repeated here. Without it: "no unique
                -- or exclusion constraint matching the ON CONFLICT
                -- specification", on every website visitor without a number.
                on conflict (business_id, channel_key) where channel_key is not null do update
                  set name = coalesce(excluded.name, contacts.name)
                returning id
                """,
                ctx.business_id,
                name or ctx.contact_name,
                channel_key,
            )
        contact_id = str(row["id"])

        await db.execute(
            """
            update conversations set contact_id = $4
            where business_id = $1 and channel = $2 and external_key = $3
            """,
            ctx.business_id,
            str(ctx.channel),
            ctx.conversation_key,
            contact_id,
        )
        return contact_id


_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


class CallRepo:
    """Call records, written when Vapi reports a finished call."""

    async def record(
        self,
        business_id: str,
        vapi_call_id: str | None,
        from_number: str | None,
        transcript: str | None,
        summary: str | None,
        outcome: str | None,
        duration_s: int | None,
        recording_url: str | None,
    ) -> None:
        await db.execute(
            """
            insert into calls
              (business_id, vapi_call_id, from_number, transcript, summary,
               outcome, duration_s, recording_url)
            values ($1, $2, $3, $4, $5, $6, $7, $8)
            on conflict (vapi_call_id) do update set
              transcript = excluded.transcript,
              summary = excluded.summary,
              outcome = excluded.outcome,
              duration_s = excluded.duration_s,
              recording_url = excluded.recording_url
            """,
            business_id,
            vapi_call_id,
            from_number,
            transcript,
            summary,
            outcome,
            duration_s,
            recording_url,
        )


class InternalBooking:
    """The built-in scheduler.

    Slots come from the business's own opening hours; the database's exclusion
    constraint is what actually prevents a double booking, so two channels
    racing for the same interval cannot both win.
    """

    DEFAULT_MINUTES = 30

    async def _staff_id(self, business_id: str, ref: str | None) -> str | None:
        """Accept either an id or a name.

        The model sees staff by name in the slot list, so it passes a name back
        far more often than an id. Rejecting that as a bad UUID made every
        booking fail.
        """
        if not ref:
            return None
        if _UUID.match(ref):
            return ref
        return await db.fetchval(
            """
            select id from kb_staff
            where business_id = $1 and active and name ilike $2
            order by name limit 1
            """,
            business_id,
            f"%{ref.strip()}%",
        )

    async def _hours(self, business_id: str) -> dict[str, str]:
        raw = await db.fetchval(
            "select hours from kb_profile where business_id = $1", business_id
        )
        return _as_dict(raw)

    async def find_slots(
        self,
        business_id: str,
        service_id: str | None,
        earliest: datetime,
        limit: int = 8,
    ) -> list[Slot]:
        minutes = self.DEFAULT_MINUTES
        if service_id:
            got = await db.fetchval(
                "select duration_min from kb_services where id = $1 and business_id = $2",
                service_id,
                business_id,
            )
            minutes = got or minutes

        staff = await db.fetch(
            "select id, name, role, specialties from kb_staff where business_id = $1 and active order by name",
            business_id,
        )
        if service_id:
            service_name = await db.fetchval(
                "select name from kb_services where id = $1 and business_id = $2", service_id, business_id
            )
            staff = rank_staff(staff, service_name or "")
        taken = await db.fetch(
            """
            select staff_id, starts_at, ends_at from appointments
            where business_id = $1 and status = 'confirmed' and ends_at > $2
            """,
            business_id,
            earliest,
        )

        busy: dict[str | None, list[tuple[datetime, datetime]]] = {}
        for t in taken:
            busy.setdefault(str(t["staff_id"]) if t["staff_id"] else None, []).append(
                (t["starts_at"], t["ends_at"])
            )

        hours = await self._hours(business_id)
        out: list[Slot] = []

        # Walk forward in 30-minute steps across the next week.
        cursor = _ceil_to_half_hour(earliest)
        end_of_search = earliest + timedelta(days=7)

        while cursor < end_of_search and len(out) < limit:
            if _within_hours(cursor, hours):
                finish = cursor + timedelta(minutes=minutes)
                for member in staff or [None]:
                    sid = str(member["id"]) if member else None
                    clash = any(
                        cursor < b_end and finish > b_start
                        for b_start, b_end in busy.get(sid, [])
                    )
                    if not clash:
                        out.append(
                            Slot(
                                starts_at=cursor,
                                ends_at=finish,
                                staff_id=sid,
                                staff_name=member["name"] if member else None,
                            )
                        )
                        break
            cursor += timedelta(minutes=30)

        return out

    async def book(
        self,
        business_id: str,
        contact_id: str,
        service_id: str | None,
        starts_at: datetime,
        staff_id: str | None = None,
        source_channel: str = "manual",
    ) -> BookingResult:
        minutes = self.DEFAULT_MINUTES
        if service_id:
            got = await db.fetchval(
                "select duration_min from kb_services where id = $1 and business_id = $2",
                service_id,
                business_id,
            )
            minutes = got or minutes

        staff_id = requested = await self._staff_id(business_id, staff_id)

        if staff_id is None:
            staff_id = await db.fetchval(
                """
                select id from kb_staff
                where business_id = $1 and active
                  and id not in (
                    select staff_id from appointments
                    where business_id = $1 and status = 'confirmed'
                      and staff_id is not null
                      and tstzrange(starts_at, ends_at) && tstzrange($2, $3)
                  )
                order by name limit 1
                """,
                business_id,
                starts_at,
                starts_at + timedelta(minutes=minutes),
            )

        try:
            row = await db.fetchrow(
                """
                insert into appointments
                  (business_id, contact_id, service_id, staff_id, starts_at, ends_at, source_channel)
                values ($1, $2, $3, $4, $5, $6, $7)
                returning id, starts_at
                """,
                business_id,
                contact_id,
                service_id,
                staff_id,
                starts_at,
                starts_at + timedelta(minutes=minutes),
                source_channel,
            )
        except asyncpg.exceptions.ExclusionViolationError:
            return BookingResult(
                ok=False, reason="Intervalul tocmai a fost ocupat. Propune altul."
            )
        except asyncpg.exceptions.UniqueViolationError:
            # This person already holds this exact time. The model sometimes
            # calls book twice in one turn; the second call must not become a
            # second appointment, and must not read as a failure either — it is
            # the same booking, so hand back the one that exists.
            existing = await db.fetchrow(
                """
                select a.id, a.starts_at, a.staff_id, t.name as staff_name
                from appointments a left join kb_staff t on t.id = a.staff_id
                where a.business_id = $1 and a.contact_id = $2
                  and a.starts_at = $3 and a.status = 'confirmed'
                """,
                business_id,
                contact_id,
                starts_at,
            )
            if existing is None:
                raise
            return BookingResult(
                ok=True,
                appointment_id=str(existing["id"]),
                starts_at=existing["starts_at"],
                staff_name=existing["staff_name"],
                # Held from before, with someone else than the one asked for:
                # nothing was booked now, and the caller must hear that.
                existing=requested is not None and str(existing["staff_id"]) != str(requested),
            )
        except Exception as exc:
            # Anything else is our bug, not a busy calendar. Saying "just taken"
            # here sent the agent hunting for other slots that also failed, and
            # then escalating to a human for no reason.
            logger.exception("booking failed")
            return BookingResult(
                ok=False,
                reason="Nu am putut finaliza programarea. Transmite unui coleg.",
            )

        staff_name = None
        if staff_id:
            staff_name = await db.fetchval(
                "select name from kb_staff where id = $1", staff_id
            )

        await db.execute(
            """
            insert into events (business_id, type, payload)
            values ($1, 'booking.created', $2::jsonb)
            """,
            business_id,
            json.dumps(
                {
                    "appointment_id": str(row["id"]),
                    "contact_id": contact_id,
                    "starts_at": row["starts_at"].isoformat(),
                }
            ),
        )

        return BookingResult(
            ok=True,
            appointment_id=str(row["id"]),
            starts_at=row["starts_at"],
            staff_name=staff_name,
        )

    async def cancel(
        self,
        business_id: str,
        contact_id: str,
        appointment_id: str | None = None,
    ) -> BookingResult:
        # Scoped to the caller's own contact on purpose: the demo matched on
        # customer name alone, which let anyone cancel a stranger's booking.
        if appointment_id:
            row = await db.fetchrow(
                """
                update appointments set status = 'cancelled'
                where id = $1 and business_id = $2 and contact_id = $3
                  and status = 'confirmed'
                returning id, starts_at
                """,
                appointment_id,
                business_id,
                contact_id,
            )
        else:
            row = await db.fetchrow(
                """
                update appointments set status = 'cancelled'
                where id = (
                  select id from appointments
                  where business_id = $1 and contact_id = $2
                    and status = 'confirmed' and starts_at > now()
                  order by starts_at limit 1
                )
                returning id, starts_at
                """,
                business_id,
                contact_id,
            )

        if row is None:
            return BookingResult(
                ok=False, reason="Nu am găsit nicio programare activă pentru acest client."
            )

        await db.execute(
            "insert into events (business_id, type, payload) values ($1, 'booking.cancelled', $2::jsonb)",
            business_id,
            json.dumps({"appointment_id": str(row["id"])}),
        )
        return BookingResult(ok=True, appointment_id=str(row["id"]))


# ---------------------------------------------------------------- helpers


def _block_ids(content: Any, kind: str) -> set[str]:
    if not isinstance(content, list):
        return set()
    key = "id" if kind == "tool_use" else "tool_use_id"
    return {b[key] for b in content if isinstance(b, dict) and b.get("type") == kind and key in b}


def repair_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make a stored conversation acceptable to the model again.

    Two things break it. A turn that ended after the assistant asked for a
    tool but before the result was written — a crash, a timeout, a response
    cut off by max_tokens — leaves a `tool_use` with no `tool_result`, and the
    API refuses the whole conversation from then on: the customer can never
    get another answer in that chat. And the history window can open in the
    middle of a tool exchange, so the first message is a `tool_result` for a
    call the model cannot see.

    Unanswered tool calls are removed; an assistant turn left empty by that is
    dropped; leading orphan results are skipped.
    """
    out: list[dict[str, Any]] = []
    for i, msg in enumerate(messages):
        content = msg["content"]
        if msg["role"] == "assistant":
            asked = _block_ids(content, "tool_use")
            if asked:
                answered = _block_ids(messages[i + 1]["content"], "tool_result") if i + 1 < len(messages) else set()
                missing = asked - answered
                if missing:
                    content = [
                        b for b in content
                        if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") in missing)
                    ]
                    # Thinking blocks cannot stand alone either.
                    if not any(isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip() for b in content):
                        continue
        else:
            given = _block_ids(content, "tool_result")
            if given:
                previous = out[-1]["content"] if out and out[-1]["role"] == "assistant" else None
                if not given & _block_ids(previous, "tool_use"):
                    continue  # results for a call that is not in the window
        out.append({"role": msg["role"], "content": content})
    return out


def _as_dict(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        loaded = json.loads(raw)
        return loaded if isinstance(loaded, dict) else {}
    except (TypeError, ValueError):
        return {}


def _as_json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def _serialise(content: Any) -> Any:
    """Anthropic SDK blocks -> plain JSON, so history round-trips intact."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return [_serialise(part) for part in content]
    if isinstance(content, dict):
        return content
    if hasattr(content, "model_dump"):
        return content.model_dump(exclude_none=True)
    if hasattr(content, "to_dict"):
        return content.to_dict()
    return str(content)


def _stems(text: str) -> set[str]:
    return {w[:4] for w in re.findall(r"\w+", text.casefold()) if len(w) >= 4}


def rank_staff(staff: list, service_name: str) -> list:
    """The colleagues who do this service, best match first.

    The slot search took the first free colleague by name for every service:
    on a real call "tuns bărbați" came back with Ioana, the balayage stylist,
    never Vlad the barber, and the receptionist told the caller the barber
    had no time all week, in an empty diary. A specialty written inside the
    service name ("tuns bărbați" in "Tuns bărbați") is the strongest match, a
    shared word ("revizii" / "Revizie periodică") a weaker one. Whoever
    matches at least half as well as the best does the service; if nobody
    matches at all, everybody does, as before.
    """
    wanted = service_name.casefold()
    wanted_stems = _stems(service_name)

    def score(member) -> int:
        total = 0
        # Specialties only: a role ("masă", "cameră") is inside every
        # service name of its business and would rank everyone the same.
        for spec in member["specialties"] or []:
            spec = spec.casefold().strip()
            if not spec:
                continue
            if spec in wanted:
                total += 10 + len(spec)
            else:
                total += 3 * len(_stems(spec) & wanted_stems)
        return total

    scored = [(score(m), m) for m in staff]
    best = max((sc for sc, _ in scored), default=0)
    if best == 0:
        return list(staff)
    return [m for sc, m in sorted(scored, key=lambda x: -x[0]) if sc * 2 >= best]


def _ceil_to_half_hour(dt: datetime) -> datetime:
    """The first half-hour mark at or after `dt`.

    *At* matters: a customer who asks for eleven o'clock sends `earliest` as
    exactly 11:00, and a strict "after" here skipped that slot on an empty
    diary, so the agent told them eleven was taken.
    """
    add = (30 - dt.minute % 30) % 30
    out = dt.replace(second=0, microsecond=0) + timedelta(minutes=add)
    return out if out >= dt else out + timedelta(minutes=30)


DAYS_RO = ["Luni", "Marți", "Miercuri", "Joi", "Vineri", "Sâmbătă", "Duminică"]


def _within_hours(dt: datetime, hours: dict[str, str]) -> bool:
    """Match a moment against the business's own opening-hours labels."""
    if not hours:
        return 9 <= dt.hour < 18 and dt.weekday() < 5

    day = DAYS_RO[dt.weekday()]
    for label, value in hours.items():
        if not isinstance(value, str):
            continue
        if day.lower() not in label.lower() and not _label_covers(label, dt.weekday()):
            continue
        if "închis" in value.lower():
            return False
        try:
            start, end = value.replace("–", "-").split("-")
            sh, sm = (int(x) for x in start.strip().split(":"))
            eh, em = (int(x) for x in end.strip().split(":"))
        except ValueError:
            continue
        minutes = dt.hour * 60 + dt.minute
        return sh * 60 + sm <= minutes < eh * 60 + em
    return False


def _label_covers(label: str, weekday: int) -> bool:
    """Handles ranges written as 'Luni-Vineri'."""
    parts = label.replace("–", "-").split("-")
    if len(parts) != 2:
        return False
    try:
        a = DAYS_RO.index(parts[0].strip().capitalize())
        b = DAYS_RO.index(parts[1].strip().capitalize())
    except ValueError:
        return False
    return a <= weekday <= b
