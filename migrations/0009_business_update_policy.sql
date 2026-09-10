-- The dashboard may edit its own business row.
--
-- Migration 0001 gave `businesses` a select policy and nothing else, so every
-- write from Setări was refused by RLS — and PostgREST reports a policy refusal
-- as zero rows updated, not as an error, so the form reported success and saved
-- nothing. Which columns may be written is settled separately, by the column
-- grants in migration 0007; this policy only settles which row.
drop policy if exists business_update on businesses;
create policy business_update on businesses
  for update
  using (id = auth_business_id())
  with check (id = auth_business_id());
