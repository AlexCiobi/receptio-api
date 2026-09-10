-- Every business gets its automation rows the moment it exists.
--
-- Migration 0002 seeded the four rows for the businesses that existed then, so
-- any business created afterwards had none. The dashboard rendered defaults and
-- looked correct, but the toggle issued an UPDATE that matched zero rows and
-- reported success — the worst possible failure: a switch that flips on screen
-- and changes nothing.
create or replace function seed_automations()
returns trigger
language plpgsql
as $$
begin
  insert into automations (business_id, type, enabled, config)
  values
    (new.id, 'booking_confirmation', false, '{}'::jsonb),
    (new.id, 'appointment_reminder', false, '{"hours_before": 24}'::jsonb),
    (new.id, 'review_request',       false, '{"delay_hours": 3}'::jsonb),
    (new.id, 'review_reply',         false, '{"auto_publish": false}'::jsonb)
  on conflict (business_id, type) do nothing;
  return new;
end;
$$;

drop trigger if exists seed_automations_on_business on businesses;
create trigger seed_automations_on_business
  after insert on businesses
  for each row execute function seed_automations();

-- Backfill whatever the gap left behind.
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
