-- Two things the dashboard needs and nothing else does.

-- 1. Whether the owner has seen an event.
--
-- The Notificări page is a view onto the event log. "Read" is a property of the
-- person looking, not of the event, but there is exactly one owner per business
-- here, so a column on the row is the honest size of the problem. If accounts
-- ever gain per-user inboxes this becomes a join table.
alter table events
  add column if not exists seen_at timestamptz;

-- 2. The Rapoarte page, in one round trip.
--
-- Counting calls, conversations and appointments per day in the page would mean
-- pulling every row of the period into JavaScript to bucket it. The database is
-- better at this and already knows the timezone.
create or replace function dashboard_report(p_business uuid, p_days int)
returns jsonb
language sql
stable
-- Invoker rights: the tenant RLS policies on the underlying tables still apply,
-- so this cannot be called with someone else's business id to any effect.
security invoker
as $$
with span as (
  select
    (now() - make_interval(days => p_days)) as since,
    coalesce((select timezone from businesses where id = p_business), 'Europe/Bucharest') as tz
),
days as (
  select generate_series(
    (date_trunc('day', (select (now() - make_interval(days => p_days - 1)) at time zone tz from span))),
    (date_trunc('day', (select now() at time zone tz from span))),
    interval '1 day'
  )::date as day
),
call_rows as (
  select (k.created_at at time zone (select tz from span))::date as day, k.duration_s
  from calls k where k.business_id = p_business and k.created_at >= (select since from span)
),
message_rows as (
  select (m.created_at at time zone (select tz from span))::date as day
  from messages m
  join conversations c on c.id = m.conversation_id
  where c.business_id = p_business
    and m.role = 'user'
    and m.created_at >= (select since from span)
),
appointment_rows as (
  select (a.created_at at time zone (select tz from span))::date as day,
         a.status, a.source_channel, a.service_id
  from appointments a
  where a.business_id = p_business and a.created_at >= (select since from span)
)
select jsonb_build_object(
  'days', (
    select coalesce(jsonb_agg(jsonb_build_object(
      'day', d.day,
      'calls', (select count(*) from call_rows r where r.day = d.day),
      'messages', (select count(*) from message_rows r where r.day = d.day),
      'appointments', (select count(*) from appointment_rows r where r.day = d.day)
    ) order by d.day), '[]'::jsonb)
    from days d
  ),
  'totals', jsonb_build_object(
    'calls', (select count(*) from call_rows),
    'messages', (select count(*) from message_rows),
    'appointments', (select count(*) from appointment_rows),
    'cancelled', (select count(*) from appointment_rows where status = 'cancelled'),
    'talk_seconds', (select coalesce(sum(duration_s), 0) from call_rows)
  ),
  'by_channel', (
    select coalesce(jsonb_object_agg(source_channel, n), '{}'::jsonb)
    from (
      select coalesce(source_channel, 'manual') as source_channel, count(*) as n
      from appointment_rows group by 1
    ) t
  ),
  'top_services', (
    select coalesce(jsonb_agg(jsonb_build_object('name', name, 'count', n) order by n desc), '[]'::jsonb)
    from (
      select coalesce(s.name, 'Fără serviciu') as name, count(*) as n
      from appointment_rows r
      left join kb_services s on s.id = r.service_id
      group by 1 order by n desc limit 6
    ) t
  ),
  'peak_hours', (
    select coalesce(jsonb_agg(jsonb_build_object('hour', hour, 'count', n) order by hour), '[]'::jsonb)
    from (
      select extract(hour from (a.starts_at at time zone (select tz from span)))::int as hour,
             count(*) as n
      from appointments a
      where a.business_id = p_business and a.created_at >= (select since from span)
      group by 1
    ) t
  )
);
$$;

grant execute on function dashboard_report(uuid, int) to authenticated;
