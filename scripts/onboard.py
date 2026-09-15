"""Create a client: business, owner login, starting Knowledge Base.

    PYTHONPATH=. .venv/bin/python -m scripts.onboard \\
        --name "Clinica Dentară Aurora" --email patron@aurora.ro --owner "Dr. Andreea Pop" \\
        --phone "0745 100 200" --address "Str. Florilor 12, București" \\
        --template template-clinica

There is no self-service signup, on purpose: for the first clients the person
doing the onboarding is also the person who will sit with the owner and fill
in the Knowledge Base. This is that person's one command. It prints the login
once — the password is generated here and stored nowhere else.

Refuses to run twice for the same email or slug rather than half-creating a
second tenant. `--delete SLUG` undoes one, logins included.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys

import httpx

from app import db
from app.config import settings
from app.tenancy import copy_knowledge_base, slugify, template_id

DASHBOARD = "https://web-psi-five-59.vercel.app/dashboard"
#: The snippet must point at the deployed API, whatever PUBLIC_URL says on the
#: laptop this runs from.
API = "https://recepta-api-vz1y.onrender.com"


async def create_auth_user(email: str, password: str, name: str) -> str:
    """Supabase Auth admin API. Confirmed on creation: nobody waits for an email."""
    url = f"{settings.supabase_url.rstrip('/')}/auth/v1/admin/users"
    headers = {
        "apikey": settings.supabase_service_role_key,
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(
            url,
            headers=headers,
            json={
                "email": email,
                "password": password,
                "email_confirm": True,
                "user_metadata": {"name": name},
            },
        )
    if r.status_code >= 400:
        raise SystemExit(f"auth user not created ({r.status_code}): {r.text[:300]}")
    return r.json()["id"]


async def delete_auth_user(user_id: str) -> None:
    url = f"{settings.supabase_url.rstrip('/')}/auth/v1/admin/users/{user_id}"
    headers = {
        "apikey": settings.supabase_service_role_key,
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.delete(url, headers=headers)
    if r.status_code >= 400 and r.status_code != 404:
        raise SystemExit(f"auth user not deleted ({r.status_code}): {r.text[:300]}")


async def offboard(slug: str) -> None:
    """Remove a business and its owner logins. Everything else cascades."""
    await db.connect()
    try:
        business_id = await db.fetchval("select id from businesses where slug = $1 and not is_template", slug)
        if business_id is None:
            raise SystemExit(f"no business with slug {slug!r}")
        users = await db.fetch("select id, username from profiles where business_id = $1", business_id)
        await db.execute("delete from businesses where id = $1", business_id)
        for u in users:
            await delete_auth_user(str(u["id"]))
            print(f"login șters: {u['username']}")
        print(f"afacere ștearsă: {slug}")
    finally:
        await db.disconnect()


async def onboard(args: argparse.Namespace) -> None:
    await db.connect()
    try:
        email = args.email.strip().lower()
        slug = args.slug or slugify(args.name)

        if await db.fetchval("select 1 from businesses where slug = $1", slug):
            raise SystemExit(f"a business with slug {slug!r} already exists")
        if await db.fetchval("select 1 from profiles where username = $1", email):
            raise SystemExit(f"a profile for {email!r} already exists")
        if await db.fetchval("select 1 from auth.users where lower(email) = $1", email):
            raise SystemExit(f"an auth user for {email!r} already exists; pick another or delete it first")

        source = await template_id(args.template) if args.template else None
        if args.template and source is None:
            raise SystemExit(f"unknown template {args.template!r}")

        password = secrets.token_urlsafe(12)
        user_id = await create_auth_user(email, password, args.owner)

        business_id = await db.fetchval(
            """
            insert into businesses (slug, name, phone, address, email, timezone, escalation_phone, escalation_email)
            values ($1, $2, $3, $4, $5, $6, $7, $8)
            returning id
            """,
            slug,
            args.name,
            args.phone,
            args.address,
            email,
            args.timezone,
            args.phone,
            email,
        )
        await db.execute(
            """
            insert into profiles (id, business_id, username, display_name, role)
            values ($1, $2, $3, $4, 'owner')
            """,
            user_id,
            business_id,
            email,
            args.owner,
        )
        if source:
            await copy_knowledge_base(str(source), str(business_id))
            # The template's greeting names the template's business.
            await db.execute(
                "update kb_profile set greeting = $2 where business_id = $1",
                business_id,
                f"Bună ziua, {args.name}. Cu ce vă pot ajuta?",
            )
        else:
            await db.execute(
                "insert into kb_profile (business_id, greeting) values ($1, $2)",
                business_id,
                f"Bună ziua, {args.name}. Cu ce vă pot ajuta?",
            )

        widget_key = await db.fetchval("select widget_key from businesses where id = $1", business_id)
        api_base = API

        print()
        print(f"Afacere creată: {args.name}  (slug {slug}, id {business_id})")
        print()
        print("Cont dashboard — trimite-i patronului, apoi șterge mesajul:")
        print(f"  {DASHBOARD}/login")
        print(f"  email:   {email}")
        print(f"  parolă:  {password}   (generată acum; nu e salvată nicăieri)")
        print()
        print("Chat pe site — o linie în pagina lor:")
        print(f'  <script src="{api_base}/widget/embed.js" data-receptio-key="{widget_key}"></script>')
        print()
        print("De completat împreună cu patronul, în dashboard → Baza de cunoștințe:")
        print("  program, servicii cu prețuri și durate, echipa, întrebări frecvente, politici.")
        if source:
            print(f"  (pornește de la {args.template}: șterge ce nu se potrivește, nu lăsa exemple în producție)")
        print()
        print("Automatizările pornesc oprite. Aprinde-le din dashboard → Automatizări, una câte una.")
        print("WhatsApp și voce se conectează după ce există cheile: whatsapp_phone_number_id, whatsapp_token, voice_number.")
    finally:
        await db.disconnect()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--delete", metavar="SLUG", help="șterge afacerea cu acest slug și loginurile ei; nimic altceva")
    p.add_argument("--name", help="numele afacerii, cum apare în salut și confirmări")
    p.add_argument("--email", help="emailul patronului = loginul dashboard-ului")
    p.add_argument("--owner", help="numele patronului")
    p.add_argument("--phone", default=None, help="telefonul afacerii (apare în confirmări)")
    p.add_argument("--address", default=None)
    p.add_argument("--slug", default=None, help="implicit din nume")
    p.add_argument("--timezone", default="Europe/Bucharest")
    p.add_argument(
        "--template",
        default=None,
        help="template-clinica | template-salon | template-restaurant | template-service — KB de pornire",
    )
    args = p.parse_args()
    if not settings.supabase_url or not settings.supabase_service_role_key:
        sys.exit("SUPABASE_URL și SUPABASE_SERVICE_ROLE_KEY lipsesc din .env")
    if args.delete:
        asyncio.run(offboard(args.delete))
        return
    if not (args.name and args.email and args.owner):
        p.error("--name, --email și --owner sunt obligatorii")
    asyncio.run(onboard(args))


if __name__ == "__main__":
    main()
