# Receptio API — the shared brain

One orchestration layer behind three channels: phone (Vapi), WhatsApp (Meta
Cloud API), and the website widget. Voice, WhatsApp and web chat are thin
adapters; all prompting, intent handling, Knowledge Base retrieval and action
execution live in `app/core`.

## Why it is structured this way

The product's core promise is that the three channels give the same answers. A
convention ("please don't put prompt text in the channel") does not survive six
months of feature work, so it is enforced by a test instead:

```
pytest tests/test_channel_isolation.py
```

It walks the AST of every file under `app/channels/` and fails the build if one
imports `anthropic`, `app.core.prompt`, `app.core.tools` or `app.kb`, or carries
a string literal large enough to be a smuggled prompt. The only sanctioned entry
point is `Orchestrator.respond()`.

## Layout

```
app/
  core/           the brain — channel-agnostic
    orchestrator.py   respond(ctx, text) -> Reply. The single entry point.
    prompt.py         the only place prompt text exists
    tools.py          tool schemas + dispatch
    deps.py           ports the core depends on (protocols, not classes)
  kb/             Knowledge Base assembly + document ingest
  channels/       whatsapp/ web/ voice/ — adapters only
  booking/        BookingAdapter protocol; internal + Google Calendar impls
  events/         outbox event bus for automations
  models/         pydantic domain types
migrations/       0001_init.sql — apply before running
```

## Knowledge Base: one source of truth

`kb/service.py` assembles a `KnowledgeBase` per business. Everything else reads
from it — no channel touches KB tables directly.

Structured facts (hours, services, staff, policies, FAQs) are rendered into the
cached system prompt on every request. Freeform documents are **not**: they are
chunked, indexed, and exposed to the model as a `search_knowledge` tool, so the
cached prefix stays small and voice latency stays predictable. The tool is only
offered when the business actually has indexed documents.

Retrieval ships on Postgres full-text search with the `romanian` configuration.
The `kb_chunks.embedding vector(1536)` column exists so moving to semantic
search is a backfill rather than a migration — see the note in the SQL.

## Prompt caching

`build_system_prompt` returns two blocks: a stable business/behaviour prefix with
a `cache_control` breakpoint, and a volatile tail holding the current date. Never
move per-request values into block 0 — `demo-dentplus` interpolated
`datetime.now()` into its single system string and invalidated the cache on every
request. `tests/test_prompt.py` guards this.

Verify in production by checking `usage.cache_read_input_tokens > 0` on the
second message of a conversation; the orchestrator logs it on every call.

## WhatsApp provider: Meta Cloud API

Chosen over Twilio and 360dialog:

- The demo already implements it, so the integration is proven.
- No per-message BSP markup — relevant at Romanian SMB price points.
- Direct Graph API access; no third abstraction between us and Meta.

The cost is that Business verification and number provisioning are ours to do
per client. Per-tenant credentials (`whatsapp_phone_number_id`, `whatsapp_token`)
live on the `businesses` row, so one deployment serves every client; inbound
webhooks route by `value.metadata.phone_number_id`.

Every inbound POST is verified against `X-Hub-Signature-256` using
`WHATSAPP_APP_SECRET`, and **fails closed** if that secret is unset.

### The reminder is a template message

WhatsApp allows free text only within 24 hours of the customer's last message.
The confirmation goes out seconds after the booking and is fine; the reminder
goes out the day before and is not. It is sent as a pre-approved **template**
(`notify.reach_template`), with SMS/email carrying the rendered text instead.

Every client registers this template in their own WhatsApp Business Account
(Meta Business Suite → WhatsApp Manager → Message templates), **category
Utility, language Romanian**, under the name in
`businesses.whatsapp_reminder_template` (default `recepta_reminder`):

```
Bună ziua! Vă reamintim programarea la {{1}} pe {{2}}, ora {{3}}. Dacă nu mai puteți ajunge, vă rugăm să ne anunțați la {{4}}. Vă mulțumim!
```

Sample values for the review form: `Clinica Aurora`, `17.09.2026`, `10:00`,
`0745 100 200`. Approval usually takes minutes to a few hours. The body must
match `REMINDER_TEMPLATE_BODY` in `app/events/handlers/automations.py`
placeholder for placeholder — the parameters are sent positionally. (Meta
rejects a body that ends on a variable, hence the closing "Vă mulțumim!".)

## Onboarding a client

There is no signup. The person onboarding the client runs:

```bash
PYTHONPATH=. .venv/bin/python -m scripts.onboard \
  --name "Clinica Aurora" --email patron@aurora.ro --owner "Dr. Pop" \
  --phone "0745 100 200" --address "Str. Florilor 12" --template template-clinica
```

It creates the Supabase Auth user (confirmed, password generated and printed
once), the `businesses` row (the trigger seeds its automations, switched off),
the owner `profiles` row, and copies the niche template's Knowledge Base as a
starting point. It prints the dashboard login and the widget snippet. It
refuses to run twice for the same email or slug; `--delete SLUG` undoes one.

## Setup

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env          # fill in the keys
.venv/bin/python -m pytest -q
.venv/bin/uvicorn app.main:app --reload --port 8000
```

Apply `migrations/0001_init.sql` via `supabase db push` or the SQL editor before
running against real data.

## Deploy

Railway, via `Procfile` / `nixpacks.toml` / `runtime.txt`.

## Inherited defects deliberately not carried over

From `demo-dentplus`, each now covered by schema constraints or tests:

| Defect | Fix |
|---|---|
| Every patient's name and booking rendered into every system prompt | KB carries no other contacts' data; `test_prompt_never_contains_other_customers` |
| Cancel matched on customer name alone — anyone could cancel a stranger's booking | `BookingAdapter.cancel` is scoped to `contact_id` |
| Webhook accepted unsigned POSTs from anyone | HMAC verification, fails closed; `test_whatsapp_webhook.py` |
| `datetime.now()` inside the cached prompt prefix | volatile block after the breakpoint |
| Tool results never persisted — model forgot a booking had happened | `messages.content jsonb` stores full blocks |
| Only one tool round-trip supported | `MAX_TOOL_ROUNDS` loop |
| Dedup set trimmed with `set.pop()`, could evict recent ids and double-reply | `inbound_dedup` table with TTL |
| In-memory sessions, broken with >1 worker | Postgres-backed conversation store |
| Blocking `httpx`/`anthropic` calls inside `async def` | async clients throughout |
| No overlap check — two channels could double-book one slot | `appointments_no_overlap` GiST exclusion constraint |

## Publicare

Imaginea din `Dockerfile` rulează pe orice gazdă care acceptă Docker. Serviciul
trebuie să fie unul de lungă durată, nu serverless: pe lângă webhook-uri, ține un
worker care procesează coada de evenimente (`app/events/bus.py`), iar
reamintirile depind de el.

Variabile obligatorii: `ANTHROPIC_API_KEY`, `DATABASE_URL`,
`SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_URL`. Pentru canale, în plus:
`WHATSAPP_VERIFY_TOKEN` și `WHATSAPP_APP_SECRET`, respectiv `VAPI_API_KEY` și
`VAPI_SECRET`. `PUBLIC_URL` trebuie să fie adresa publică — Vapi sună înapoi la
ea pentru unelte și pentru raportul de final de apel.

`DATABASE_URL` folosește pooler-ul Supabase pe portul 6543, care nu suportă
statement-uri pregătite; de aceea pool-ul pornește cu `statement_cache_size=0`.

Verificare după publicare:

```
curl https://<adresa>/health      # {"status":"ok","service":"recepta-api"}
curl https://<adresa>/health/db   # numără tabelele; dovedește că baza răspunde
```

Apoi în Vercel: `NEXT_PUBLIC_API_URL=https://<adresa>`, altfel dashboard-ul nu
oferă codul de chat, pentru că nu are de unde să-l încarce.
