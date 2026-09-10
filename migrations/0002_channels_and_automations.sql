-- Voice, reviews, outbound and the event outbox.

-- ---------------------------------------------------------------- business
alter table businesses
  add column if not exists voice_number            text unique,
  add column if not exists vapi_phone_number_id    text,
  add column if not exists review_url              text,
  add column if not exists google_calendar_id      text,
  add column if not exists google_refresh_token    text,
  add column if not exists booking_adapter         text not null default 'internal'
    check (booking_adapter in ('internal', 'google'));

-- ---------------------------------------------------------------- contacts
alter table contacts
  -- Honoured by app/voice/outbound.py before any call is placed.
  add column if not exists do_not_call boolean not null default false;

-- ------------------------------------------------------------------- calls
alter table calls
  add column if not exists direction text not null default 'inbound'
    check (direction in ('inbound', 'outbound')),
  add column if not exists summary text;

-- ------------------------------------------------------------------ events
alter table events
  -- Retry bookkeeping: a handler that throws leaves the row for another pass
  -- instead of failing the booking that emitted it.
  add column if not exists attempts   integer not null default 0,
  add column if not exists last_error text,
  -- Future-dated events are how reminders survive a restart.
  add column if not exists due_at     timestamptz;

drop index if exists events_processed_at_created_at_idx;
create index if not exists events_pending_idx
  on events (coalesce(due_at, created_at))
  where processed_at is null;

-- ----------------------------------------------------------------- reviews
create table if not exists reviews (
  id               uuid primary key default gen_random_uuid(),
  business_id      uuid not null references businesses(id) on delete cascade,
  source           text not null default 'google',
  external_id      text,
  author           text,
  rating           integer check (rating between 1 and 5),
  body             text,
  draft_reply      text,
  drafted_at       timestamptz,
  published_reply  text,
  published_at     timestamptz,
  created_at       timestamptz not null default now(),
  unique (business_id, source, external_id)
);

create index if not exists reviews_business_idx on reviews (business_id, created_at desc);

alter table reviews enable row level security;

do $$
begin
  if not exists (select 1 from pg_policies where tablename = 'reviews' and policyname = 'tenant_all') then
    create policy tenant_all on reviews for all
      using (business_id = auth_business_id())
      with check (business_id = auth_business_id());
  end if;
end $$;

-- Every automation a business can switch on, seeded off.
insert into automations (business_id, type, enabled, config)
select b.id, t.type, false, t.config
from businesses b,
 (values
   ('booking_confirmation', '{}'::jsonb),
   ('appointment_reminder', '{"hours_before": 24}'::jsonb),
   ('review_request',       '{"delay_hours": 3}'::jsonb),
   ('review_reply',         '{"auto_publish": false}'::jsonb)
 ) as t(type, config)
on conflict (business_id, type) do nothing;
