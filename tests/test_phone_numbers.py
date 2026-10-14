from app.channels.phone.numbers import say_numbers


def test_prices_durations_dates_and_hours_are_said_in_words():
    assert say_numbers("Detartrajul costă 350 lei și durează 45 de minute.") == (
        "Detartrajul costă trei sute cincizeci de lei și durează patruzeci și cinci de minute."
    )
    assert say_numbers("Vineri, 16 octombrie, la 12:30.") == "Vineri, șaisprezece octombrie, la douăsprezece și jumătate."
    assert say_numbers("De la 9:00 până la 18:30.") == "De la nouă până la optsprezece și jumătate."


def test_romanian_agreement():
    assert say_numbers("costă 1200 lei") == "costă o mie două sute de lei"
    assert say_numbers("costă 19 lei") == "costă nouăsprezece lei"
    assert say_numbers("costă 101 lei") == "costă o sută unu lei"
    assert say_numbers("durează 2 ore") == "durează două ore"
    assert say_numbers("pe 1 noiembrie") == "pe întâi noiembrie"
