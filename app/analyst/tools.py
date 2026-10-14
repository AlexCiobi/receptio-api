"""The Analyst's tools and what each one does when called.

Every tool is bound to the business of the dashboard session and to one
thread; the model never names a business. Results go back as JSON text; an
error goes back with `is_error`, worded so the model can correct itself.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

import asyncpg

from app import db
from app.analyst import store
from app.analyst.db_access import plain, run_readonly
from app.analyst.sql_guard import Rejected

logger = logging.getLogger(__name__)

QUERY = "query_data"
ACTIVITY = "activity_change"
SUMMARY = "period_summary"
SHOW = "show_table"
PROPOSE = "propose_messages"

#: Rows of a result the model reads; the owner's table holds them all.
MODEL_ROWS = 200
#: Messages one call may propose.
MAX_PROPOSALS = 60

# Inputs are a few lines each, so eager input streaming would buy nothing and
# take away the server's own schema validation; it stays off on purpose.
TOOLS: list[dict[str, Any]] = [
    {
        "name": QUERY,
        "description": (
            "Rulează o interogare PostgreSQL (doar SELECT) peste vederile firmei descrise în prompt și "
            "întoarce coloanele, primele 200 de rânduri și un dataset_id. Rezultatul complet (max 1000 de "
            "rânduri) rămâne salvat; arată-l patronului cu show_table. Agregă în SQL (count, sum, group by) "
            "în loc să ceri rânduri brute."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "O singură interogare SELECT sau WITH ... SELECT."},
                "purpose": {
                    "type": "string",
                    "description": "Ce afli cu ea, pe scurt, pentru patron (ex. „Număr vizitele pe luni”).",
                },
            },
            "required": ["sql", "purpose"],
            "additionalProperties": False,
        },
    },
    {
        "name": ACTIVITY,
        "description": (
            "Analiză verificată: clienții ale căror vizite au scăzut. Compară, pentru fiecare client, vizitele "
            "din ultimele `window_days` zile cu cele din cele `window_days` zile dinainte. Vizită = programare "
            "din trecut cu status completed sau confirmed. Întoarce un dataset sortat după scădere."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "window_days": {"type": "integer", "minimum": 7, "maximum": 365, "description": "Implicit 90."},
                "min_drop_pct": {"type": "integer", "minimum": 1, "maximum": 100, "description": "Implicit 50."},
                "min_previous": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Câte vizite trebuia să aibă în perioada dinainte ca să conteze. Implicit 2.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": SUMMARY,
        "description": (
            "Rezumatul activității pe ultimele `days` zile, pe zile: apeluri, mesaje primite, programări, "
            "anulări, minute de convorbire, programări pe canal, top servicii, orele de vârf."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 365}},
            "required": ["days"],
            "additionalProperties": False,
        },
    },
    {
        "name": SHOW,
        "description": (
            "Arată patronului un rezultat ca tabel (cu export CSV). Întoarce numărul tabelului N; pune "
            "`[[tabel:N]]` în răspuns exact unde trebuie să apară."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "dataset_id": {"type": "string"},
                "title": {"type": "string", "description": "Titlu scurt, în română."},
                "note": {"type": "string", "description": "Opțional: o propoziție despre ce conține."},
            },
            "required": ["dataset_id", "title"],
            "additionalProperties": False,
        },
    },
    {
        "name": PROPOSE,
        "description": (
            "Propune mesaje WhatsApp către clienți, câte unul pe client. Nu trimite nimic: patronul le aprobă "
            "sau le respinge în chat. Folosește doar când ți s-a cerut să scrii clienților."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_PROPOSALS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "contact_id": {"type": "string", "description": "id din contacts"},
                            "text": {"type": "string", "description": "Mesajul, gata de trimis."},
                            "reason": {"type": "string", "description": "De ce lui, pe scurt (ex. „ultima vizită: 3 mai”)."},
                        },
                        "required": ["contact_id", "text", "reason"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    },
]


def _activity_sql(window_days: int, min_drop_pct: int, min_previous: int) -> str:
    # Integers only, checked by the caller; the query still goes through the guard.
    w = int(window_days)
    return f"""
        with visits as (
          select contact_id, contact_name, contact_phone, starts_at
          from appointments
          where status in ('completed', 'confirmed') and starts_at < now()
            and starts_at >= now() - interval '1 day' * {2 * w}
        ), per_contact as (
          select contact_id, contact_name, contact_phone,
                 count(*) filter (where starts_at < now() - interval '1 day' * {w}) as previous,
                 count(*) filter (where starts_at >= now() - interval '1 day' * {w}) as recent,
                 max(starts_at) as last_visit
          from visits group by contact_id, contact_name, contact_phone
        )
        select contact_name as "Pacient", contact_phone as "Telefon", previous as "Vizite înainte",
               recent as "Vizite acum", round(100.0 * (previous - recent) / previous) as "Scădere %",
               last_visit as "Ultima vizită", contact_id
        from per_contact
        where previous >= {int(min_previous)} and (previous - recent) * 100 >= {int(min_drop_pct)} * previous
        order by 5 desc, previous desc, last_visit
    """


class AnalystTools:
    """Runs the tools for one turn of one thread, collecting what the owner sees."""

    def __init__(self, business: dict[str, Any], thread_id: str, emit: Callable[[dict[str, Any]], Awaitable[None]]):
        self._business = business
        self._business_id = business["id"]
        self._thread_id = thread_id
        self._emit = emit
        #: Tables shown so far in this thread's current turn: N -> item.
        self.tables: int = 0

    async def run(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """(result text for the model, is_error)."""
        try:
            if name == QUERY:
                return await self._query(args), False
            if name == ACTIVITY:
                return await self._activity(args), False
            if name == SUMMARY:
                return await self._summary(args), False
            if name == SHOW:
                return await self._show(args), False
            if name == PROPOSE:
                return await self._propose(args), False
            return json.dumps({"error": f"Unealtă necunoscută: {name}"}), True
        except Rejected as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False), True
        except asyncpg.PostgresError as e:
            # The model's SQL was wrong (a column that does not exist, a type
            # mismatch, the 8s timeout): it gets Postgres's words to fix it.
            return json.dumps({"error": f"PostgreSQL: {e}"}, ensure_ascii=False), True
        except _BadInput as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False), True
        except Exception:
            logger.exception("analyst tool %s failed (business=%s)", name, self._business_id)
            return json.dumps({"error": "Eroare internă la rularea uneltei. Încearcă altfel sau spune-i patronului."}), True

    async def _dataset(self, sql: str, title: str | None) -> dict[str, Any]:
        result = await run_readonly(self._business_id, sql)
        dataset_id = await store.save_dataset(
            self._thread_id, self._business_id, title, result.sql, result.columns, result.rows, result.truncated
        )
        out: dict[str, Any] = {
            "dataset_id": dataset_id,
            "columns": result.columns,
            "row_count": len(result.rows),
            "rows": result.rows[:MODEL_ROWS],
        }
        if len(result.rows) > MODEL_ROWS:
            out["note"] = f"Vezi doar primele {MODEL_ROWS} rânduri din {len(result.rows)}; tabelul pentru patron le are pe toate."
        if result.truncated:
            out["truncated"] = "Rezultatul are peste 1000 de rânduri și a fost tăiat. Agregă sau filtrează."
        return out

    async def _query(self, args: dict[str, Any]) -> str:
        sql = _text(args, "sql")
        purpose = _text(args, "purpose")
        await self._emit({"type": "step", "text": purpose})
        return json.dumps(await self._dataset(sql, purpose), ensure_ascii=False)

    async def _activity(self, args: dict[str, Any]) -> str:
        window = _int(args, "window_days", 90, 7, 365)
        drop = _int(args, "min_drop_pct", 50, 1, 100)
        previous = _int(args, "min_previous", 2, 1, 50)
        await self._emit({"type": "step", "text": f"Compar vizitele din ultimele {window} de zile cu cele {window} dinainte"})
        out = await self._dataset(_activity_sql(window, drop, previous), f"Clienți cu vizite în scădere ({window} zile)")
        out["method"] = (
            f"Vizită = programare din trecut cu status completed sau confirmed. Perioada recentă: ultimele {window} zile; "
            f"perioada dinainte: cele {window} zile de dinaintea ei. Apar clienții cu cel puțin {previous} vizite înainte "
            f"și o scădere de cel puțin {drop}%."
        )
        return json.dumps(out, ensure_ascii=False)

    async def _summary(self, args: dict[str, Any]) -> str:
        days = _int(args, "days", 30, 1, 365)
        await self._emit({"type": "step", "text": f"Citesc activitatea din ultimele {days} de zile"})
        # dashboard_report reads the tables directly; the business id is the
        # session's, so this needs no wall of its own.
        report = await db.fetchval("select dashboard_report($1::uuid, $2)", self._business_id, days)
        return json.dumps(plain(json.loads(report) if isinstance(report, str) else report), ensure_ascii=False)

    async def _show(self, args: dict[str, Any]) -> str:
        dataset_id = _text(args, "dataset_id")
        data = await store.dataset(self._business_id, self._thread_id, dataset_id)
        if data is None:
            raise _BadInput("Nu există acest dataset_id în discuția de față. Folosește un id întors de query_data.")
        self.tables += 1
        n = self.tables
        await self._emit(
            {
                "type": "table",
                "item": {
                    "kind": "table",
                    "ref": n,
                    "dataset_id": dataset_id,
                    "title": _text(args, "title"),
                    "note": (args.get("note") or "").strip() or None,
                    "columns": data["columns"],
                    "rows": data["rows"],
                    "row_count": data["row_count"],
                    "truncated": data["truncated"],
                },
            }
        )
        return json.dumps({"shown": True, "marker": f"[[tabel:{n}]]"})

    async def _propose(self, args: dict[str, Any]) -> str:
        items = args.get("items")
        if not isinstance(items, list) or not items:
            raise _BadInput("`items` trebuie să fie o listă nevidă.")
        items = items[:MAX_PROPOSALS]
        known = await store.contacts(self._business_id, [str(i.get("contact_id", "")) for i in items if _is_uuid(i.get("contact_id"))])
        good, unknown = [], []
        for item in items:
            cid = str(item.get("contact_id", ""))
            text = str(item.get("text", "")).strip()
            if cid not in known or not text:
                unknown.append(cid)
                continue
            good.append({"contact_id": cid, "text": text[:1000], "reason": str(item.get("reason", "")).strip()[:300]})
        if not good:
            raise _BadInput("Niciun contact_id nu e al unui client al firmei. Ia id-urile din contacts sau din rezultatele anterioare.")
        await self._emit({"type": "step", "text": f"Pregătesc {len(good)} mesaje pentru aprobare"})
        ids = await store.save_proposals(self._thread_id, self._business_id, good)
        await self._emit({"type": "proposals", "item": {"kind": "proposals", "items": await store.proposals(self._business_id, ids)}})
        out: dict[str, Any] = {
            "proposed": len(ids),
            "status": "Mesajele așteaptă decizia patronului. Nu a plecat nimic.",
        }
        if unknown:
            out["skipped"] = f"{len(unknown)} propuneri ignorate: contact_id necunoscut sau text gol."
        return json.dumps(out, ensure_ascii=False)


class _BadInput(ValueError):
    pass


def _text(args: dict[str, Any], key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _BadInput(f"Lipsește `{key}`.")
    return value.strip()


def _int(args: dict[str, Any], key: str, default: int, low: int, high: int) -> int:
    value = args.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _BadInput(f"`{key}` trebuie să fie un număr întreg.")
    return max(low, min(high, int(value)))


def _is_uuid(value: Any) -> bool:
    import uuid

    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False
