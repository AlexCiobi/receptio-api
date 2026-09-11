-- Two workers, one outbox.
--
-- Seen on the day the playground went live: the laptop and the freshly
-- deployed Render instance both drained the same events table, both read the
-- same unprocessed row, and the customer got the cancellation twice. Nothing
-- exotic is needed to reproduce it — every deploy overlaps the old instance
-- with the new one for a few seconds.
--
-- A worker now claims rows before handling them. The claim is a lease, not a
-- lock: if the worker dies mid-handler the lease lapses and another picks the
-- row up, which is the same retry semantics the outbox already had.
alter table events add column if not exists claimed_at timestamptz;

create index if not exists events_claimable
  on events (coalesce(due_at, created_at))
  where processed_at is null;
