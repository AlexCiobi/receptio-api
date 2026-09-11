-- Playground: a public demo site where a prospect talks to the receptionist of
-- a business in their own niche and watches the diary fill up.
--
-- Two kinds of business are added. A *template* is a fully populated Knowledge
-- Base for one niche that nobody ever talks to. A *sandbox* is a copy of a
-- template made for one visitor, with an expiry; it owns everything the visitor
-- does and is deleted whole by cascade when it expires. Sandboxes are how two
-- prospects can both book "tomorrow at ten" without seeing each other.

alter table businesses
  add column if not exists is_template          boolean not null default false,
  add column if not exists is_sandbox           boolean not null default false,
  add column if not exists template_slug        text,
  add column if not exists expires_at           timestamptz,
  add column if not exists created_by_ip        text,
  -- The number the visitor "calls from" in the voice demo. On a real call the
  -- carrier supplies it; here the visitor types it (or gets a placeholder), so
  -- the confirmation message has somewhere to go.
  add column if not exists sandbox_caller_phone text;

create index if not exists businesses_sandbox_expiry
  on businesses (expires_at) where is_sandbox;

create index if not exists businesses_sandbox_ip
  on businesses (created_by_ip, created_at) where is_sandbox;

-- ------------------------------------------------------ outbound messages --
--
-- What `notify.reach` actually sent, and on which pipe. Until now the only
-- record was a log line, which the playground cannot show and the dashboard
-- cannot either. `channel = 'none'` is a message that had nowhere to go — a
-- website visitor who never left a number — and is recorded on purpose: the
-- business owner should see that gap, not a silent nothing.
create table if not exists outbound_messages (
  id           uuid primary key default gen_random_uuid(),
  business_id  uuid not null references businesses(id) on delete cascade,
  contact_id   uuid references contacts(id) on delete set null,
  channel      text not null check (channel in ('whatsapp', 'sms', 'email', 'none')),
  subject      text,
  text         text not null,
  sent_at      timestamptz not null default now()
);

create index if not exists outbound_messages_business
  on outbound_messages (business_id, sent_at desc);

alter table outbound_messages enable row level security;

drop policy if exists tenant_all on outbound_messages;
create policy tenant_all on outbound_messages for all
  using (business_id = auth_business_id())
  with check (business_id = auth_business_id());

grant select on outbound_messages to anon, authenticated;

-- ------------------------------------------------------------- templates --
--
-- Four niches. Each is a plausible small Romanian business with prices,
-- durations, staff and the questions people actually ask. The restaurant has
-- no staff in the human sense, so its tables are the bookable resources — that
-- is what lets the exclusion constraint on appointments refuse a double booking
-- of the same table, exactly as it refuses the same dentist.

do $$
declare
  b uuid;
begin
  -- ---------------------------------------------------------- clinic --
  insert into businesses (slug, name, phone, address, email, is_template, review_url)
  values ('template-clinica', 'Clinica Dentară Aurora', '0745 100 200',
          'Str. Florilor 12, București', 'contact@aurora-dent.ro', true,
          'https://g.page/r/aurora-dent/review')
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Clinica Dentară Aurora. Cu ce vă pot ajuta?',
    '{"Luni-Vineri": "09:00-19:00", "Sâmbătă": "09:00-14:00", "Duminică": "închis"}'::jsonb,
    '{"cancellation": "Anularea se face cu cel puțin 24 de ore înainte, fără costuri.",
      "deposit": "Nu se percepe avans pentru consultații.",
      "late_arrival": "La întârzieri peste 15 minute programarea poate fi reprogramată."}'::jsonb,
    'un coleg revine în 10-15 minute',
    array['durere', 'sângerare', 'rupt', 'umflat', 'urgent']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Consultație', 'Examinare completă și plan de tratament', 30, '150 RON', 1),
    (b, 'Detartraj cu air-flow', 'Igienizare profesională completă', 45, '300 RON', 2),
    (b, 'Obturație', 'Plombă fizionomică, culoarea dintelui', 60, '250-400 RON', 3),
    (b, 'Albire profesională', 'Albire în cabinet, o singură ședință', 90, '900 RON', 4),
    (b, 'Extracție simplă', 'Cu anestezie locală', 45, '200-350 RON', 5),
    (b, 'Consult ortodonție', 'Evaluare pentru aparat dentar', 30, '200 RON', 6);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Dr. Andreea Pop', 'medic primar', array['implantologie', 'chirurgie orală']),
    (b, 'Dr. Mihai Stan', 'medic specialist', array['ortodonție']),
    (b, 'Dr. Elena Rusu', 'medic dentist', array['estetică dentară', 'albire']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Lucrați cu Casa de Asigurări?', 'Nu, clinica este exclusiv privată. Eliberăm însă documente pentru decontare la asigurările private.', 'plată', 1),
    (b, 'Se poate plăti cu cardul?', 'Da, acceptăm plata cu cardul și în rate fără dobândă prin partenerii noștri, pentru tratamente peste 1.000 RON.', 'plată', 2),
    (b, 'Primiți copii?', 'Da, tratăm copii de la 3 ani. Prima vizită este de acomodare, fără intervenții.', 'general', 3),
    (b, 'Aveți parcare?', 'Da, două locuri rezervate în fața clinicii, marcate Aurora.', 'acces', 4);

  -- ----------------------------------------------------------- salon --
  insert into businesses (slug, name, phone, address, email, is_template, review_url)
  values ('template-salon', 'Salon Velvet', '0733 300 400',
          'Bd. Unirii 45, Cluj-Napoca', 'salut@velvet.ro', true,
          'https://g.page/r/salon-velvet/review')
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună, Salon Velvet, sunt asistenta virtuală. Cu ce te pot ajuta?',
    '{"Luni-Vineri": "10:00-20:00", "Sâmbătă": "10:00-18:00", "Duminică": "închis"}'::jsonb,
    '{"cancellation": "Te rugăm să anulezi cu minimum 12 ore înainte. La două neprezentări consecutive cerem avans.",
      "deposit": "Pentru vopsit și tratamente peste 300 RON cerem un avans de 50 RON.",
      "late_arrival": "Peste 15 minute întârziere, serviciul poate fi scurtat sau reprogramat."}'::jsonb,
    'o colegă revine în câteva minute',
    array['alergie', 'arsură', 'reclamație']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Tuns femei', 'Spălat, tuns, coafat', 60, '120 RON', 1),
    (b, 'Tuns bărbați', 'Tuns și styling', 30, '70 RON', 2),
    (b, 'Vopsit rădăcină', 'Vopsea profesională, fără amoniac', 90, '250 RON', 3),
    (b, 'Balayage', 'Tehnică manuală, include tonare', 180, '450-650 RON', 4),
    (b, 'Coafat ocazie', 'Coafură pentru eveniment', 60, '150 RON', 5),
    (b, 'Tratament keratină', 'Netezire și hidratare', 120, '400 RON', 6);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Ioana', 'hairstylist senior', array['balayage', 'colorimetrie']),
    (b, 'Raluca', 'hairstylist', array['tuns', 'coafat ocazie']),
    (b, 'Vlad', 'barber', array['tuns bărbați', 'barbă']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Pot veni fără programare?', 'Se poate, dar nu garantăm loc. Recomandăm programarea, mai ales vinerea și sâmbăta.', 'programări', 1),
    (b, 'Ce produse folosiți?', 'Lucrăm cu L''Oréal Professionnel și Kérastase.', 'produse', 2),
    (b, 'Faceți și manichiură?', 'Nu, salonul este dedicat exclusiv părului.', 'servicii', 3),
    (b, 'Aveți vouchere cadou?', 'Da, pentru orice sumă de la 100 RON, valabile 6 luni.', 'plată', 4);

  -- ------------------------------------------------------- restaurant --
  insert into businesses (slug, name, phone, address, email, is_template, review_url)
  values ('template-restaurant', 'Bistro La Fereastră', '0722 500 600',
          'Str. Lipscani 8, București', 'rezervari@lafereastra.ro', true,
          'https://g.page/r/la-fereastra/review')
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Bistro La Fereastră. Doriți o rezervare?',
    '{"Luni-Joi": "12:00-23:00", "Vineri-Sâmbătă": "12:00-23:30", "Duminică": "12:00-22:00"}'::jsonb,
    '{"cancellation": "Rezervările se pot anula gratuit până la 2 ore înainte.",
      "deposit": "Pentru grupuri de peste 8 persoane cerem confirmare telefonică și un avans de 100 RON.",
      "late_arrival": "Masa se păstrează 15 minute după ora rezervării."}'::jsonb,
    'șeful de sală revine în câteva minute',
    array['alergie', 'intoxicație', 'reclamație']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Masă 2 persoane', 'Rezervare pentru două persoane', 120, 'fără cost de rezervare', 1),
    (b, 'Masă 4 persoane', 'Rezervare pentru patru persoane', 120, 'fără cost de rezervare', 2),
    (b, 'Masă 6-8 persoane', 'Masă mare, la fereastră dacă e disponibilă', 150, 'fără cost de rezervare', 3),
    (b, 'Eveniment privat', 'Salonul mic, până la 20 de persoane', 240, 'de la 150 RON/persoană', 4);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Masa 1', 'masă', array['2 persoane', 'la fereastră']),
    (b, 'Masa 2', 'masă', array['4 persoane']),
    (b, 'Masa 3', 'masă', array['4 persoane', 'la fereastră']),
    (b, 'Masa 4', 'masă', array['6-8 persoane']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Aveți opțiuni vegetariene?', 'Da, avem meniu vegetarian și două feluri vegane în fiecare zi.', 'meniu', 1),
    (b, 'Se poate veni cu copii?', 'Da, avem scaune pentru copii și un meniu dedicat.', 'general', 2),
    (b, 'Aveți terasă?', 'Da, terasa e deschisă din mai până în septembrie, în funcție de vreme.', 'general', 3),
    (b, 'Care e prețul mediu al unei cine?', 'Aproximativ 150-200 RON de persoană, cu un pahar de vin.', 'meniu', 4);

  -- ---------------------------------------------------------- service --
  insert into businesses (slug, name, phone, address, email, is_template, review_url)
  values ('template-service', 'AutoTehnic Service', '0740 700 800',
          'Șos. Chitilei 210, București', 'programari@autotehnic.ro', true,
          'https://g.page/r/autotehnic/review')
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, AutoTehnic Service. Cu ce vă pot ajuta?',
    '{"Luni-Vineri": "08:00-18:00", "Sâmbătă": "09:00-14:00", "Duminică": "închis"}'::jsonb,
    '{"cancellation": "Anulați cu cel puțin o zi înainte, ca să eliberăm rampa.",
      "deposit": "Pentru piese comandate special cerem avans de 30%.",
      "late_arrival": "Peste 30 de minute întârziere, mașina intră în ordinea sosirii."}'::jsonb,
    'un mecanic revine în 15 minute',
    array['fum', 'frâne', 'accident', 'nu pornește']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Revizie periodică', 'Ulei, filtre, verificare generală', 90, '350-600 RON + piese', 1),
    (b, 'Schimb plăcuțe frână', 'Pe o axă, include verificare discuri', 60, '250 RON + piese', 2),
    (b, 'Diagnoză computerizată', 'Citire erori și raport', 30, '100 RON', 3),
    (b, 'Schimb anvelope', 'Demontare, montare, echilibrare', 45, '120 RON', 4),
    (b, 'Geometrie roți', 'Reglaj 3D', 60, '200 RON', 5),
    (b, 'Verificare ITP pregătitoare', 'Control înainte de inspecție', 45, '150 RON', 6);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Rampa 1', 'post de lucru', array['revizii', 'frâne']),
    (b, 'Rampa 2', 'post de lucru', array['anvelope', 'geometrie']),
    (b, 'Rampa 3', 'post de lucru', array['diagnoză', 'electrică']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Lucrați pe orice marcă?', 'Da, orice marcă, cu specializare pe VW, Skoda, Dacia și Renault.', 'general', 1),
    (b, 'Pot aduce piesele mele?', 'Da, dar oferim garanție doar pentru piesele furnizate de noi.', 'piese', 2),
    (b, 'Cât durează o revizie?', 'În medie o oră și jumătate. Puteți aștepta la noi sau lăsați mașina.', 'servicii', 3),
    (b, 'Vindeți anvelope?', 'Nu vindem anvelope, doar le montăm și echilibrăm. Vă putem recomanda furnizori.', 'servicii', 4);
end $$;
