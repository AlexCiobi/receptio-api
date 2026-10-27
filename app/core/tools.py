"""Tool definitions and dispatch.

Tool names and schemas are channel-neutral and language-neutral. The demo used
Romanian, dental-specific names (`confirma_programare`, fields `zi`/`ora`) which
could not generalise to a salon or an auto shop.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from app.booking.base import BookingAdapter
from app.models.conversation import ChannelContext
from app.models.kb import KnowledgeBase

logger = logging.getLogger(__name__)

FIND_SLOTS = "find_available_slots"
BOOK = "book_appointment"
CANCEL = "cancel_appointment"
SEARCH = "search_knowledge"
ESCALATE = "escalate_to_human"


def build_tools(kb: KnowledgeBase) -> list[dict[str, Any]]:
    """Tool specs for one business.

    Order is deterministic: tools are rendered before the system prompt, so a
    varying tool list would silently break prompt caching.
    """
    service_names = [service.name for service in kb.services]
    service_hint = (
        f" Trebuie să fie unul dintre: {', '.join(service_names)}."
        if service_names
        else ""
    )

    tools: list[dict[str, Any]] = [
        {
            "name": FIND_SLOTS,
            "description": (
                "Verifică disponibilitatea pentru o programare: întoarce, pe zile, "
                "plajele de ore de început libere (din 30 în 30 de minute), pe coleg. "
                "Folosește-o întotdeauna înainte de a propune o oră. Dacă clientul "
                "vrea altă zi sau altă parte a zilei, apeleaz-o din nou cu `earliest` "
                "potrivit. Nu inventa niciodată disponibilitate."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "service": {
                        "type": "string",
                        "description": "Serviciul dorit." + service_hint,
                    },
                    "earliest": {
                        "type": "string",
                        "description": (
                            "Cea mai devreme dată acceptabilă, format ISO 8601 "
                            "(ex. 2026-09-14T09:00). Omite pentru 'cât mai curând'."
                        ),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "name": BOOK,
            "description": (
                "Confirmă o programare într-un interval returnat anterior de "
                f"{FIND_SLOTS}. Apelează doar după ce ai numele complet al clientului."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "starts_at": {
                        "type": "string",
                        "description": (
                            "Începutul programării în format ISO 8601, exact cum a "
                            f"fost returnat de {FIND_SLOTS}."
                        ),
                    },
                    "service": {"type": "string", "description": "Serviciul rezervat."},
                    "customer_name": {
                        "type": "string",
                        "description": "Numele complet al clientului.",
                    },
                    "staff": {
                        "type": "string",
                        "description": (
                            f"Colegul cu care a fost oferit intervalul, exact cum l-a "
                            f"returnat {FIND_SLOTS} (de ex. „Dr. Ionescu”), sau cel cerut "
                            "explicit de client. Fără el programarea cade pe oricine e liber."
                        ),
                    },
                    "customer_phone": {
                        "type": "string",
                        "description": (
                            "Numărul de telefon al clientului. Obligatoriu în chatul "
                            "de pe site, unde nu îl știm din altă parte; pe telefon "
                            "și pe WhatsApp îl avem deja și poate rămâne gol."
                        ),
                    },
                },
                "required": ["starts_at", "service", "customer_name"],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "name": CANCEL,
            "description": (
                "Anulează o programare existentă a acestui client. Poate anula "
                "numai programările clientului cu care vorbești acum, pe care îl "
                "recunoaște singură după conversație, deci nu-i cere nume sau "
                "număr de programare. Fără `appointment_id` anulează "
                "următoarea lui programare. Întoarce doar dacă a reușit, nu și ce a "
                "anulat: spune clientului ziua și ora numai dacă le știi din lista lui."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "appointment_id": {
                        "type": "string",
                        "description": (
                            "Id-ul programării, doar dacă îl ai din lista programărilor "
                            "clientului. Altfel omite-l."
                        ),
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
            "strict": True,
        },
        {
            "name": ESCALATE,
            "description": (
                "Predă conversația unui coleg uman. Folosește când clientul cere "
                "explicit, când este o reclamație, sau când nu poți rezolva cererea."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "De ce este nevoie de un om, pe scurt.",
                    },
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
            "strict": True,
        },
    ]

    # Only offer retrieval when there is something indexed to retrieve.
    if kb.has_documents:
        tools.insert(
            0,
            {
                "name": SEARCH,
                "description": (
                    "Caută în documentele afacerii (regulamente, proceduri, "
                    "informații detaliate) pentru întrebări la care datele de bază "
                    "nu răspund."
                ),
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Întrebarea, în cuvintele clientului.",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                "strict": True,
            },
        )

    return tools


class ToolDispatcher:
    """Executes tool calls against real adapters, scoped to one conversation."""

    def __init__(
        self,
        ctx: ChannelContext,
        kb: KnowledgeBase,
        booking: BookingAdapter,
        search: Callable[[str, str], Awaitable[list[dict[str, Any]]]],
        ensure_contact: Callable[[str | None, str | None], Awaitable[str]],
    ) -> None:
        self._ctx = ctx
        self._kb = kb
        self._booking = booking
        self._search = search
        self._ensure_contact = ensure_contact
        self.escalated = False
        self.escalation_reason: str | None = None

    @property
    def _tz(self) -> ZoneInfo:
        return ZoneInfo(self._kb.timezone)

    def _service_id(self, name: str | None) -> str | None:
        if not name:
            return None
        wanted = name.strip().casefold()
        for service in self._kb.services:
            if service.name.casefold() == wanted:
                return service.id
        # Fall back to a containment match so minor paraphrases still resolve.
        for service in self._kb.services:
            if wanted in service.name.casefold() or service.name.casefold() in wanted:
                return service.id
        return None

    def _staff_id(self, name: str | None) -> str | None:
        """"Dr. Marin" -> the id the booking layer wants.

        The diary names people and the model repeats the name; a `staff_id`
        the model never saw was left out every time, and the doctor offered
        was not the doctor booked.
        """
        if not name:
            return None
        wanted = name.strip().casefold()
        strip = lambda n: n.casefold().replace("dr.", "").replace("doctor", "").replace("doctorul", "").strip()  # noqa: E731
        for member in self._kb.staff:
            if member.name.casefold() == wanted or strip(member.name) == strip(name):
                return member.id
        for member in self._kb.staff:
            if strip(member.name) and (strip(member.name) in wanted or wanted in member.name.casefold()):
                return member.id
        return None

    async def dispatch(self, name: str, args: dict[str, Any]) -> str:
        """Run one tool call and return its result as a JSON string."""
        try:
            result = await self._run(name, args)
        except Exception:
            logger.exception(
                "tool %s failed (business=%s conversation=%s)",
                name,
                self._ctx.business_id,
                self._ctx.conversation_key,
            )
            result = {
                "status": "error",
                "message": "Unealta a eșuat. Spune clientului că verifici și revii.",
            }
        return json.dumps(result, ensure_ascii=False, default=str)

    async def _run(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == SEARCH:
            hits = await self._search(self._ctx.business_id, args["query"])
            return {"status": "ok", "results": hits}

        if name == FIND_SLOTS:
            earliest = args.get("earliest")
            when = (
                datetime.fromisoformat(earliest)
                if earliest
                else datetime.now(self._tz)
            )
            if when.tzinfo is None:
                when = when.replace(tzinfo=self._tz)
            # Three days' worth of half-hour starts, then folded into ranges.
            # The first eight slots alone read as "only mornings are free" —
            # a caller asked for the evening and was told, wrongly, there was
            # none.
            slots = await self._booking.find_slots(
                self._ctx.business_id, self._service_id(args.get("service")), when, limit=72
            )
            return {"status": "ok", **_fold_slots(slots, self._tz)}

        if name == BOOK:
            contact_id = await self._ensure_contact(
                args.get("customer_name"), args.get("customer_phone")
            )
            # So a cancel later in the same conversation knows whose booking
            # it may touch. Nothing else ever set this, which is why cancel
            # always answered "no appointment found".
            self._ctx.contact_id = contact_id
            starts_at = datetime.fromisoformat(args["starts_at"])
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=self._tz)
            result = await self._booking.book(
                self._ctx.business_id,
                contact_id,
                self._service_id(args.get("service")),
                starts_at,
                self._staff_id(args.get("staff")),
                str(self._ctx.channel),
            )
            if not result.ok:
                return {"status": "unavailable", "message": result.reason}
            if result.existing:
                # 10 Oct: he asked for Dr. Marin at 11, already held 11 with
                # Dr. Ionescu from an earlier call, and heard "the system
                # booked it with Dr. Ionescu, not Dr. Marin".
                return {
                    "status": "already_booked",
                    "message": (
                        f"Clientul avea deja o programare la această oră, cu {result.staff_name}. "
                        "Nu s-a făcut una nouă. Spune-i asta și întreabă-l dacă o păstrează."
                    ),
                    "appointment_id": result.appointment_id,
                    "staff_name": result.staff_name,
                }
            return {
                "status": "ok",
                "appointment_id": result.appointment_id,
                "starts_at": result.starts_at.isoformat() if result.starts_at else None,
                "staff_name": result.staff_name,
            }

        if name == CANCEL:
            # The person is whoever this conversation belongs to: the caller's
            # number on the phone and WhatsApp, the session on the website.
            contact_id = self._ctx.contact_id or await self._ensure_contact(None, None)
            self._ctx.contact_id = contact_id
            appointment_id = args.get("appointment_id")
            try:
                appointment_id = str(uuid.UUID(appointment_id)) if appointment_id else None
            except ValueError:
                # 23 Oct: the model passed "luni, 26 octombrie 2026, 11:00,
                # Consultație" and the database refused it mid-cancel. Without
                # an id the next booking of this person is the one cancelled.
                appointment_id = None
            result = await self._booking.cancel(
                self._ctx.business_id,
                contact_id,
                appointment_id,
            )
            if not result.ok:
                return {"status": "not_found", "message": result.reason}
            return {"status": "ok"}

        if name == ESCALATE:
            self.escalated = True
            self.escalation_reason = args.get("reason")
            return {
                "status": "ok",
                "message": "Un coleg a fost notificat și va prelua conversația.",
            }

        return {"status": "error", "message": f"Unealtă necunoscută: {name}"}


_WEEKDAYS_RO = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"]


def _fold_slots(slots: list, tz: ZoneInfo) -> dict[str, Any]:
    """Turn a list of half-hour starts into per-day ranges the model can say.

    `{"days": [{"date": "2026-09-16", "weekday": "miercuri", "free": [{"from":
    "09:00", "until": "18:30", "staff": "Dr. Ionescu"}]}]}` — `until` is the
    last start time available, and starts are every 30 minutes in between.
    """
    days: dict[str, dict[str, Any]] = {}
    runs: dict[tuple[str, str | None], dict[str, Any]] = {}
    for slot in slots:
        local = slot.starts_at.astimezone(tz)
        date = local.strftime("%Y-%m-%d")
        key = (date, slot.staff_name)
        run = runs.get(key)
        if run and (local - run["_last"]).total_seconds() <= 30 * 60:
            run["until"] = local.strftime("%H:%M")
            run["_last"] = local
            continue
        run = {"from": local.strftime("%H:%M"), "until": local.strftime("%H:%M"), "staff": slot.staff_name, "_last": local}
        runs[key] = run
        day = days.setdefault(date, {"date": date, "weekday": _WEEKDAYS_RO[local.weekday()], "free": []})
        day["free"].append(run)
    for day in days.values():
        for run in day["free"]:
            run.pop("_last", None)
    return {
        "days": list(days.values()),
        "note": "Ore de început disponibile, din 30 în 30 de minute, de la «from» până la «until» inclusiv. "
        "Pentru book_appointment trimite starts_at ca data + ora aleasă, ex. 2026-09-16T17:00.",
    }
