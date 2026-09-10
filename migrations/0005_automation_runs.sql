-- What each automation has actually done.
--
-- The dashboard needs to answer "is this thing working?", and the honest answer
-- is a count and a timestamp. Deriving it from the event log would mean the
-- dashboard reverse-engineering handler internals; the handler knows when it
-- did the work, so it records it.
alter table automations
  add column if not exists runs        integer not null default 0,
  add column if not exists last_run_at timestamptz;
