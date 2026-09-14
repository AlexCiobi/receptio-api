-- WhatsApp lets a business write freely only within 24 hours of the customer's
-- last message. The confirmation goes out seconds after the booking and is
-- fine. The reminder goes out the day before the appointment — outside that
-- window in every realistic case — and Meta rejects it unless it is a
-- pre-approved *template* message. Until now the reminder was sent as free
-- text, so on a real account it would have failed quietly.
--
-- Templates are approved per client account (WABA), so the name is per
-- business. The default is the name we ask every client to register the
-- template under; the body they submit is in the vault and in README.
alter table businesses
  add column if not exists whatsapp_reminder_template text not null default 'recepta_reminder',
  add column if not exists whatsapp_template_language text not null default 'ro';

-- Readable by the dashboard's Integrări page, like the other WhatsApp columns.
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    execute format(
      'grant select (whatsapp_reminder_template, whatsapp_template_language) on businesses to %I', r);
  end loop;
end $$;
