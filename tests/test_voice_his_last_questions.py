"""His call of 10 Oct, 18:25: the last questions, and the turns that waited.

After "Mai aveți alte întrebări?" he said "Da." — 2.4s — "cine e mai bun,
Dr. Ionescu sau Dr. Marin?" — 2.3s — "după aia cât… costă?" — 1s — "la ce
mi-ai făcut acolo rezervare?". The fillers came in 0.7s into two of those
pauses ("Taci, mă"). And "Prefer marți." / "Îmi convine asta, îmi convine."
got nothing at all, then the model at 2.2s: 3.4–3.5s of silence.
"""

from __future__ import annotations

import importlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.booking.base import BookingResult
from app.channels.voice import llm
from app.config import settings
from app.core.tools import BOOK, ToolDispatcher
from app.models.conversation import Channel, ChannelContext, Reply
from app.models.kb import KnowledgeBase, StaffMember

ASKED_MORE = "Mulțumesc. Programarea rămâne la doctor Ionescu. Mai aveți alte întrebări?"


class _NoStore:
    async def history(self, ctx):
        return []

    async def append(self, ctx, role, content, text=None):
        pass


class _Answer:
    """Answers at once and remembers when it was asked."""

    def __init__(self, answer: str = "Consultația costă două sute de lei.") -> None:
        self.answer, self.asked_at = answer, None
        self.deps = type("D", (), {"conversations": _NoStore()})()

    async def respond_stream(self, ctx, text):
        self.asked_at = time.monotonic()
        yield {"type": "text", "delta": self.answer}
        yield {"type": "done", "reply": Reply(text=self.answer)}


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    import app.main as main_module

    importlib.reload(main_module)
    return TestClient(main_module.app)


def _said(client: TestClient, messages, call_id: str) -> str:
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": messages, "call": {"id": call_id}},
    )
    frames = [json.loads(f.split("data: ", 1)[1]) for f in r.text.strip().split("\n\n")[:-1]]
    return "".join(f["choices"][0]["delta"].get("content", "") for f in frames)


def _turn(*pairs):
    return [{"role": "system", "content": "x"}] + [{"role": r, "content": c} for r, c in pairs]


# --- short answers to her questions --------------------------------------


def test_a_short_answer_to_her_question_is_acknowledged_at_once() -> None:
    asked = "Luni avem liber la nouă și jumătate sau la unsprezece. Vă convine una dintre ore sau preferați marți?"
    assert llm.filler_for("Prefer marți.", [], asked) in llm.FILLERS["ack_choice"]
    asked = "Este vorba de consultație, marți, ora unsprezece. Vă convine astfel?"
    assert llm.filler_for("Îmi convine asta, îmi convine.", [], asked) in llm.FILLERS["ack_yes"]
    asked = "Ce oră vă convine?"
    assert llm.filler_for("La nouă.", [], asked) in llm.FILLERS["ack_choice"]
    assert llm.filler_for("Nu știu încă.", [], asked) in llm.FILLERS["ack_no"]


def test_what_is_not_a_short_answer_gets_no_ack() -> None:
    asked = "Ce oră vă convine?"
    # A question back is a question.
    assert llm.filler_for("Și marți ce aveți?", [], asked) not in llm.FILLERS["ack_choice"] + llm.FILLERS["ack_yes"]
    # An answer that is still going, or composed aloud: "Ăă, sincer, la 7."
    # — 0.6s — "15." (10 Oct, 13:16).
    assert llm.filler_for("Păi, la.", [], asked) is None
    assert llm.filler_for("Ăă, sincer, la 7.", [], asked) is None
    # Said into nothing: no question of hers to answer.
    assert llm.filler_for("La nouă.", [], "Am notat.") is None
    # "Bună ziua." to the greeting: the caller has not started yet.
    greeting = "Bună ziua, ați sunat la Clinica DentPlus. Cu ce vă pot ajuta?"
    assert llm.filler_for("Bună ziua.", [], greeting) is None


class _LooksUp:
    deps = type("D", (), {"conversations": _NoStore()})()

    async def respond_stream(self, ctx, text):
        yield {"type": "tool", "name": "find_available_slots"}
        yield {"type": "text", "delta": "Joi avem liber la ora nouă."}
        yield {"type": "done", "reply": Reply(text="")}


def test_the_diary_bridge_still_follows_an_acknowledgement(client: TestClient) -> None:
    """"Prefer joi." — "În regulă." — the model goes to the diary — "Un
    moment, verific agenda." — rather than three seconds of nothing."""
    client.app.state.orchestrator = _LooksUp()
    said = _said(client, _turn(("assistant", "Vă convine luni sau preferați altă zi?"), ("user", "Prefer joi.")), "call-ack-bridge")
    ack, bridge, answer = [p.strip() for p in said.split("<flush />")]
    assert ack + " " in llm.FILLERS["ack_choice"], said
    assert bridge + " " in llm.BRIDGE["find_available_slots"], said
    assert answer == "Joi avem liber la ora nouă."


# --- after "Mai aveți alte întrebări?" -----------------------------------


def test_her_closing_question_is_found_behind_our_own_filler() -> None:
    messages = _turn(
        ("assistant", ASKED_MORE),
        ("user", "Da. Aș dori să știu cine e mai bun: doctor Ionescu sau doctor Marin?"),
        ("assistant", "O clipă, vă rog."),
        ("user", "După aia, cât costă?"),
    )
    assert llm.asked_for_more(messages)
    assert not llm.asked_for_more(_turn(("assistant", "Ce oră vă convine?"), ("user", "La nouă.")))


def test_a_question_after_mai_aveti_intrebari_gets_no_filler_and_a_moment(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(llm, "PAUSER_GRACE", 0.4)
    client.app.state.orchestrator = _Answer()
    messages = _turn(("assistant", ASKED_MORE), ("user", "Da. Cât costă o consultație?"))
    t0 = time.monotonic()
    said = _said(client, messages, "call-last-questions")
    assert time.monotonic() - t0 >= 0.4
    assert "<flush />" not in said, said  # nothing before the answer
    assert said.startswith("Consultația costă două sute de lei."), said


def test_a_bare_da_to_mai_aveti_intrebari_waits_for_the_question(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(llm, "HESITATION_GRACE", 0.4)
    monkeypatch.setattr(llm, "PAUSER_GRACE", 0.0)
    orchestrator = _Answer("Vă ascult.")
    client.app.state.orchestrator = orchestrator
    t0 = time.monotonic()
    said = _said(client, _turn(("assistant", ASKED_MORE), ("user", "Da.")), "call-bare-da")
    assert orchestrator.asked_at - t0 >= 0.4  # the model is not even asked before
    assert said.strip().startswith("Vă ascult."), said
    assert all(p.strip() not in said for p in llm.FILLERS["ack_yes"]), said
    assert llm.announces_question("Da, mai am o întrebare.")
    assert not llm.announces_question("Da, cât costă?")


def test_a_no_to_mai_aveti_intrebari_still_closes_at_once(client: TestClient) -> None:
    client.app.state.orchestrator = _Answer()
    t0 = time.monotonic()
    said = _said(client, _turn(("assistant", ASKED_MORE), ("user", "Nu, atât.")), "call-no-more")
    assert "la revedere" in said.lower()
    assert time.monotonic() - t0 < llm.PAUSER_GRACE


# --- the model's first words ---------------------------------------------


def test_only_an_opening_that_may_be_a_greeting_is_held() -> None:
    for opening in ("", "Bun", "Bună", "Bună ziua", "bună ziua, vă", "Salut"):
        assert llm.may_still_greet(opening), opening
    for opening in ("Marți av", "Per", "Consultația", "Bine, "):
        assert not llm.may_still_greet(opening), opening


# --- a time the caller already holds -------------------------------------


class _AlreadyHeld:
    async def book(self, business_id, contact_id, service_id, starts_at, staff_id, channel):
        return BookingResult(ok=True, appointment_id="appt-old", starts_at=starts_at, staff_name="Dr. Ionescu", existing=True)


@pytest.mark.anyio
async def test_a_time_already_held_with_another_doctor_is_said_plainly() -> None:
    """He asked for Dr. Marin at 11; he already held 11 with Dr. Ionescu from
    an earlier call, and heard "sistemul a înregistrat-o cu Dr. Ionescu"."""
    kb = KnowledgeBase(
        business_id="b", name="Test",
        staff=[StaffMember(id="s-ionescu", name="Dr. Ionescu"), StaffMember(id="s-marin", name="Dr. Marin")],
    )
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="voice:c", contact_phone="+40700000001")

    async def ensure(name, phone):
        return "contact-42"

    async def search(business_id, query):
        return []

    d = ToolDispatcher(ctx=ctx, kb=kb, booking=_AlreadyHeld(), search=search, ensure_contact=ensure)
    out = json.loads(await d.dispatch(BOOK, {"service": "Consultație", "starts_at": "2026-10-13T11:00", "customer_name": "A B", "staff": "Dr. Marin"}))
    assert out["status"] == "already_booked"
    assert "Dr. Ionescu" in out["message"] and "deja" in out["message"]
