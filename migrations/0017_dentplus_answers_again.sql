-- +1 219 285 7454 answers as Clinica DentPlus again.
--
-- The demo line of 0015 (a pitch, a keypad menu, a receptionist per trade)
-- was too much for a caller to sit through, Alexandru said on 10 Oct: the
-- number goes back to the one clinic, booking as before. The line's own
-- business and its six phone-only templates go with it; their calls were
-- his test calls and go too (cascade). The playground's four templates stay.

update businesses set voice_number = null where voice_number = '+12192857454' and slug <> 'dentplus';
update businesses set voice_number = '+12192857454' where slug = 'dentplus';

delete from businesses
where slug = 'receptio-demo-line'
   or slug in ('template-veterinar', 'template-fitness', 'template-hotel',
               'template-imobiliare', 'template-birou', 'template-receptio')
   or (is_sandbox and template_slug in ('template-veterinar', 'template-fitness', 'template-hotel',
                                        'template-imobiliare', 'template-birou', 'template-receptio'));
