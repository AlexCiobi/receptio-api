-- The slot search now gives a service to the colleagues whose specialties
-- match it (`rank_staff` in app/repos.py). The lawyers' specialties named
-- their fields of law but not the consultation itself, so "Consultație
-- juridică" matched nobody and fell to everyone, the accountant included.
update kb_staff s set specialties = s.specialties || array['consultație juridică']
from businesses b
where b.id = s.business_id and b.slug = 'template-birou' and s.role = 'avocat'
  and not ('consultație juridică' = any(s.specialties));

-- And the accountant does the tax consultation, by name: a shared word
-- ("consultanță" / "consultație") is all the lawyers had in common with it.
update kb_staff s set specialties = s.specialties || array['consultanță fiscală']
from businesses b
where b.id = s.business_id and b.slug = 'template-birou' and s.role = 'expert contabil'
  and not ('consultanță fiscală' = any(s.specialties));
