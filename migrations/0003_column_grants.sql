-- Secrets must not be readable with the anon key.
--
-- RLS is row-level: the `businesses` select policy lets an owner read their own
-- row, and that row carries the WhatsApp permanent token and the Google refresh
-- token. Every dashboard page runs in the browser with the anon key, so those
-- two columns were one `select *` away from the network tab.
--
-- Column privileges are the right tool, and they only work as a replacement:
-- a table-wide SELECT grant cannot be narrowed by revoking single columns, so
-- the grant is dropped and re-issued column by column. The service role bypasses
-- grants entirely, so the API keeps full access.
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    execute format('revoke select on businesses from %I', r);
    execute format(
      'grant select (id, slug, name, phone, address, email, timezone, locale,
                     whatsapp_phone_number_id, vapi_assistant_id, vapi_phone_number_id,
                     voice_number, widget_key, review_url, google_calendar_id,
                     booking_adapter, created_at)
       on businesses to %I', r);
  end loop;
end $$;
