"""A demo clinic with six months of history, for showing the Analyst to a prospect.

    PYTHONPATH=. .venv/bin/python -m scripts.seed_analyst_demo            # create (or recreate)
    PYTHONPATH=. .venv/bin/python -m scripts.seed_analyst_demo --delete   # remove it, login included

Everything here is made up and the business is a sandbox: the Analyst never
sends a message from it and never offers a wa.me link, because a made-up
number may still belong to somebody. The history has patterns worth finding:
loyal patients, ~45 who came half as often in the last three months, new
patients, no-shows, a quiet August, a busy Monday morning.

Deterministic (seeded): the same command gives the same clinic, apart from the
dates, which are laid out backwards from today. The login is printed once.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import random
import secrets
import uuid
from zoneinfo import ZoneInfo

from app import db
from scripts.onboard import create_auth_user, delete_auth_user

SLUG = "demo-analist"
NAME = "Clinica Dentară Zâmbet"
EMAIL = "demo@receptio.ro"
TZ = ZoneInfo("Europe/Bucharest")

SERVICES = [
    # name, minutes, price shown, relative demand
    ("Consultație", 30, "150 lei", 30),
    ("Detartraj și periaj profesional", 45, "250 lei", 22),
    ("Obturație (plombă)", 60, "350 lei", 18),
    ("Albire profesională", 60, "900 lei", 6),
    ("Extracție", 45, "400 lei", 7),
    ("Control copii", 30, "120 lei", 10),
    ("Tratament de canal", 90, "de la 700 lei", 7),
]
STAFF = [
    ("Dr. Andreea Popescu", "Medic stomatolog", ["Consultație", "Obturație (plombă)", "Tratament de canal"]),
    ("Dr. Mihai Ionescu", "Medic stomatolog", ["Extracție", "Tratament de canal", "Consultație"]),
    ("Dr. Ioana Marin", "Medic pedodont", ["Control copii", "Consultație"]),
    ("Dr. Radu Stan", "Medic stomatolog", ["Albire profesională", "Detartraj și periaj profesional", "Consultație"]),
]
FIRST = (
    "Maria Elena Ioana Ana Andreea Cristina Mihaela Gabriela Alexandra Daniela Raluca Simona Laura Roxana Diana "
    "Alina Oana Irina Bianca Corina Monica Adriana Carmen Florentina Teodora Larisa Iulia Camelia Georgiana Denisa "
    "Andrei Alexandru Mihai Ion Gheorghe Constantin Ștefan Florin Bogdan Adrian Cristian Daniel Marius Lucian Vlad "
    "Radu George Sorin Ciprian Cătălin Ionuț Răzvan Tudor Victor Dragoș Paul Emil Octavian Silviu Valentin"
).split()
LAST = (
    "Popescu Ionescu Popa Pop Radu Dumitru Stan Stoica Gheorghe Matei Ciobanu Rusu Munteanu Constantin Moldovan "
    "Lazăr Florea Mihai Tudor Dinu Oprea Barbu Nistor Ene Cristea Toma Sandu Marin Neagu Preda Dobre Iordache "
    "Coman Voicu Avram Mocanu Pavel Ilie Diaconu Zamfir Bălan Lungu Vasile Manole Petrescu Costache Enache Anghel"
).split()


def phone(i: int) -> str:
    # Made-up and never contacted (sandbox); spread like real Romanian mobiles.
    return f"+40 7{20 + i % 70:02d} {100 + (i * 37) % 900:03d} {(i * 7919) % 1000:03d}"


class Diary:
    """Who is busy when, so no doctor sees two patients at once."""

    def __init__(self) -> None:
        self.busy: set[tuple[int, dt.datetime]] = set()

    def book(self, staff: int, start: dt.datetime, minutes: int) -> bool:
        slots = [start + dt.timedelta(minutes=30 * k) for k in range((minutes + 29) // 30)]
        if any((staff, s) in self.busy for s in slots):
            return False
        self.busy.update((staff, s) for s in slots)
        return True


def open_slot(rng: random.Random, day: dt.date) -> dt.datetime | None:
    wd = day.weekday()
    if wd == 6:
        return None
    last = 12 if wd == 5 else 18
    # Mornings fuller than afternoons, Monday morning fullest.
    hours = list(range(9, last + 1))
    weights = [3 if h < 12 else 2 for h in hours]
    if wd == 0:
        weights = [w + (3 if h < 12 else 0) for w, h in zip(weights, hours)]
    hour = rng.choices(hours, weights)[0]
    minute = rng.choice([0, 30])
    return dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def seasonal(day: dt.date) -> float:
    return {8: 0.55, 7: 0.8, 12: 0.85}.get(day.month, 1.0)


async def delete() -> None:
    business_id = await db.fetchval("select id from businesses where slug = $1", SLUG)
    if business_id is None:
        return
    users = await db.fetch("select id from profiles where business_id = $1", business_id)
    await db.execute("delete from businesses where id = $1 and is_sandbox", business_id)
    for u in users:
        await delete_auth_user(str(u["id"]))
    print("clinica demo ștearsă")


async def seed() -> None:
    rng = random.Random(42)
    now = dt.datetime.now(TZ).replace(second=0, microsecond=0)
    today = now.date()
    start = today - dt.timedelta(days=183)
    end = today + dt.timedelta(days=21)

    await delete()
    business_id = str(
        await db.fetchval(
            """
            insert into businesses (slug, name, phone, address, email, timezone, is_sandbox, analyst_enabled,
                                    website, created_at)
            values ($1, $2, '+40 21 000 0000', 'Str. Exemplului 10, București', $3, 'Europe/Bucharest', true, true,
                    'https://exemplu.ro', $4)
            returning id
            """,
            SLUG,
            NAME,
            EMAIL,
            dt.datetime.combine(start - dt.timedelta(days=10), dt.time(9), TZ),
        )
    )
    await db.execute(
        """
        insert into kb_profile (business_id, greeting, hours)
        values ($1, $2, $3::jsonb)
        on conflict (business_id) do update set greeting = excluded.greeting, hours = excluded.hours
        """,
        business_id,
        f"Bună ziua, {NAME}. Cu ce vă pot ajuta?",
        db.json({"Luni-Vineri": "09:00-19:00", "Sâmbătă": "09:00-13:00", "Duminică": "închis"}),
    )

    service_ids = [str(uuid.uuid4()) for _ in SERVICES]
    staff_ids = [str(uuid.uuid4()) for _ in STAFF]
    async with db.pool().acquire() as c:
        await c.executemany(
            "insert into kb_services (id, business_id, name, duration_min, price_display, sort_order) values ($1,$2,$3,$4,$5,$6)",
            [(service_ids[i], business_id, s[0], s[1], s[2], i) for i, s in enumerate(SERVICES)],
        )
        await c.executemany(
            "insert into kb_staff (id, business_id, name, role, specialties) values ($1,$2,$3,$4,$5)",
            [(staff_ids[i], business_id, s[0], s[1], s[2]) for i, s in enumerate(STAFF)],
        )

    # --- patients, by how they behave
    segments = ["loyal"] * 110 + ["dropping"] * 45 + ["new"] * 75 + ["occasional"] * 150 + ["lost"] * 20
    rng.shuffle(segments)
    patients = []
    for i, seg in enumerate(segments):
        first, last = rng.choice(FIRST), rng.choice(LAST)
        patients.append(
            {
                "id": str(uuid.uuid4()),
                "name": f"{first} {last}",
                "phone": phone(i),
                "email": f"{first.lower()}.{last.lower()}{i}@exemplu.ro".replace("ș", "s").replace("ț", "t").replace("ă", "a").replace("â", "a").replace("î", "i")
                if rng.random() < 0.4 else None,
                "segment": seg,
                "doctor": rng.randrange(len(STAFF)),
                "kid": rng.random() < 0.12,
            }
        )

    split = today - dt.timedelta(days=90)

    def visit_days(p) -> list[dt.date]:
        seg = p["segment"]
        days: list[dt.date] = []
        if seg == "loyal":
            d = start + dt.timedelta(days=rng.randrange(0, 30))
            while d <= end:
                days.append(d)
                d += dt.timedelta(days=rng.randrange(18, 42))
        elif seg == "dropping":
            d = start + dt.timedelta(days=rng.randrange(0, 20))
            while d < split:
                days.append(d)
                d += dt.timedelta(days=rng.randrange(14, 30))
            if rng.random() < 0.45:
                days.append(split + dt.timedelta(days=rng.randrange(5, 80)))
        elif seg == "new":
            d = split + dt.timedelta(days=rng.randrange(0, 80))
            while d <= end and len(days) < 4:
                days.append(d)
                d += dt.timedelta(days=rng.randrange(10, 35))
        elif seg == "lost":
            d = start + dt.timedelta(days=rng.randrange(0, 40))
            for _ in range(rng.randrange(2, 4)):
                days.append(d)
                d += dt.timedelta(days=rng.randrange(15, 30))
        else:
            for _ in range(rng.randrange(1, 4)):
                days.append(start + dt.timedelta(days=rng.randrange(0, (end - start).days)))
        return [d for d in days if start <= d <= end]

    diary = Diary()
    appointments = []
    weights = [s[3] for s in SERVICES]
    for p in patients:
        for day in visit_days(p):
            if rng.random() > seasonal(day):
                continue
            svc = 5 if p["kid"] else rng.choices(range(len(SERVICES)), weights)[0]
            if svc == 5 and not p["kid"]:
                svc = 0
            booked = None
            for attempt in range(12):
                when_day = day + dt.timedelta(days=attempt // 3)
                at = open_slot(rng, when_day)
                if at is None:
                    continue
                doctor = 2 if svc == 5 else (p["doctor"] if rng.random() < 0.7 else rng.randrange(len(STAFF)))
                if svc == 5:
                    doctor = 2
                if diary.book(doctor, at, SERVICES[svc][1]):
                    booked = (doctor, at)
                    break
            if booked is None:
                continue
            doctor, at = booked
            future = at > now
            r = rng.random()
            if future:
                status = "cancelled" if r < 0.06 else "confirmed"
            else:
                status = "completed" if r < 0.82 else "cancelled" if r < 0.90 else "no_show" if r < 0.96 else "confirmed"
            channel = rng.choices(["voice", "whatsapp", "web", "manual"], [40, 30, 15, 15])[0]
            lead = dt.timedelta(days=rng.randrange(1, 15), hours=rng.randrange(0, 10))
            created = at - lead
            if created > now:
                # Booked for later: made some time in the past days, never all "just now".
                created = now - dt.timedelta(hours=rng.randrange(2, 24 * 10))
            # People book during the day: a time of day spread over opening hours,
            # not clamped (clamping piled every night-time booking onto 8:00).
            created = created.replace(hour=rng.choices(range(8, 20), [2, 3, 3, 3, 2, 2, 2, 2, 2, 2, 1, 1])[0], minute=rng.randrange(60))
            created = min(created, now - dt.timedelta(minutes=5))
            appointments.append(
                {
                    "id": str(uuid.uuid4()),
                    "contact": p,
                    "service": svc,
                    "staff": doctor,
                    "starts": at,
                    "ends": at + dt.timedelta(minutes=SERVICES[svc][1]),
                    "status": status,
                    "channel": channel,
                    "created": created,
                }
            )

    first_seen = {}
    for a in appointments:
        pid = a["contact"]["id"]
        first_seen[pid] = min(first_seen.get(pid, a["created"]), a["created"])

    def day_ro(t: dt.datetime) -> str:
        names = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"]
        return f"{names[t.weekday()]} {t.day:02d}.{t.month:02d}, ora {t:%H:%M}"

    calls, conversations, messages, outbound = [], [], [], []
    for a in appointments:
        p, svc, doc, at = a["contact"], SERVICES[a["service"]][0], STAFF[a["staff"]][0], a["starts"]
        if a["channel"] == "voice":
            calls.append(
                (
                    business_id, f"demo:{uuid.uuid4().hex[:12]}", p["phone"],
                    rng.choice(["assistant-ended-call", "customer-ended-call", "customer-ended-call"]),
                    rng.randrange(55, 260), f"Pacientul a programat {svc.lower()} pentru {day_ro(at)} la {doc}.",
                    a["created"], rng.random() < 0.35,
                )
            )
        elif a["channel"] in ("whatsapp", "web"):
            cid = str(uuid.uuid4())
            conversations.append((cid, business_id, p["id"], a["channel"], f"demo:{cid}", a["created"], a["created"] + dt.timedelta(minutes=4)))
            lines = [
                ("user", f"Bună ziua, aș dori o programare pentru {svc.lower()}."),
                ("assistant", f"Bună ziua! Sigur. Am liber {day_ro(at)}, la {doc}. Vă convine?"),
                ("user", rng.choice(["Da, perfect.", "Da, mulțumesc.", "Bine, rămâne așa."])),
                ("assistant", f"Gata, v-am programat {day_ro(at)}, la {doc}. Vă trimitem o reamintire cu o zi înainte."),
            ]
            for k, (role, text) in enumerate(lines):
                messages.append((cid, role, db.json([{"type": "text", "text": text}]), text, a["created"] + dt.timedelta(minutes=k)))
        outbound.append((business_id, p["id"], "whatsapp", None, f"Programare confirmată: {svc}, {day_ro(at)}, la {doc}. {NAME}", a["created"] + dt.timedelta(minutes=5)))
        if a["status"] != "cancelled" and at - dt.timedelta(days=1) < now:
            outbound.append((business_id, p["id"], "whatsapp", None, f"Reamintire: mâine, {day_ro(at)}, aveți programare la {NAME}.", at - dt.timedelta(days=1)))

    # Questions that ended without a booking: the calls and chats that were only asking.
    questions = [
        ("Cât costă o albire profesională?", "Albirea profesională costă 900 de lei și durează aproximativ o oră."),
        ("Aveți program sâmbăta?", "Da, sâmbăta suntem deschiși între 09:00 și 13:00."),
        ("Lucrați cu decontare CAS?", "Momentan nu lucrăm în decontare cu CAS. Vă pot spune prețurile serviciilor."),
        ("Mă doare o măsea de ieri, mă puteți primi azi?", "Îmi pare rău că vă doare. Vă pot căuta primul loc liber azi sau mâine dimineață."),
        ("Unde vă găsesc?", f"Ne găsiți pe Str. Exemplului 10, București."),
    ]
    for i in range(260):
        day = start + dt.timedelta(days=rng.randrange(0, (today - start).days))
        at = open_slot(rng, day) or dt.datetime.combine(day, dt.time(11), TZ)
        if at > now:
            continue
        p = rng.choice(patients)
        q, ans = rng.choice(questions)
        if rng.random() < 0.55:
            missed = rng.random() < 0.12
            calls.append(
                (business_id, f"demo:{uuid.uuid4().hex[:12]}", p["phone"],
                 "customer-did-not-answer" if missed else "customer-ended-call",
                 rng.randrange(5, 15) if missed else rng.randrange(30, 140),
                 None if missed else f"A întrebat: „{q}”", at, rng.random() < 0.35)
            )
        else:
            cid = str(uuid.uuid4())
            channel = rng.choice(["whatsapp", "whatsapp", "web"])
            escalated = at + dt.timedelta(minutes=3) if q.startswith("Mă doare") and rng.random() < 0.5 else None
            conversations.append((cid, business_id, p["id"], channel, f"demo:{cid}", at, at + dt.timedelta(minutes=2), escalated))
            for k, (role, text) in enumerate([("user", q), ("assistant", ans)]):
                messages.append((cid, role, db.json([{"type": "text", "text": text}]), text, at + dt.timedelta(minutes=k)))

    reviews = []
    bodies = {
        5: ["Foarte mulțumită, doamna doctor a fost foarte blândă.", "Profesioniști, recomand!", "Programare rapidă pe WhatsApp, totul a mers perfect."],
        4: ["Bine, doar că am așteptat 15 minute.", "Personal amabil, prețuri cam mari."],
        3: ["Ok, dar parcarea e o problemă."],
        2: ["Mi s-a mutat programarea de două ori."],
        1: ["Nu mi-a răspuns nimeni la telefon sâmbătă."],
    }
    for i in range(34):
        rating = rng.choices([5, 4, 3, 2, 1], [60, 22, 8, 6, 4])[0]
        at = dt.datetime.combine(start + dt.timedelta(days=rng.randrange(0, 180)), dt.time(rng.randrange(9, 21)), TZ)
        reply = "Vă mulțumim pentru apreciere!" if rating >= 4 and rng.random() < 0.7 else None
        reviews.append((business_id, f"demo-{i}", rng.choice(FIRST) + " " + rng.choice(LAST)[0] + ".", rating, rng.choice(bodies[rating]), reply, at + dt.timedelta(days=1) if reply else None, at))

    async with db.pool().acquire() as c:
        async with c.transaction():
            await c.executemany(
                "insert into contacts (id, business_id, name, phone, email, created_at) values ($1,$2,$3,$4,$5,$6)",
                [
                    (p["id"], business_id, p["name"], p["phone"], p["email"], first_seen.get(p["id"], dt.datetime.combine(start, dt.time(10), TZ)))
                    for p in patients
                ],
            )
            await c.executemany(
                """insert into appointments (id, business_id, contact_id, service_id, staff_id, starts_at, ends_at, status, source_channel, created_at)
                   values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
                [
                    (a["id"], business_id, a["contact"]["id"], service_ids[a["service"]], staff_ids[a["staff"]],
                     a["starts"], a["ends"], a["status"], a["channel"], a["created"])
                    for a in appointments
                ],
            )
            await c.executemany(
                """insert into calls (business_id, vapi_call_id, from_number, outcome, duration_s, summary, created_at)
                   values ($1, case when $8 then 'lk:' || $2 else $2 end, $3, $4, $5, $6, $7)""",
                calls,
            )
            await c.executemany(
                """insert into conversations (id, business_id, contact_id, channel, external_key, created_at, last_active_at, escalated_at)
                   values ($1,$2,$3,$4,$5,$6,$7,$8)""",
                [cv if len(cv) == 8 else (*cv, None) for cv in conversations],
            )
            await c.executemany(
                "insert into messages (conversation_id, role, content, text, created_at) values ($1,$2,$3::jsonb,$4,$5)",
                messages,
            )
            await c.executemany(
                "insert into outbound_messages (business_id, contact_id, channel, subject, text, sent_at) values ($1,$2,$3,$4,$5,$6)",
                outbound,
            )
            await c.executemany(
                """insert into reviews (business_id, external_id, author, rating, body, published_reply, published_at, created_at)
                   values ($1,$2,$3,$4,$5,$6,$7,$8)""",
                reviews,
            )
            # Three months of demo invoices, from the demo's own usage.
            for k in (3, 2, 1):
                first = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
                for _ in range(k - 1):
                    first = (first - dt.timedelta(days=1)).replace(day=1)
                last = (first + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
                minutes = sum(cl[4] for cl in calls if first <= cl[6].date() <= last) // 60
                lines = [
                    {"label": "Abonament Receptio (demo)", "quantity": 1, "unit": "lună", "unit_bani": 99000, "total_bani": 99000},
                    {"label": "Minute de convorbire", "quantity": minutes, "unit": "min", "unit_bani": 120, "total_bani": minutes * 120},
                ]
                subtotal = sum(line["total_bani"] for line in lines)
                vat = round(subtotal * 0.21)
                issued = dt.datetime.combine(last + dt.timedelta(days=1), dt.time(9), TZ)
                await c.execute(
                    """insert into invoices (business_id, number, period_start, period_end, lines, subtotal_bani, vat_bani, total_bani,
                                             status, issued_at, due_at, paid_at)
                       values ($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9,$10,$11,$12)""",
                    business_id, f"DEMO-{first:%Y%m}", first, last, db.json(lines), subtotal, vat, subtotal + vat,
                    "issued" if k == 1 else "paid", issued, (issued + dt.timedelta(days=15)).date(),
                    issued + dt.timedelta(days=rng.randrange(2, 12)) if k != 1 else None,
                )

    password = secrets.token_urlsafe(12)
    # A login left behind by a run that stopped halfway.
    stale = await db.fetchval("select id from auth.users where lower(email) = $1", EMAIL)
    if stale:
        await delete_auth_user(str(stale))
    user_id = await create_auth_user(EMAIL, password, "Demo Receptio")
    await db.execute(
        "insert into profiles (id, business_id, username, display_name, role) values ($1,$2,$3,$4,'owner')",
        user_id, business_id, EMAIL, "Demo",
    )
    print(f"{NAME}: {len(patients)} pacienți, {len(appointments)} programări, {len(calls)} apeluri, "
          f"{len(conversations)} conversații, {len(messages)} mesaje, {len(outbound)} mesaje trimise, {len(reviews)} recenzii")
    print(f"login: {EMAIL}  parola: {password}")


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--delete", action="store_true")
    args = parser.parse_args()
    await db.connect()
    try:
        await (delete() if args.delete else seed())
    finally:
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
