"""When the phone line re-hears an answer, and which quiet words it takes out."""

from app.channels.phone.agent import plausible_rehearing, quiet_phrases, wants_exact_answer


def test_name_and_hours_are_re_heard():
    assert wants_exact_answer("Pe ce nume fac programarea?")
    assert wants_exact_answer("Luni avem liber oricând între ora nouă și ora optsprezece și jumătate. La ce oră doriți?")
    assert wants_exact_answer("La douăsprezece sau la douăsprezece și jumătate?")
    assert wants_exact_answer("Vă pot programa la nouă și jumătate sau la zece. Care vă convine?")
    assert wants_exact_answer("Mâine avem liber între ora nouă și ora treisprezece și jumătate. Doriți o programare înainte de treisprezece și jumătate?")


def test_not_after_a_booking_or_anything_else():
    # 16 Oct, his call: this re-heard his next question for nothing.
    assert not wants_exact_answer(
        "Gata, v-am programat la consultație luni, nouăsprezece octombrie, la zece, cu Dr. Ionescu, "
        "pe numele Alexandru Ciobanu. Mai aveți alte întrebări?"
    )
    assert not wants_exact_answer("Consultația costă două sute de lei. Vă mai pot ajuta cu ceva?")
    assert not wants_exact_answer("Pe numele Alexandru Ciobanu, da?")
    assert not wants_exact_answer("Bună ziua, Clinica DentPlus.")
    # 16 Oct sims: hours and prices before a plain question re-heard every answer.
    assert not wants_exact_answer(
        "Programul nostru este de luni până vineri între nouă și nouăsprezece, iar sâmbăta între nouă și "
        "paisprezece. Doriți o programare?"
    )
    assert not wants_exact_answer("Detartrajul costă trei sute cincizeci de lei și durează patruzeci și cinci de minute. Doriți să vă programez?")


def test_only_a_quiet_phrase_is_taken_out():
    # "Cât caută și că durează consultația?": two of his own words came out quiet.
    assert quiet_phrases([False, False, True, False, False, True]) == [False] * 6
    # "Ai luat pâinea? Aveți loc mâine?": the voice nearby is a phrase.
    assert quiet_phrases([True, True, True, False, False, False]) == [True, True, True, False, False, False]
    assert quiet_phrases([False, True, True, True, True]) == [False, True, True, True, True]
    assert quiet_phrases([]) == []


def test_hours_in_digits_count_too():
    assert wants_exact_answer("Doriți o programare înainte de 13:30?")
    assert not wants_exact_answer("Suntem deschiși între 9:00 și 19:00. Doriți o programare?")


def test_scribe_fixes_are_kept_and_inventions_dropped():
    assert plausible_rehearing("Laura, deci dacă aveți liber?", "Ăăă, la ora zece dacă aveți liber")
    assert plausible_rehearing("Alexandru ciobană.", "Alexandru Ciobanu")
    assert plausible_rehearing("Cât caută că durează", "Cât costă și cât durează consultația?")
    assert plausible_rehearing("Da?", "Da, la")
    assert not plausible_rehearing("Mulțumesc!", "Bună ziua! Cum te simți astăzi? Mulțumesc, mă simt bine.")


def test_vad_hears_only_voices_near_the_callers_level() -> None:
    """23 Oct: people talking around a caller on speakerphone kept the VAD 'speaking'."""
    import array

    from livekit import rtc

    from app.channels.phone.agent import ReceptioAgent

    def frame(amp: int) -> rtc.AudioFrame:
        return rtc.AudioFrame(array.array("h", [amp, -amp] * 160).tobytes(), 16000, 1, 320)

    agent = ReceptioAgent.__new__(ReceptioAgent)
    agent.caller_level, agent.peak = None, 0.0
    assert agent.gated(frame(500)).data.tobytes() == frame(500).data.tobytes(), "a quiet line is not gated"
    agent.caller_level = 3000.0
    assert not any(agent.gated(frame(500)).data), "a voice at a sixth of the caller's is silence to the VAD"
    assert any(agent.gated(frame(1500)).data), "the caller's own quieter syllables still count"
