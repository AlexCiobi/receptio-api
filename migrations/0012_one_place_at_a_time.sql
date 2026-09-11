-- A person cannot be in two appointments at once.
--
-- Found by the first booking made through the playground: the model called
-- book_appointment twice in one turn, once naming the dentist and once not,
-- and both rows went in. The exclusion constraint guards the *staff member's*
-- time, so two different dentists at the same hour for the same patient was,
-- to the database, perfectly fine. It is not. Enforced here, not in the
-- prompt: a model that is told "call this once" will still, sometimes, not.
create unique index if not exists appointments_one_place_at_a_time
  on appointments (business_id, contact_id, starts_at)
  where status = 'confirmed';
