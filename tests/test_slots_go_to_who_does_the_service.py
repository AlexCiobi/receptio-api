"""A slot is offered with a colleague who does the service.

On the first call to the demo line, "tuns bărbați" in an empty diary came
back free all week, but only with Ioana, the balayage stylist: the search
took the first free colleague by name. The receptionist read it as "the
barber has no time this week" and invented a waiting list.
"""

from __future__ import annotations

from app.repos import rank_staff


def _m(name, role, *specialties):
    return {"id": name, "name": name, "role": role, "specialties": list(specialties)}


SALON = [_m("Ioana", "hairstylist senior", "balayage", "colorimetrie"),
         _m("Raluca", "hairstylist", "tuns", "coafat ocazie"),
         _m("Vlad", "barber", "tuns bărbați", "barbă")]
TABLES = [_m("Masa 1", "masă", "2 persoane", "la fereastră"), _m("Masa 2", "masă", "4 persoane"),
          _m("Masa 3", "masă", "4 persoane", "la fereastră"), _m("Masa 4", "masă", "6-8 persoane")]


def _names(staff):
    return [m["name"] for m in staff]


def test_the_barber_cuts_mens_hair_first() -> None:
    assert _names(rank_staff(SALON, "Tuns bărbați"))[0] == "Vlad"
    assert "Ioana" not in _names(rank_staff(SALON, "Tuns bărbați"))


def test_the_stylist_who_cuts_takes_womens_cuts() -> None:
    assert _names(rank_staff(SALON, "Tuns femei")) == ["Raluca"]


def test_a_table_is_one_that_seats_the_party() -> None:
    assert _names(rank_staff(TABLES, "Masă 2 persoane")) == ["Masa 1"]
    assert _names(rank_staff(TABLES, "Masă 4 persoane")) == ["Masa 2", "Masa 3"]
    assert _names(rank_staff(TABLES, "Masă 6-8 persoane")) == ["Masa 4"]


def test_a_service_nobody_names_goes_to_everyone() -> None:
    assert _names(rank_staff(SALON, "Tratament keratină")) == ["Ioana", "Raluca", "Vlad"]
    assert rank_staff([], "Tuns") == []
