-- A session id is not a phone number.
--
-- `ContactRepo.ensure` fell back to the conversation key when the channel had no
-- phone of its own, which is always the case for the website widget. So a web
-- booking wrote `web:sess-1789067799` into `contacts.phone`, and `notify.reach`
-- would cheerfully have tried to send a WhatsApp message to that string.
--
-- Identity and reachability are two different things. `channel_key` is how we
-- recognise the same visitor across a conversation; `phone` is how we reach a
-- person, and it stays empty until someone actually gives us one.
alter table contacts
  add column if not exists channel_key text;

-- Move the fakes out of the phone column.
update contacts
   set channel_key = phone, phone = null
 where phone is not null
   and phone !~ '^[+0-9][0-9 ().-]{5,}$';

create unique index if not exists contacts_channel_key_idx
  on contacts (business_id, channel_key)
  where channel_key is not null;
