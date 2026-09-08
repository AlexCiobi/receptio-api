-- Recepta: initial schema.
--
-- Multi-tenant by construction: every row carries business_id, and RLS scopes
-- reads to the caller's own business. The FastAPI service connects with the
-- service_role key and enforces tenancy in application code.
--
-- Apply with:  supabase db push
--   or paste into the Supabase SQL editor.

create extension if not exists "pgcrypto";
create extension if not exists "citext";
create extension if not exists "vector";
create extension if not exists "btree_gist";

-- ---------------------------------------------------------------- tenancy --

create table businesses (
  id                        uuid primary key default gen_random_uuid(),
  slug                      text not null unique,
  name                      text not null,
  phone                     text,
  address                   text,
  email                     text,
  timezone                  text not null default 'Europe/Bucharest',
  locale                    text not null default 'ro',

  -- Inbound routing key for Meta Cloud API webhooks. A webhook arrives with
  -- value.metadata.phone_number_id; that is how we know which tenant it is for.
  whatsapp_phone_number_id  text unique,
  whatsapp_token            text,          -- per-tenant permanent token
  vapi_assistant_id         text unique,
  widget_key                text not null unique default encode(gen_random_bytes(16), 'hex'),

  created_at                timestamptz not null default now()
);

create table profiles (
  id            uuid primary key references auth.users(id) on delete cascade,
  business_id   uuid not null references businesses(id) on delete cascade,

  -- citext makes the login lookup case-insensitive at the column level, so no
  -- caller can forget to normalise. display_name preserves the casing the user
  -- actually typed -- that pair is the username-casing fix.
  username      citext not null unique,
  display_name  text not null,
  role          text not null default 'owner' check (role in ('owner', 'staff')),
  created_at    timestamptz not null default now()
);

create index on profiles (business_id);

-- --------------------------------------------------------- knowledge base --

create table kb_profile (
  business_id         uuid primary key references businesses(id) on delete cascade,
  greeting            text,
  hours               jsonb not null default '{}'::jsonb,
  policies            jsonb not null default '{}'::jsonb,
  escalation_sla      text,
  emergency_keywords  text[] not null default '{}',
  updated_at          timestamptz not null default now()
);

create table kb_services (
  id            uuid primary key default gen_random_uuid(),
  business_id   uuid not null references businesses(id) on delete cascade,
  name          text not null,
  description   text,
  duration_min  integer,
  price_display text,                       -- display string, never used for math
  active        boolean not null default true,
  sort_order    integer not null default 0
);

create index on kb_services (business_id) where active;

create table kb_staff (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  name         text not null,
  role         text,
  specialties  text[] not null default '{}',
  active       boolean not null default true
);

create index on kb_staff (business_id) where active;

create table kb_faqs (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  question     text not null,
  answer       text not null,
  category     text,
  active       boolean not null default true,
  sort_order   integer not null default 0
);

create index on kb_faqs (business_id) where active;

create table kb_documents (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  title        text not null,
  source       text,                        -- filename or URL
  raw_text     text,
  status       text not null default 'pending'
                 check (status in ('pending', 'indexing', 'indexed', 'failed')),
  error        text,
  created_at   timestamptz not null default now()
);

create index on kb_documents (business_id, status);

create table kb_chunks (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  document_id  uuid not null references kb_documents(id) on delete cascade,
  ordinal      integer not null,
  content      text not null,

  -- Lexical retrieval ships first: Romanian FTS is adequate for the handful of
  -- policy pages a clinic has, and needs no embedding vendor. The vector column
  -- is here so switching to semantic search is a backfill, not a migration.
  content_tsv  tsvector generated always as (to_tsvector('romanian', content)) stored,
  embedding    vector(1536),

  unique (document_id, ordinal)
);

create index on kb_chunks using gin (content_tsv);
create index on kb_chunks (business_id);
-- Create once embeddings are actually populated; an ivfflat index on an empty
-- table produces poor centroids.
-- create index on kb_chunks using ivfflat (embedding vector_cosine_ops) with (lists = 100);

-- --------------------------------------------------------- conversations --

create table contacts (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  name         text,
  phone        text,
  email        text,
  created_at   timestamptz not null default now(),
  unique (business_id, phone)
);

create table conversations (
  id             uuid primary key default gen_random_uuid(),
  business_id    uuid not null references businesses(id) on delete cascade,
  contact_id     uuid references contacts(id) on delete set null,
  channel        text not null check (channel in ('voice', 'whatsapp', 'web')),

  -- Phone number, Vapi call id, or web session id. Opaque to the core.
  external_key   text not null,
  state          jsonb not null default '{}'::jsonb,
  escalated_at   timestamptz,
  last_active_at timestamptz not null default now(),
  created_at     timestamptz not null default now(),

  unique (business_id, channel, external_key)
);

create index on conversations (business_id, last_active_at desc);

create table messages (
  id               uuid primary key default gen_random_uuid(),
  conversation_id  uuid not null references conversations(id) on delete cascade,
  role             text not null check (role in ('user', 'assistant')),

  -- Full Anthropic content blocks, including tool_use and tool_result. The demo
  -- persisted only prose, so the model had no memory that a tool had run.
  content          jsonb not null,
  text             text,                    -- flattened, for dashboard display
  created_at       timestamptz not null default now()
);

create index on messages (conversation_id, created_at);

-- Deduplication of inbound provider webhooks, with a TTL. The demo used an
-- unbounded in-memory set trimmed via set.pop(), which is arbitrary-order and
-- could evict a recent id and double-reply.
create table inbound_dedup (
  provider_message_id text primary key,
  seen_at             timestamptz not null default now()
);

create index on inbound_dedup (seen_at);

create table calls (
  id               uuid primary key default gen_random_uuid(),
  business_id      uuid not null references businesses(id) on delete cascade,
  conversation_id  uuid references conversations(id) on delete set null,
  vapi_call_id     text unique,
  from_number      text,
  transcript       text,
  outcome          text,
  duration_s       integer,
  recording_url    text,
  created_at       timestamptz not null default now()
);

create index on calls (business_id, created_at desc);

-- ----------------------------------------------------------- appointments --

create table appointments (
  id             uuid primary key default gen_random_uuid(),
  business_id    uuid not null references businesses(id) on delete cascade,
  contact_id     uuid not null references contacts(id) on delete cascade,
  service_id     uuid references kb_services(id) on delete set null,
  staff_id       uuid references kb_staff(id) on delete set null,
  starts_at      timestamptz not null,
  ends_at        timestamptz not null,
  status         text not null default 'confirmed'
                   check (status in ('confirmed', 'cancelled', 'completed', 'no_show')),
  source_channel text check (source_channel in ('voice', 'whatsapp', 'web', 'manual')),
  external_ref   text,                      -- id in Google Calendar / client PMS
  created_at     timestamptz not null default now(),

  check (ends_at > starts_at)
);

create index on appointments (business_id, starts_at);
create index on appointments (contact_id, status);

-- Prevents double-booking one staff member for any *overlapping* interval, not
-- merely an identical start time -- 10:00-10:30 and 10:15-10:45 must not both
-- be bookable. Enforced in the database so a race between two concurrent
-- channels (a call and a WhatsApp message arriving together) cannot win.
alter table appointments
  add constraint appointments_no_overlap
  exclude using gist (
    staff_id with =,
    tstzrange(starts_at, ends_at) with &&
  )
  where (status = 'confirmed' and staff_id is not null);

-- ------------------------------------------------------------ automations --

create table events (
  id            uuid primary key default gen_random_uuid(),
  business_id   uuid not null references businesses(id) on delete cascade,
  type          text not null,              -- booking.created, call.completed, ...
  payload       jsonb not null default '{}'::jsonb,
  processed_at  timestamptz,
  created_at    timestamptz not null default now()
);

-- Outbox: the worker polls unprocessed events oldest-first.
create index on events (processed_at, created_at) where processed_at is null;

create table automations (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  type         text not null,               -- review_request, email_reminder, ...
  enabled      boolean not null default false,
  config       jsonb not null default '{}'::jsonb,

  unique (business_id, type)
);

-- ------------------------------------------------------------------- RLS --

alter table businesses     enable row level security;
alter table profiles       enable row level security;
alter table kb_profile     enable row level security;
alter table kb_services    enable row level security;
alter table kb_staff       enable row level security;
alter table kb_faqs        enable row level security;
alter table kb_documents   enable row level security;
alter table kb_chunks      enable row level security;
alter table contacts       enable row level security;
alter table conversations  enable row level security;
alter table messages       enable row level security;
alter table calls          enable row level security;
alter table appointments   enable row level security;
alter table events         enable row level security;
alter table automations    enable row level security;
alter table inbound_dedup  enable row level security;   -- service_role only

-- Stable helper; `security definer` so the policy itself does not recurse
-- through profiles' own RLS.
create or replace function auth_business_id()
returns uuid
language sql
stable
security definer
set search_path = public
as $$
  select business_id from profiles where id = auth.uid();
$$;

create policy own_business on businesses
  for select using (id = auth_business_id());

create policy own_profile on profiles
  for select using (business_id = auth_business_id());

do $$
declare
  t text;
begin
  foreach t in array array[
    'kb_profile', 'kb_services', 'kb_staff', 'kb_faqs', 'kb_documents',
    'kb_chunks', 'contacts', 'conversations', 'calls', 'appointments',
    'events', 'automations'
  ] loop
    execute format(
      'create policy tenant_all on %I for all
         using (business_id = auth_business_id())
         with check (business_id = auth_business_id())', t);
  end loop;
end $$;

-- messages has no business_id of its own; scope through its conversation.
create policy tenant_messages on messages
  for all
  using (exists (
    select 1 from conversations c
    where c.id = messages.conversation_id
      and c.business_id = auth_business_id()))
  with check (exists (
    select 1 from conversations c
    where c.id = messages.conversation_id
      and c.business_id = auth_business_id()));
