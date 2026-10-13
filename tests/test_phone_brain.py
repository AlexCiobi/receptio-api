"""Our own voice line says what the Vapi line says, turn for turn.

`app/channels/phone/brain.py` is the Vapi custom-LLM endpoint without the
HTTP: same orchestrator, same rules. These pin the rules that matter most on
a call — the filler only before the diary, the first sentence spoken at once,
times said in words, pieces of a sentence put back together, a goodbye that
needs no model and ends the call — and that a turn LiveKit drops leaves
nothing behind.
"""

from __future__ import annotations

import asyncio

import pytest

from app.channels.phone.brain import FLUSH, Brain, spoken_form
from app.channels.voice import llm
from app.models.conversation import Reply

GREETING = "Acest apel este preluat de un asistent virtual. Bună ziua, ați sunat la Clinica DentPlus. Cu ce vă pot ajuta?"


class _Store:
    def __init__(self) -> None:
        self.rows: list[tuple[str, object]] = []

    async def history(self, ctx):
        return list(self.rows)

    async def append(self, ctx, role, content, text=None):
        self.rows.append((role, content))


class _Orchestrator:
    def __init__(self, events=None, hang: bool = False, lean_miss: bool = False) -> None:
        self.seen: list[str] = []
        self.leans: list[bool] = []
        self.events = events or []
        self.hang = hang
        self.lean_miss = lean_miss
        self.cancelled = False
        self.deps = type("D", (), {"conversations": _Store()})()

    async def respond_stream(self, ctx, text, lean=False):
        self.seen.append(text)
        self.leans.append(lean)
        if lean and self.lean_miss:
            yield {"type": "lean_miss"}
            return
        try:
            if self.hang:
                await asyncio.sleep(3600)
            for e in self.events:
                yield e
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        yield {"type": "done", "reply": Reply(text="")}


def _text(*deltas):
    return [{"type": "text", "delta": d} for d in deltas]


async def _say(brain: Brain, messages) -> list:
    return [p async for p in brain.reply(messages)]


def _brain(orch, call="lk:test") -> Brain:
    llm._spoken.pop(call, None)
    return Brain(orch, "biz", call, "+40700000000", {"Dr.": "doctor", "DentPlus": "Dent plus"})


@pytest.mark.anyio
async def test_a_direct_answer_has_no_filler_and_its_first_sentence_is_flushed() -> None:
    orch = _Orchestrator(_text("Suntem deschiși ", "de luni până vineri, de la 9:00 la 17:00. ", "Sâmbăta suntem închiși."))
    said = await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Care e programul dumneavoastră?"}])

    assert said[1] is FLUSH, said
    first = said[0]
    assert "nouă" in first and "9:00" not in first  # said in words, by speak_numbers
    assert not any(llm.is_ours(p) for p in said if isinstance(p, str))
    assert orch.seen == ["Care e programul dumneavoastră?"]


@pytest.mark.anyio
async def test_a_diary_question_gets_a_filler_at_once() -> None:
    orch = _Orchestrator([{"type": "tool", "name": "find_available_slots"}, *_text("Mâine avem liber la 14:00.")])
    said = await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Aveți loc liber mâine după-amiază?"}])

    assert llm.is_ours(said[0]) and said[1] is FLUSH, said
    # The filler already said "verific": no second bridge when the tool runs.
    assert sum(1 for p in said if isinstance(p, str) and llm.is_ours(p)) == 1
    assert "paisprezece" in "".join(p for p in said if isinstance(p, str))


@pytest.mark.anyio
async def test_pieces_of_one_sentence_reach_the_model_together() -> None:
    orch = _Orchestrator(_text("Joi avem loc la 15:00."))
    messages = [
        {"role": "assistant", "content": GREETING},
        {"role": "user", "content": "Aș vrea și eu o programare, joi."},
        {"role": "assistant", "content": "Un moment, verific agenda."},  # ours: she was cut off
        {"role": "user", "content": "Și să fie după ora 2."},
    ]
    await _say(_brain(orch), messages)
    assert orch.seen == ["Aș vrea și eu o programare, joi. Și să fie după ora 2."]


@pytest.mark.anyio
async def test_a_goodbye_needs_no_model_and_ends_the_call() -> None:
    orch = _Orchestrator()
    brain = _brain(orch)
    said = await _say(brain, [{"role": "assistant", "content": "Mai aveți alte întrebări?"}, {"role": "user", "content": "Nu, mulțumesc frumos. La revedere."}])

    assert orch.seen == []
    assert "La revedere" in said[0]
    assert brain.hangup_after
    assert [r for r, _ in orch.deps.conversations.rows] == ["user", "assistant"]


@pytest.mark.anyio
async def test_her_own_la_revedere_ends_the_call_too() -> None:
    orch = _Orchestrator(_text("Cu plăcere, vă așteptăm. La revedere!"))
    brain = _brain(orch)
    await _say(brain, [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Bine, atunci vin joi la consultație"}])
    assert brain.hangup_after


@pytest.mark.anyio
async def test_the_voice_reads_doctor_and_the_name_as_romanian() -> None:
    orch = _Orchestrator(_text("Vă așteaptă Dr. Ionescu la DentPlus."))
    said = await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Cine mă consultă, vă rog?"}])
    spoken = "".join(p for p in said if isinstance(p, str))
    assert "doctor Ionescu" in spoken and "Dent plus" in spoken and "Dr." not in spoken
    assert spoken_form("Dr. Marin", {"Dr.": "doctor"}) == "doctor Marin"


@pytest.mark.anyio
async def test_a_dropped_turn_cancels_the_model() -> None:
    orch = _Orchestrator(hang=True)
    brain = _brain(orch)
    gen = brain.reply([{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Aș vrea o programare mâine dimineață, vă rog."}])
    first = await gen.__anext__()  # the filler
    assert llm.is_ours(first)
    await gen.__anext__()  # its flush
    pending = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.05)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    await gen.aclose()
    await asyncio.sleep(0)
    assert orch.cancelled
    assert orch.deps.conversations.rows == []


@pytest.mark.anyio
async def test_the_greeting_is_written_once() -> None:
    orch = _Orchestrator()
    brain = _brain(orch)
    await brain.record_greeting(GREETING)
    await brain.record_greeting(GREETING)
    assert [r for r, _ in orch.deps.conversations.rows] == ["assistant"]


@pytest.mark.anyio
async def test_the_hours_are_asked_without_tools_and_the_diary_with_them() -> None:
    orch = _Orchestrator(_text("Suntem deschiși de luni până vineri."))
    await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Care e programul dumneavoastră?"}])
    await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Aveți loc liber mâine după-amiază?"}])
    # Picking a time is answered by asking the name: lean. Asking for another
    # day is the diary again: lean, from the free times it carries.
    await _say(_brain(orch), [{"role": "assistant", "content": "Avem marți la 9:00 sau la 11:00. Care vă convine?"}, {"role": "user", "content": "La 11."}])
    await _say(_brain(orch), [{"role": "assistant", "content": "Avem azi la 18:00. Vă convine?"}, {"role": "user", "content": "Nu, nu-mi convine, vreau mâine marți."}])
    await _say(_brain(orch), [{"role": "assistant", "content": "Vreți să anulați programarea?"}, {"role": "user", "content": "Da, vreau să anulez."}])
    await _say(_brain(orch), [{"role": "assistant", "content": "Doriți să faceți o programare?"}, {"role": "user", "content": "Și ce prețuri aveți?"}])
    await _say(_brain(orch), [{"role": "assistant", "content": "Pe ce nume fac programarea?"}, {"role": "user", "content": "Alexandru Ciobanu"}])
    assert orch.leans == [True, True, True, True, False, True, True]


@pytest.mark.anyio
async def test_a_lean_miss_says_one_moment_and_asks_again_with_the_tools() -> None:
    orch = _Orchestrator(_text("Da, avem loc joi la 15:00."), lean_miss=True)
    said = await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Faceți și albiri dentare?"}])
    assert orch.leans == [True, False]
    assert llm.is_ours(said[0]) and said[1] is FLUSH, said
    assert "cincisprezece" in "".join(p for p in said if isinstance(p, str))


@pytest.mark.anyio
async def test_a_long_first_sentence_goes_out_at_its_first_long_clause() -> None:
    orch = _Orchestrator(_text("Luni până vineri lucrăm toată ziua, ", "iar sâmbăta doar dimineața, ", "duminica suntem închiși."))
    said = await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Care e programul dumneavoastră?"}])
    assert said[0].strip().endswith(",") and len(said[0]) >= 30 and said[1] is FLUSH, said
    assert "".join(p for p in said if isinstance(p, str)).replace("  ", " ").strip().endswith("închiși.")


@pytest.mark.anyio
async def test_a_bare_greeting_waits_for_the_rest(monkeypatch) -> None:
    import app.channels.phone.brain as brain_module

    monkeypatch.setattr(brain_module, "GREETING_ONLY_WAIT", 0.2)
    orch = _Orchestrator(_text("Cu ce vă pot ajuta?"))
    t0 = asyncio.get_running_loop().time()
    await _say(_brain(orch), [{"role": "assistant", "content": GREETING}, {"role": "user", "content": "Bună ziua."}])
    assert asyncio.get_running_loop().time() - t0 >= 0.2
    assert brain_module.only_greets("Alo, bună ziua!") and not brain_module.only_greets("Bună ziua, cât costă?")


@pytest.mark.anyio
async def test_one_pause_early_does_not_slow_every_answer_after() -> None:
    import app.channels.phone.brain as brain_module

    orch = _Orchestrator(_text("Consultația costă două sute de lei."))
    messages = [
        {"role": "assistant", "content": GREETING},
        {"role": "user", "content": "Bună ziua. Mă doare foarte"},
        {"role": "user", "content": "tare măseaua."},  # went on past a pause
        {"role": "assistant", "content": "Îmi pare rău. Avem loc mâine la nouă. Vă convine?"},
        {"role": "user", "content": "Cât costă consultația?"},
    ]
    t0 = asyncio.get_running_loop().time()
    await _say(_brain(orch), messages)
    assert asyncio.get_running_loop().time() - t0 < 0.3
    assert brain_module.joined(messages[:3]) and not brain_module.joined(messages)


@pytest.mark.anyio
async def test_a_name_after_still_there_still_answers_the_name_question() -> None:
    orch = _Orchestrator(_text("Gata."))
    messages = [
        {"role": "assistant", "content": "Am înțeles. Pe ce nume fac programarea?"},
        {"role": "assistant", "content": "Alo, mă auziți?"},
        {"role": "user", "content": "Alexandru Ciobanu."},
    ]
    said = await _say(_brain(orch), messages)
    assert orch.leans == [True]
    assert llm.is_ours(said[0])  # "Un moment, notez programarea."


def test_a_time_in_words_is_a_picked_time() -> None:
    from app.channels.phone.brain import wants_lean

    asked = "Avem marți la 9:00 sau la 11:00. Care vă convine?"
    assert wants_lean("La nouă.", asked, "Am înțeles. ")
    assert wants_lean("La 11.", asked, "Am înțeles. ")


@pytest.mark.anyio
async def test_a_question_after_her_name_check_gets_no_booking_filler() -> None:
    orch = _Orchestrator(_text("Numărul dumneavoastră e deja la noi în agendă."))
    said = await _say(_brain(orch), [{"role": "assistant", "content": "Pe numele Alexandru Ciobanu, da?"}, {"role": "user", "content": "De unde știți?"}])
    assert not any(isinstance(p, str) and llm.is_ours(p) for p in said), said


def test_a_yes_stays_fast_whatever_its_filler() -> None:
    from app.channels.phone.brain import wants_lean

    asked = "Vă pot programa astăzi la 18:30 la doctor Ionescu. Vă convine?"
    assert wants_lean("Bine, sunt de acord.", asked, "Perfect, mulțumesc. ")
    assert wants_lean("Da.", asked, "Perfect, mulțumesc. ")
    assert not wants_lean("Da, vreau să anulez programarea.", "Vreți să anulați?", "În regulă. ")
