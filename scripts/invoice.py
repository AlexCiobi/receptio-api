"""Bill a business for one month: subscription plus what it used.

    PYTHONPATH=. .venv/bin/python -m scripts.invoice --slug clinica-dentplus --month 2026-10 \\
        --subscription 990 --per-minute 1.20 [--per-question 2] [--vat 21] [--issue]

Prices are in lei and come from the command line: there is no price list in
the product yet (prices are "la cerere"). Usage is counted in the business's
own timezone, from the same rows the dashboard shows: call seconds, WhatsApp
and website conversations, questions asked to the Analyst.

Without --issue the invoice is a draft, which the dashboard does not show.
This row is what Receptio bills; the fiscal invoice (e-Factura, SmartBill)
comes once the company exists, and its PDF can be linked in `pdf_url`.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
from decimal import Decimal

from app import db


def bani(lei: Decimal) -> int:
    return int((lei * 100).quantize(Decimal("1")))


async def usage(business_id, tz: str, month: str) -> dict[str, int]:
    row = await db.fetchrow(
        """
        with span as (
          select (($3 || '-01')::date)::timestamp at time zone $2 as since,
                 ((($3 || '-01')::date + interval '1 month')::date)::timestamp at time zone $2 as until
        )
        select
          (select coalesce(sum(duration_s), 0) from calls, span
            where business_id = $1 and created_at >= since and created_at < until) as call_seconds,
          (select count(*) from calls, span
            where business_id = $1 and created_at >= since and created_at < until) as calls,
          (select count(*) from conversations, span
            where business_id = $1 and channel in ('whatsapp', 'web') and created_at >= since and created_at < until) as conversations,
          (select count(*) from analyst_messages, span
            where business_id = $1 and role = 'user' and text is not null and created_at >= since and created_at < until) as questions
        """,
        business_id,
        tz,
        month,
    )
    return dict(row)


async def main(args: argparse.Namespace) -> None:
    await db.connect()
    try:
        business = await db.fetchrow("select id, name, slug, timezone from businesses where slug = $1", args.slug)
        if business is None:
            raise SystemExit(f"no business with slug {args.slug!r}")
        first = dt.date.fromisoformat(f"{args.month}-01")
        last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
        used = await usage(business["id"], business["timezone"], args.month)
        minutes = -(-used["call_seconds"] // 60)  # started minutes, rounded up

        lines = [
            {"label": "Abonament Receptio", "quantity": 1, "unit": "lună", "unit_bani": bani(Decimal(args.subscription))},
            {"label": f"Minute de convorbire ({used['calls']} apeluri)", "quantity": minutes, "unit": "min",
             "unit_bani": bani(Decimal(args.per_minute))},
        ]
        if args.per_conversation:
            lines.append({"label": "Conversații WhatsApp și site", "quantity": used["conversations"], "unit": "conv.",
                          "unit_bani": bani(Decimal(args.per_conversation))})
        if args.per_question and used["questions"]:
            lines.append({"label": "Întrebări Analist", "quantity": used["questions"], "unit": "întreb.",
                          "unit_bani": bani(Decimal(args.per_question))})
        for line in lines:
            line["total_bani"] = line["quantity"] * line["unit_bani"]
        subtotal = sum(line["total_bani"] for line in lines)
        vat = round(subtotal * Decimal(args.vat) / 100)
        number = args.number or f"RCP-{first:%Y%m}-{business['slug'][:12].upper()}"
        issued = dt.datetime.now(dt.timezone.utc) if args.issue else None

        await db.execute(
            """
            insert into invoices (business_id, number, period_start, period_end, lines, subtotal_bani, vat_bani,
                                  total_bani, status, issued_at, due_at)
            values ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, $10, $11)
            """,
            business["id"], number, first, last, db.json(lines), subtotal, vat, subtotal + vat,
            "issued" if args.issue else "draft", issued,
            (issued + dt.timedelta(days=args.due_days)).date() if issued else None,
        )
        print(f"{business['name']} · {number} · {first:%m.%Y} · {'emisă' if args.issue else 'ciornă'}")
        for line in lines:
            print(f"  {line['label']}: {line['quantity']} × {line['unit_bani'] / 100:.2f} = {line['total_bani'] / 100:.2f} lei")
        print(f"  subtotal {subtotal / 100:.2f} · TVA {vat / 100:.2f} · total {(subtotal + vat) / 100:.2f} lei")
    finally:
        await db.disconnect()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--slug", required=True)
    p.add_argument("--month", required=True, help="YYYY-MM")
    p.add_argument("--subscription", required=True, help="lei per month")
    p.add_argument("--per-minute", required=True, help="lei per started call minute")
    p.add_argument("--per-conversation", default=None, help="lei per WhatsApp/website conversation")
    p.add_argument("--per-question", default=None, help="lei per question to the Analyst")
    p.add_argument("--vat", default="21", help="percent")
    p.add_argument("--due-days", type=int, default=15)
    p.add_argument("--number", default=None)
    p.add_argument("--issue", action="store_true", help="issue it (otherwise a draft, hidden from the dashboard)")
    asyncio.run(main(p.parse_args()))
