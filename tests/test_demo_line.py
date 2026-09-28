"""The demo line: a pitch, a keypad menu, then a receptionist per trade.

The trade a call is in is read from the messages Vapi re-sends every turn,
so these tests drive `route` with message lists shaped like Vapi's, and the
endpoint with a fake hub so no database is needed.
"""

from __future__ import annotations

import asyncio
import importlib
import json

import pytest
from fastapi.testclient import TestClient

from app.channels.voice import llm
from app.config import settings
from app.models.conversation import Reply
from app.voice import demo_line


def _msgs(*user_texts: str) -> list[dict]:
    out = [{"role": "assistant", "content": "Bună ziua! Sunt Receptio."}]
    for t in user_texts:
        out.append({"role": "user", "content": t})
        out.append({"role": "assistant", "content": "…"})
    return out[:-1]


def test_a_key_press_is_read_from_vapis_keypad_message() -> None:
    assert demo_line.keypad_key("User's Keypad Entry: 3") == "3"
    assert demo_line.keypad_key("User's Keypad Entry: 0") == "0"
    assert demo_line.keypad_key("Vreau o programare") is None


def test_a_trade_can_be_said_instead_of_pressed() -> None:
    assert demo_line.spoken_key("Tasta doi.") == "2"
    assert demo_line.spoken_key("Unu.") == "1"
    assert demo_line.spoken_key("Am un restaurant în Cluj.") == "2"
    assert demo_line.spoken_key("Am o frizerie.") == "3"
    assert demo_line.spoken_key("Sunt medic veterinar.") == "5"
    assert demo_line.spoken_key("Am un cabinet de avocatură.") == "9"
    assert demo_line.spoken_key("Clinică dentară.") == "1"
    # A number inside a sentence is not a menu choice.
    assert demo_line.spoken_key("Am două întrebări despre voi, ce faceți exact") != "2"


def test_every_key_has_a_trade_and_the_menu_names_them_all() -> None:
    assert set(demo_line.TRADES) == set("0123456789")
    menu = demo_line.menu_text()
    for word in ("unu", "doi", "trei", "patru", "cinci", "șase", "șapte", "opt", "nouă", "zero"):
        assert f" {word}." in menu
    # Numbers are spoken as words: the voice rushes digits.
    assert not any(c.isdigit() for c in menu)


def test_routing_follows_the_call() -> None:
    assert demo_line.route(_msgs("Alo?")) == demo_line.Route("reprompt")
    assert demo_line.route(_msgs("User's Keypad Entry: 1")) == demo_line.Route("intro", "1")
    assert demo_line.route(_msgs("User's Keypad Entry: 1", "Vreau un detartraj.")) == demo_line.Route("chat", "1")
    # Another key at any time switches trade.
    assert demo_line.route(_msgs("User's Keypad Entry: 1", "Vreau un detartraj.", "User's Keypad Entry: 7")) == demo_line.Route("intro", "7")
    # Inside a conversation, words that name a trade are the caller's words.
    assert demo_line.route(_msgs("User's Keypad Entry: 7", "O cameră pentru două persoane.")) == demo_line.Route("chat", "7")
    # The menu, on request, and a spoken choice after it.
    assert demo_line.route(_msgs("User's Keypad Entry: 1", "Vreau înapoi la meniu.")) == demo_line.Route("menu")
    assert demo_line.route(_msgs("User's Keypad Entry: 1", "Meniul, vă rog.", "Restaurant.")) == demo_line.Route("intro", "2")


def test_the_menu_is_short_enough_to_sit_through() -> None:
    # ~15 characters a second of Romanian speech: under 40 s with the pitch.
    assert len(demo_line.PITCH + demo_line.menu_text()) < 600


def test_the_hub_assistant_turns_the_keypad_on_the_way_vapi_accepts(monkeypatch) -> None:
    async def base(business_id):
        return {"transcriber": {}, "firstMessage": "x"}

    async def rows(query, *args):
        return [{"term": "Dr. Ioana Marin"}]

    from app.voice import assistant as mod

    monkeypatch.setattr(mod, "build_assistant", base)
    monkeypatch.setattr(demo_line.db, "fetch", rows)
    a = asyncio.run(demo_line.build_demo_assistant("hub"))
    # Vapi answered 400 to a string here: "delimiters must be an array".
    assert isinstance(a["keypadInputPlan"]["delimiters"], list)
    assert a["keypadInputPlan"]["enabled"] is True
    assert a["firstMessageInterruptionsEnabled"] is True
    assert a["firstMessage"].startswith(mod.ANNOUNCEMENT)
    assert "Dr. Ioana Marin" in a["transcriber"]["customVocabulary"]


def test_the_demo_goodbye_still_ends_the_call() -> None:
    for g in demo_line.GOODBYES:
        assert g.endswith("La revedere!")


def test_the_pitch_makes_no_claim_we_cannot_back() -> None:
    text = (demo_line.PITCH + demo_line.menu_text() + " ".join(demo_line.GOODBYES)).lower()
    for claim in ("ron", "lei", "euro", "%", "gratuit", "@", "www", ".ro"):
        assert claim not in text, claim
    assert "—" not in text


# ---------------------------------------------------------------- endpoint --


class _Store:
    def __init__(self) -> None:
        self.appended = []

    async def history(self, ctx):
        return []

    async def append(self, ctx, role, content, text=None):
        self.appended.append((ctx.business_id, role, text))


class _Orchestrator:
    def __init__(self) -> None:
        self.seen = []
        self.deps = type("D", (), {"conversations": _Store()})()

    async def respond_stream(self, ctx, text):
        self.seen.append((ctx, text))
        yield {"type": "text", "delta": "Avem loc mâine."}
        yield {"type": "done", "reply": Reply(text="Avem loc mâine.")}


@pytest.fixture()
def hub(monkeypatch):
    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    monkeypatch.setattr(demo_line, "_hub_id", "hub")
    monkeypatch.setattr(demo_line, "_sandboxes", {})
    monkeypatch.setattr(demo_line, "_templates", {
        "template-clinica": {"name": "Clinica Dentară Aurora", "greeting": "Bună ziua, Clinica Dentară Aurora. Cu ce vă pot ajuta?"},
    })
    created = []

    async def fake_create(template, caller, ip, automations=True):
        created.append((template, caller, automations))
        return {"id": f"sandbox-{len(created)}"}

    monkeypatch.setattr(demo_line.sandbox, "create", fake_create)
    import app.main as main_module

    importlib.reload(main_module)
    main_module.app.state.orchestrator = _Orchestrator()
    client = TestClient(main_module.app)
    client.created = created
    return client


def _say(client, messages) -> str:
    url = llm.llm_url("hub").replace("https://api.example", "") + "/chat/completions"
    r = client.post(url, json={"messages": messages, "call": {"id": "call-9", "customer": {"number": "+40711111111"}}})
    assert r.status_code == 200
    out = ""
    for frame in r.text.strip().split("\n\n"):
        data = frame.split("data: ", 1)[1]
        if data != "[DONE]":
            out += json.loads(data)["choices"][0]["delta"].get("content", "")
    return out


def test_a_key_press_answers_at_once_and_opens_a_quiet_sandbox(hub) -> None:
    said = _say(hub, _msgs("User's Keypad Entry: 1"))
    assert "Clinica Dentară Aurora" in said and said.endswith("Cu ce vă pot ajuta?")
    assert hub.app.state.orchestrator.seen == []  # no model on the menu
    said = _say(hub, _msgs("User's Keypad Entry: 1", "Vreau un detartraj mâine dimineață."))
    assert said.endswith("Avem loc mâine.")
    ctx, _ = hub.app.state.orchestrator.seen[0]
    assert ctx.business_id == "sandbox-1"
    assert ctx.conversation_key == "call-9"
    # Created once, from the clinic, with no WhatsApp automations.
    assert hub.created == [("template-clinica", "+40711111111", False)]
    # The intro is the first line of the sandbox's record.
    appended = hub.app.state.orchestrator.deps.conversations.appended
    assert appended[0][0] == "sandbox-1" and appended[0][1] == "assistant"


def test_nothing_recognised_before_a_choice_gets_the_reprompt(hub) -> None:
    assert _say(hub, _msgs("Alo, cine e?")) == demo_line.REPROMPT


def test_a_goodbye_on_the_demo_line_sells_and_still_hangs_up(hub) -> None:
    said = _say(hub, _msgs("User's Keypad Entry: 1", "Nu, atât. La revedere."))
    assert said in demo_line.GOODBYES


def test_the_playground_still_lists_only_its_own_templates() -> None:
    from app.playground import sandbox

    assert sandbox.TEMPLATE_SLUGS == ("template-clinica", "template-salon", "template-restaurant", "template-service")
