-- One row per contact, with the counts the Contacte page shows.
--
-- The alternative was fetching every conversation and call into the page and
-- counting them in JavaScript, which is fine at ten contacts and absurd at ten
-- thousand. `security_invoker` makes the view run as the caller, so the tenant
-- RLS policies on the underlying tables still apply — a view is otherwise a
-- hole straight through them.
create or replace view contact_overview
with (security_invoker = true) as
select
  c.id,
  c.business_id,
  c.name,
  c.phone,
  c.email,
  c.do_not_call,
  c.created_at,
  coalesce(calls.total, 0)                       as total_calls,
  coalesce(msgs.total, 0)                        as total_messages,
  greatest(c.created_at, coalesce(conv.last_active_at, c.created_at)) as last_contact,
  conv.channel                                   as preferred_channel
from contacts c
left join lateral (
  select count(*)::int as total
  from calls k
  join conversations cv on cv.id = k.conversation_id
  where cv.contact_id = c.id
) calls on true
left join lateral (
  select count(*)::int as total
  from messages m
  join conversations cv on cv.id = m.conversation_id
  where cv.contact_id = c.id and m.role = 'user'
) msgs on true
left join lateral (
  -- The channel they actually reach for, not the first one they tried.
  select cv.channel, max(cv.last_active_at) as last_active_at
  from conversations cv
  where cv.contact_id = c.id
  group by cv.channel
  order by count(*) desc, max(cv.last_active_at) desc
  limit 1
) conv on true;

grant select on contact_overview to anon, authenticated;
