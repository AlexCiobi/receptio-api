"""Prompt construction guarantees.

These cover the three defects carried over from demo-dentplus that would be
expensive to discover in production: a leaked cache, leaked patient data, and
channels disagreeing on facts.
"""

from __future__ import annotations

import pytest

from app.core.prompt import build_system_prompt
from app.core.tools import SEARCH, build_tools
from app.models.conversation import Channel
from app.models.kb import Faq, KnowledgeBase, Policies, Service, StaffMember


def make_kb(**overrides) -> KnowledgeBase:
    base = dict(
        business_id="biz-1",
        name="Clinica Test",
        phone="0721 000 000",
        address="Str. Exemplu 1, București",
        hours={"Luni-Vineri": "09:00-19:00", "Sâmbătă": "09:00-14:00"},
        services=[Service(id="s1", name="Consultație", price_display="200 RON")],
        staff=[StaffMember(id="d1", name="Dr. Popescu", role="medic primar")],
        faqs=[Faq(question="Acceptați card?", answer="Da.")],
        policies=Policies(cancellation="Cu 24h înainte."),
        escalation_sla="revenim în 10-15 minute",
    )
    base.update(overrides)
    return KnowledgeBase(**base)


def test_stable_block_is_cached_and_volatile_block_is_not():
    blocks = build_system_prompt(make_kb(), Channel.WHATSAPP)

    assert len(blocks) == 2
    assert blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in blocks[1]


def test_current_time_is_outside_the_cached_prefix():
    """The demo interpolated datetime.now() into the cached system string,
    which invalidated the prompt cache on every single request."""
    blocks = build_system_prompt(make_kb(), Channel.WHATSAPP)

    assert "Azi este" in blocks[1]["text"]
    assert "Azi este" not in blocks[0]["text"]


def test_cached_prefix_is_byte_identical_across_calls():
    first = build_system_prompt(make_kb(), Channel.WHATSAPP)[0]["text"]
    second = build_system_prompt(make_kb(), Channel.WHATSAPP)[0]["text"]

    assert first == second


@pytest.mark.parametrize("channel", list(Channel))
def test_every_channel_states_the_same_facts(channel: Channel):
    """Channels may differ in style, never in content."""
    text = build_system_prompt(make_kb(), channel)[0]["text"]

    assert "Clinica Test" in text
    assert "Consultație" in text
    assert "200 RON" in text
    assert "Cu 24h înainte." in text
    assert "09:00-19:00" in text


def test_voice_is_instructed_to_be_short_and_unformatted():
    voice = build_system_prompt(make_kb(), Channel.VOICE)[0]["text"]
    web = build_system_prompt(make_kb(), Channel.WEB)[0]["text"]

    assert "telefon" in voice.lower()
    assert voice != web


def test_prompt_never_contains_other_customers():
    """demo-dentplus rendered every existing booking -- patient names included --
    into the system prompt of every conversation."""
    kb = make_kb()
    text = "\n".join(block["text"] for block in build_system_prompt(kb, Channel.WEB))

    for leaked in ("programari", "pacient", "telefon: 07", "@gmail"):
        assert leaked.lower() not in text.lower().replace(kb.phone.lower(), "")


def test_missing_hours_are_not_invented():
    text = build_system_prompt(make_kb(hours={}), Channel.WEB)[0]["text"]

    assert "Nu inventa un program." in text


def test_search_tool_is_offered_only_when_documents_exist():
    without = {tool["name"] for tool in build_tools(make_kb(has_documents=False))}
    with_docs = {tool["name"] for tool in build_tools(make_kb(has_documents=True))}

    assert SEARCH not in without
    assert SEARCH in with_docs


def test_tool_order_is_deterministic():
    """Tools render before the system prompt; a varying list breaks caching."""
    first = [tool["name"] for tool in build_tools(make_kb(has_documents=True))]
    second = [tool["name"] for tool in build_tools(make_kb(has_documents=True))]

    assert first == second


def test_channels_that_greet_first_tell_the_model_not_to_greet_again() -> None:
    """The phone and the widget open with the greeting themselves; the model
    then introduced itself a second time on the customer's first sentence."""
    kb = make_kb()
    for channel in (Channel.VOICE, Channel.WEB):
        text = "\n".join(b["text"] for b in build_system_prompt(kb, channel))
        assert "Nu te mai prezenta" in text
        assert "La primul mesaj salută" not in text
    whatsapp = "\n".join(b["text"] for b in build_system_prompt(kb, Channel.WHATSAPP))
    assert "La primul mesaj salută" in whatsapp
    assert "ați sunat" in whatsapp and "Nu spune" in whatsapp, "the phone opener must not be reused in writing"


def test_voice_model_leaves_the_filler_to_the_receptionist_and_asks_a_name_once():
    """The voice endpoint already says "un moment" the instant the caller stops;
    the model opening with "Vă spun imediat" on top made two fillers in a row.
    And a garbled name got "litera cu literă" — once is enough to ask again."""
    voice = build_system_prompt(make_kb(), Channel.VOICE)[0]["text"].lower()
    assert "nu începe" in voice and "un moment" in voice
    assert "numele" in voice and "o singură dată" in voice
    assert "literă cu literă" in voice or "litera cu litera" in voice


def test_voice_confirms_with_the_name_asks_before_closing_and_never_guesses_a_doctors_gender():
    voice = build_system_prompt(make_kb(), Channel.VOICE)[0]["text"].lower()
    assert "numele clientului" in voice and "confirm" in voice
    # After the confirmation, not before it (11 Oct, Haiku asked from turn two).
    assert "după ce ai confirmat o programare" in voice and "mai aveți alte întrebări?" in voice
    assert "nu încheia" in voice and "la revedere" in voice
    assert "doamna" in voice and "domnul" in voice and "genul" in voice
    assert "„doctor " in voice or "«doctor " in voice


def test_the_date_is_spelled_out_in_romanian_with_tomorrow_named():
    """"Deci rămâne mâine la 9?" — "Nu, programarea este luni, nu mâine." The
    prompt said "2026-09-20 (Sunday)" and left the model to work out that
    tomorrow is Monday. It gets told."""
    from datetime import datetime
    from unittest.mock import patch

    from app.core import prompt as mod

    fixed = datetime(2026, 9, 20, 23, 41, tzinfo=__import__("zoneinfo").ZoneInfo("Europe/Bucharest"))
    with patch.object(mod, "datetime") as dt:
        dt.now.return_value = fixed
        tail = build_system_prompt(make_kb(), Channel.VOICE)[1]["text"]
    assert "duminică, 20 septembrie 2026" in tail
    assert "Mâine este luni, 21 septembrie" in tail
    assert "Poimâine este marți, 22 septembrie" in tail
    assert "Sunday" not in tail
