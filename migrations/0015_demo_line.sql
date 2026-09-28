-- The demo phone line: one number, a menu of trades, a receptionist per trade.
--
-- +1 219 285 7454 answered as Clinica DentPlus until now. It becomes the line
-- prospects call to hear Receptio in their own trade: a short pitch, a keypad
-- menu (1-9, 0), and each key opens a fresh sandbox copied from a template, so
-- a caller books into an empty diary that deletes itself after 24 hours.
--
-- Keys 1-4 reuse the playground's templates. The six below are new and are
-- phone-only: `app/playground/sandbox.templates()` lists only its own four.
-- Every business here is fictional; key 0 describes Receptio itself and says
-- only what the product really does (no prices, no contact yet, by decision).

do $$
declare
  b uuid;
begin
  -- -------------------------------------------------------- veterinar --
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('template-veterinar', 'Clinica Veterinară Lăbuța', '0744 110 220',
          'Str. Teiului 5, Brașov', 'contact@labuta-vet.ro', true)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Clinica Veterinară Lăbuța. Cu ce vă pot ajuta?',
    '{"Luni-Vineri": "09:00-20:00", "Sâmbătă": "10:00-15:00", "Duminică": "închis"}'::jsonb,
    '{"cancellation": "Anularea se face cu cel puțin 12 ore înainte.",
      "deposit": "Nu se percepe avans.",
      "late_arrival": "La întârzieri peste 15 minute, intrați după pacienții programați."}'::jsonb,
    'un medic veterinar revine în 10 minute',
    array['otrăvit', 'lovit de mașină', 'sângerează', 'nu respiră', 'urgent']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Consultație', 'Examinare generală, câine sau pisică', 30, '120 RON', 1),
    (b, 'Vaccinare', 'Vaccin anual, include consultul', 20, '100-150 RON', 2),
    (b, 'Deparazitare', 'Internă și externă', 15, '60 RON', 3),
    (b, 'Sterilizare pisică', 'Cu anestezie generală, externare în aceeași zi', 90, '350 RON', 4),
    (b, 'Ecografie', 'Abdominală', 30, '200 RON', 5),
    (b, 'Toaletare', 'Baie, tuns gheare, curățat urechi', 60, '150 RON', 6);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Dr. Ioana Marin', 'medic veterinar', array['chirurgie', 'sterilizări']),
    (b, 'Dr. Paul Georgescu', 'medic veterinar', array['ecografie', 'animale exotice']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Aveți urgențe noaptea?', 'Nu avem program de noapte. Pentru urgențe în afara programului vă recomandăm clinica non-stop din oraș.', 'general', 1),
    (b, 'Tratați și animale exotice?', 'Da, iepuri, papagali și reptile, la Dr. Paul Georgescu.', 'general', 2),
    (b, 'Eliberați pașaport pentru animale?', 'Da, pașaport european cu microcip, în aceeași zi.', 'acte', 3),
    (b, 'Se poate plăti cu cardul?', 'Da, card sau numerar.', 'plată', 4);

  -- ---------------------------------------------------------- fitness --
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('template-fitness', 'Studio Forma', '0755 330 440',
          'Calea Victoriei 120, București', 'salut@studioforma.ro', true)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Studio Forma. Cu ce vă pot ajuta?',
    '{"Luni-Vineri": "07:00-22:00", "Sâmbătă": "09:00-18:00", "Duminică": "09:00-14:00"}'::jsonb,
    '{"cancellation": "Ședințele se anulează cu cel puțin 6 ore înainte, altfel se consumă din abonament.",
      "deposit": "Prima ședință de evaluare este gratuită.",
      "late_arrival": "Ședința se încheie la ora programată, chiar dacă începe mai târziu."}'::jsonb,
    'un antrenor revine în 15 minute',
    array['accidentare', 'durere în piept', 'leșin']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Evaluare gratuită', 'Discuție cu un antrenor și plan de început', 30, 'gratuit', 1),
    (b, 'Antrenament personal', 'O ședință unu la unu cu antrenorul', 60, '150 RON', 2),
    (b, 'Pilates', 'Ședință individuală la reformer', 50, '130 RON', 3),
    (b, 'Yoga', 'Ședință individuală', 60, '110 RON', 4),
    (b, 'Abonament lunar', 'Acces nelimitat la sală, se activează la recepție', 15, '250 RON/lună', 5);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Andrei Popa', 'antrenor', array['forță', 'slăbire']),
    (b, 'Maria Dinu', 'instructor', array['pilates', 'yoga']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Aveți dușuri și vestiare?', 'Da, cu dulapuri închise și prosoape incluse.', 'general', 1),
    (b, 'Aveți parcare?', 'Da, parcare subterană, prima oră gratuită pentru membri.', 'acces', 2),
    (b, 'Pot veni fără abonament?', 'Da, intrarea unică este 50 RON.', 'plată', 3),
    (b, 'Sunt începător, e în regulă?', 'Sigur. Începeți cu evaluarea gratuită și antrenorul vă face un plan.', 'general', 4);

  -- ------------------------------------------------------------ hotel --
  -- The diary books the day and hour of arrival; rooms are the bookable
  -- resources, as tables are for the restaurant.
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('template-hotel', 'Pensiunea Dealul Verde', '0766 550 660',
          'Str. Principală 44, Bran', 'rezervari@dealulverde.ro', true)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Pensiunea Dealul Verde. Doriți o rezervare?',
    '{"Luni-Duminică": "14:00-22:00"}'::jsonb,
    '{"cancellation": "Anularea este gratuită cu cel puțin 7 zile înainte de sosire.",
      "deposit": "Confirmăm rezervarea cu un avans de 30%, plătit în 3 zile.",
      "late_arrival": "Check-in între 14:00 și 22:00; pentru sosiri mai târzii anunțați-ne.",
      "booking": "La telefon se rezervă ziua și ora sosirii; numărul de nopți îl notează recepția."}'::jsonb,
    'recepția revine în 15 minute',
    array['reclamație', 'accident']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Cameră dublă', 'Pat matrimonial, baie proprie, mic dejun inclus', 30, '320 RON/noapte', 1),
    (b, 'Cameră cu vedere la munte', 'Balcon cu vedere spre Bran, mic dejun inclus', 30, '420 RON/noapte', 2),
    (b, 'Apartament familie', 'Două camere, până la 4 persoane, mic dejun inclus', 30, '600 RON/noapte', 3);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Camera 1', 'cameră', array['dublă']),
    (b, 'Camera 2', 'cameră', array['dublă', 'vedere la munte']),
    (b, 'Camera 3', 'cameră', array['vedere la munte']),
    (b, 'Apartamentul 4', 'cameră', array['familie', '4 persoane']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Acceptați animale de companie?', 'Da, animalele mici, cu 50 RON pe noapte.', 'general', 1),
    (b, 'Aveți parcare?', 'Da, parcare privată gratuită în curte.', 'acces', 2),
    (b, 'Mâncarea e inclusă?', 'Micul dejun este inclus. Cina se poate comanda la 60 RON de persoană.', 'masă', 3),
    (b, 'Cât de departe e Castelul Bran?', 'Aproximativ 10 minute cu mașina.', 'general', 4);

  -- ------------------------------------------------------- imobiliare --
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('template-imobiliare', 'Casa Nova Imobiliare', '0777 770 880',
          'Bd. 21 Decembrie 30, Cluj-Napoca', 'contact@casanova-imob.ro', true)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Casa Nova Imobiliare. Cu ce vă pot ajuta?',
    '{"Luni-Vineri": "09:00-19:00", "Sâmbătă": "10:00-15:00", "Duminică": "închis"}'::jsonb,
    '{"cancellation": "Vă rugăm să anunțați cu cel puțin 3 ore înainte dacă nu mai ajungeți la vizionare.",
      "deposit": "Vizionările sunt gratuite.",
      "late_arrival": "Agentul așteaptă 15 minute la adresă."}'::jsonb,
    'un agent revine în 20 de minute',
    array['reclamație']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Vizionare apartament', 'Vizionare cu agentul, la adresă', 45, 'gratuit', 1),
    (b, 'Evaluare proprietate', 'Evaluare pentru vânzare sau închiriere, la dumneavoastră', 60, 'gratuit', 2),
    (b, 'Consultanță credit', 'Discuție despre opțiunile de finanțare', 30, 'gratuit', 3);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Radu Mureșan', 'agent imobiliar', array['vânzări', 'apartamente']),
    (b, 'Ana Toma', 'agent imobiliar', array['închirieri', 'case']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Care e comisionul?', 'Pentru cumpărător 2% din preț, pentru închiriere jumătate din prima chirie.', 'plată', 1),
    (b, 'Ce apartamente aveți?', 'În principal două și trei camere în Mărăști, Gheorgheni și Zorilor, între 90.000 și 180.000 de euro.', 'oferte', 2),
    (b, 'Aveți și chirii?', 'Da, de la 450 de euro pe lună pentru garsoniere.', 'oferte', 3),
    (b, 'Mă ajutați cu actele?', 'Da, pregătim actele și vă însoțim la notar.', 'general', 4);

  -- ------------------------------------------------------------ birou --
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('template-birou', 'Cabinet Avocat Ionescu și Asociații', '0788 990 100',
          'Str. Academiei 3, București', 'office@ionescu-avocati.ro', true)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Bună ziua, Cabinet Avocat Ionescu și Asociații. Cu ce vă pot ajuta?',
    '{"Luni-Vineri": "09:00-18:00", "Sâmbătă": "închis", "Duminică": "închis"}'::jsonb,
    '{"cancellation": "Consultațiile se anulează cu cel puțin 24 de ore înainte.",
      "deposit": "Consultația se achită la cabinet, la final.",
      "late_arrival": "Consultația se scurtează cu întârzierea, ca să nu întârziem următorul client.",
      "advice": "La telefon nu se dau sfaturi juridice; se programează o consultație."}'::jsonb,
    'un avocat revine în aceeași zi',
    array['arestat', 'poliție', 'termen mâine', 'urgent']);

  insert into kb_services (business_id, name, description, duration_min, price_display, sort_order) values
    (b, 'Consultație juridică', 'Prima discuție despre situația dumneavoastră', 60, '300 RON', 1),
    (b, 'Consultanță firmă', 'Înființare SRL, contracte, acte adiționale', 60, '350 RON', 2),
    (b, 'Consultanță fiscală', 'Cu expertul contabil al cabinetului', 45, '250 RON', 3);

  insert into kb_staff (business_id, name, role, specialties) values
    (b, 'Av. Mihai Ionescu', 'avocat', array['drept civil', 'imobiliare']),
    (b, 'Av. Cristina Vlad', 'avocat', array['dreptul muncii', 'societăți']),
    (b, 'Elena Stoica', 'expert contabil', array['fiscalitate', 'contabilitate']);

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Faceți și divorțuri?', 'Da, divorțuri la notar și în instanță, la Av. Mihai Ionescu.', 'servicii', 1),
    (b, 'Consultația se poate face online?', 'Da, pe video, la același preț.', 'general', 2),
    (b, 'Țineți și contabilitatea firmei?', 'Da, contabilitate lunară pentru firme mici, prin expertul nostru contabil.', 'servicii', 3),
    (b, 'Se poate plăti cu cardul?', 'Da, card sau transfer bancar.', 'plată', 4);

  -- --------------------------------------------------------- receptio --
  -- Key 0: Receptio explains itself. Only what the product really does
  -- today; no prices and no contact until Alexandru has them.
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('template-receptio', 'Receptio', null, 'România', null, true)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  delete from kb_profile where business_id = b;
  delete from kb_services where business_id = b;
  delete from kb_staff where business_id = b;
  delete from kb_faqs where business_id = b;

  insert into kb_profile (business_id, greeting, hours, policies, escalation_sla, emergency_keywords)
  values (b,
    'Vă spun cu drag cum funcționează Receptio. Ce ați vrea să aflați?',
    '{"Luni-Duminică": "00:00-23:59"}'::jsonb,
    '{"role": "Aici nu se fac programări: se explică ce face Receptio pentru o afacere. Răspunsuri scurte, doar din întrebările de mai jos.",
      "prices": "Prețul depinde de mărimea afacerii și de canalele folosite; se face o ofertă pentru fiecare afacere. Nu spune cifre.",
      "contact": "Nu da număr de telefon, email sau site: încă nu sunt publice."}'::jsonb,
    null,
    '{}');

  insert into kb_faqs (business_id, question, answer, category, sort_order) values
    (b, 'Ce este Receptio?', 'O recepționeră virtuală pentru afaceri din România: răspunde la telefon, pe WhatsApp și în chatul de pe site, în limba română, la orice oră.', 'produs', 1),
    (b, 'Ce poate face?', 'Răspunde la întrebări despre servicii, prețuri și program, face programări direct în agenda afacerii, le anulează și trimite confirmarea pe WhatsApp.', 'produs', 2),
    (b, 'De unde știe ce să răspundă?', 'Din datele afacerii: servicii, prețuri, program, echipă, reguli și întrebări frecvente. Proprietarul le schimbă din panou și se aplică de la următorul apel.', 'produs', 3),
    (b, 'Ce se întâmplă când nu știe un răspuns?', 'Nu inventează. Spune că un coleg revine și marchează conversația pentru proprietar.', 'produs', 4),
    (b, 'Văd ce a vorbit cu clienții?', 'Da, în panou vedeți fiecare conversație, programările și ce s-a trimis clienților.', 'produs', 5),
    (b, 'Cum începem?', 'Configurăm împreună datele afacerii, apoi recepționera răspunde pe numărul și pe canalele alese. Acum lucrăm cu primii clienți pilot.', 'început', 6),
    (b, 'Cât costă?', 'Depinde de mărimea afacerii și de canalele folosite; facem o ofertă pentru fiecare afacere.', 'preț', 7),
    (b, 'Pot să o încerc?', 'Chiar acum o încercați. Apăsați altă tastă de la 1 la 9 ca să vorbiți cu ea în domeniul dumneavoastră.', 'început', 8);

  -- ------------------------------------------------------------ the line --
  insert into businesses (slug, name, phone, address, email, is_template)
  values ('receptio-demo-line', 'Receptio linia demo', null, null, null, false)
  on conflict (slug) do update set name = excluded.name
  returning id into b;

  insert into kb_profile (business_id, greeting)
  values (b, null)
  on conflict (business_id) do nothing;

  update businesses set voice_number = null where voice_number = '+12192857454' and slug <> 'receptio-demo-line';
  update businesses set voice_number = '+12192857454' where id = b;
end $$;
