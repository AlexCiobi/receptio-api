-- Where to reach a human, and a lock on what the dashboard may write.
--
-- `alert_owner` was sending the "a client needs someone" message to
-- `businesses.phone` — the number printed on the door, which in a clinic rings
-- at the same reception desk that is already busy. These are the numbers a
-- manager actually answers, and they are editable from Setări.
alter table businesses
  add column if not exists escalation_phone text,
  add column if not exists escalation_email text,
  add column if not exists website          text;

-- The dashboard held a table-wide UPDATE grant, which covered the WhatsApp
-- token, the Google refresh token, and every routing key — `widget_key`,
-- `voice_number`, `whatsapp_phone_number_id`. RLS keeps a tenant inside their
-- own row but says nothing about which columns of it they may rewrite, and a
-- tenant editing their own routing keys breaks inbound delivery in a way that
-- looks like our outage. Same shape as migration 0003: drop the wide grant,
-- re-issue it column by column.
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    execute format(
      'grant select (escalation_phone, escalation_email, website) on businesses to %I', r);
    execute format('revoke update on businesses from %I', r);
    execute format(
      'grant update (name, phone, email, address, website, timezone,
                     escalation_phone, escalation_email, review_url)
       on businesses to %I', r);
  end loop;
end $$;
