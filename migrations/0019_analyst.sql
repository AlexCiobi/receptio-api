-- The Analyst: a paid dashboard tab where the owner asks questions of their
-- own data and Claude answers from it (app/analyst).
--
-- The model writes SQL. Three walls keep that SQL to one business and to
-- reading, and each holds on its own if another one fails:
--   1. app/analyst/sql_guard.py lets through one SELECT over the views below,
--      with functions from a list (no set_config, no pg_*, no dblink);
--   2. the query runs as `receptio_analyst`, a role that can read the views
--      in schema `analyst` and nothing else, in a READ ONLY transaction;
--   3. every view filters on `analyst.current_business()`, which the API sets
--      for the transaction from the dashboard session, never from the model.
--
-- Additive only: nothing existing is changed or dropped.

-- ------------------------------------------------------------ the switch --
alter table businesses
  add column if not exists analyst_enabled boolean not null default false;

grant select (analyst_enabled) on businesses to anon, authenticated;
-- The Analyst page marks the demo clinic as such.
grant select (is_sandbox) on businesses to authenticated;

-- ------------------------------------------------------------- invoices --
-- What Receptio bills a business: subscription and usage. Written by
-- scripts/invoice.py, read by the dashboard's Facturi page. Amounts in bani
-- (1/100 RON) so nothing is ever summed in floating point.
create table if not exists invoices (
  id            uuid primary key default gen_random_uuid(),
  business_id   uuid not null references businesses(id) on delete cascade,
  number        text not null unique,
  period_start  date not null,
  period_end    date not null,
  lines         jsonb not null default '[]'::jsonb,   -- [{label, quantity, unit, unit_bani, total_bani}]
  subtotal_bani bigint not null default 0,
  vat_bani      bigint not null default 0,
  total_bani    bigint not null default 0,
  currency      text not null default 'RON',
  status        text not null default 'draft'
                  check (status in ('draft', 'issued', 'paid', 'cancelled')),
  issued_at     timestamptz,
  due_at        date,
  paid_at       timestamptz,
  pdf_url       text,
  created_at    timestamptz not null default now(),
  check (period_end >= period_start)
);
create index if not exists invoices_business on invoices (business_id, period_start desc);

-- ------------------------------------------------- the Analyst's own rows --
create table if not exists analyst_threads (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  user_id      uuid,
  title        text not null default 'Discuție nouă',
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now()
);
create index if not exists analyst_threads_business on analyst_threads (business_id, updated_at desc);

-- One row per message sent to or received from the model, in order. `content`
-- is the exact block list, replayed unchanged on the next turn (thinking
-- blocks are only valid in the conversation that produced them).
create table if not exists analyst_messages (
  id           uuid primary key default gen_random_uuid(),
  thread_id    uuid not null references analyst_threads(id) on delete cascade,
  business_id  uuid not null references businesses(id) on delete cascade,
  seq          integer not null,
  role         text not null check (role in ('user', 'assistant')),
  content      jsonb not null,
  text         text,                 -- what the owner saw, for the history
  ui           jsonb,                -- tables and proposals shown with it
  usage        jsonb,
  created_at   timestamptz not null default now(),
  unique (thread_id, seq)
);

create table if not exists analyst_datasets (
  id           uuid primary key default gen_random_uuid(),
  thread_id    uuid not null references analyst_threads(id) on delete cascade,
  business_id  uuid not null references businesses(id) on delete cascade,
  title        text,
  sql          text not null,
  columns      jsonb not null,
  rows         jsonb not null,       -- at most 500 kept
  row_count    integer not null,
  truncated    boolean not null default false,
  created_at   timestamptz not null default now()
);

create table if not exists analyst_proposals (
  id           uuid primary key default gen_random_uuid(),
  thread_id    uuid not null references analyst_threads(id) on delete cascade,
  business_id  uuid not null references businesses(id) on delete cascade,
  contact_id   uuid references contacts(id) on delete set null,
  channel      text not null default 'whatsapp' check (channel in ('whatsapp')),
  text         text not null,
  reason       text,
  status       text not null default 'pending'
                 check (status in ('pending', 'approved', 'rejected', 'sent', 'manual', 'failed')),
  decided_at   timestamptz,
  sent_at      timestamptz,
  created_at   timestamptz not null default now()
);
create index if not exists analyst_proposals_thread on analyst_proposals (thread_id, created_at);

create table if not exists analyst_feedback (
  id           uuid primary key default gen_random_uuid(),
  message_id   uuid not null unique references analyst_messages(id) on delete cascade,
  business_id  uuid not null references businesses(id) on delete cascade,
  rating       smallint not null check (rating in (-1, 1)),
  created_at   timestamptz not null default now()
);

do $$
declare
  t text;
begin
  foreach t in array array[
    'invoices', 'analyst_threads', 'analyst_messages', 'analyst_datasets',
    'analyst_proposals', 'analyst_feedback'
  ] loop
    execute format('alter table %I enable row level security', t);
    execute format('drop policy if exists tenant_read on %I', t);
    -- Read-only for the dashboard: every write goes through the API.
    execute format(
      'create policy tenant_read on %I for select using (business_id = auth_business_id())', t);
    execute format('grant select on %I to authenticated', t);
  end loop;
end $$;

-- ------------------------------------------------------ the read-only role --
do $$
begin
  if not exists (select 1 from pg_roles where rolname = 'receptio_analyst') then
    create role receptio_analyst nologin noinherit;
  end if;
end $$;

-- The API's own user switches into it with SET LOCAL ROLE.
grant receptio_analyst to postgres;

create schema if not exists analyst;
revoke all on schema analyst from public;
grant usage on schema analyst to receptio_analyst;

create or replace function analyst.current_business()
returns uuid
language sql
stable
as $$
  select nullif(current_setting('analyst.business_id', true), '')::uuid;
$$;
revoke all on function analyst.current_business() from public;
grant execute on function analyst.current_business() to receptio_analyst;

-- The views run with their owner's rights, so the role needs no grant on the
-- tables underneath; it gets the rows of one business and only these columns.
create or replace view analyst.business with (security_barrier) as
  select b.name, b.timezone, b.address, b.phone, b.website, b.created_at
  from public.businesses b
  where b.id = analyst.current_business();

create or replace view analyst.contacts with (security_barrier) as
  select c.id, c.name, c.phone, c.email, c.created_at
  from public.contacts c
  where c.business_id = analyst.current_business();

create or replace view analyst.services with (security_barrier) as
  select s.id, s.name, s.description, s.duration_min, s.price_display, s.active
  from public.kb_services s
  where s.business_id = analyst.current_business();

create or replace view analyst.staff with (security_barrier) as
  select s.id, s.name, s.role, s.specialties, s.active
  from public.kb_staff s
  where s.business_id = analyst.current_business();

create or replace view analyst.appointments with (security_barrier) as
  select a.id, a.contact_id, c.name as contact_name, c.phone as contact_phone,
         a.service_id, s.name as service_name, a.staff_id, st.name as staff_name,
         a.starts_at, a.ends_at, a.status, a.source_channel, a.created_at
  from public.appointments a
  join public.contacts c on c.id = a.contact_id
  left join public.kb_services s on s.id = a.service_id
  left join public.kb_staff st on st.id = a.staff_id
  where a.business_id = analyst.current_business();

create or replace view analyst.conversations with (security_barrier) as
  select v.id, v.contact_id, v.channel, v.escalated_at, v.last_active_at, v.created_at
  from public.conversations v
  where v.business_id = analyst.current_business();

create or replace view analyst.messages with (security_barrier) as
  select m.id, m.conversation_id, v.contact_id, v.channel, m.role, m.text, m.created_at
  from public.messages m
  join public.conversations v on v.id = m.conversation_id
  where v.business_id = analyst.current_business();

create or replace view analyst.calls with (security_barrier) as
  select k.id, k.from_number, c.id as contact_id, c.name as contact_name,
         case when k.vapi_call_id like 'lk:%' then 'livekit' else 'vapi' end as line,
         k.direction, k.outcome, k.duration_s, k.summary, k.transcript, k.created_at
  from public.calls k
  left join public.contacts c on c.business_id = k.business_id and c.phone = k.from_number
  where k.business_id = analyst.current_business();

create or replace view analyst.outbound_messages with (security_barrier) as
  select o.id, o.contact_id, o.channel, o.subject, o.text, o.sent_at
  from public.outbound_messages o
  where o.business_id = analyst.current_business();

create or replace view analyst.reviews with (security_barrier) as
  select r.id, r.source, r.author, r.rating, r.body, r.published_reply, r.published_at, r.created_at
  from public.reviews r
  where r.business_id = analyst.current_business();

create or replace view analyst.invoices with (security_barrier) as
  select i.id, i.number, i.period_start, i.period_end, i.lines, i.subtotal_bani, i.vat_bani,
         i.total_bani, i.currency, i.status, i.issued_at, i.due_at, i.paid_at
  from public.invoices i
  where i.business_id = analyst.current_business();

grant select on all tables in schema analyst to receptio_analyst;
