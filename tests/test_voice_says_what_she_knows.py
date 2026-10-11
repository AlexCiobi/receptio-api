"""11 Oct: "a întrebat de program și a zis o clipă, ce drecu, nu știi ca
recepționer ce program ai? … la întrebări gen cât costă, ce program aveți, să
nu mai zică o clipă, să spună direct, și doar când are de verificat ceva să
spună o clipă, precum când e liber".

"Care e programul dumneavoastră?" got "Imediat, verific." ("program" was a
diary word, for "programare") and "Și ce prețuri aveți?" got "O clipă, vă
rog.", on a call placed from his phone.
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from app.channels.voice import llm
from app.config import settings
from app.models.conversation import Reply


def test_what_she_knows_by_heart_gets_no_filler() -> None:
    for turn in (
        "Bună ziua. Care e programul dumneavoastră?",
        "Și ce prețuri aveți?",
        "Cât costă un detartraj?",
        "Sunteți deschiși sâmbătă?",
        "Până la ce oră lucrați mâine?",
        "Când sunteți deschiși?",
        "Unde vă aflați exact?",
        "Aveți parcare la clinică acolo?",
        "Bună seara, cât costă o consultație?",
    ):
        assert llm.filler_for(turn, []) is None, turn


def test_what_she_has_to_check_still_gets_one() -> None:
    for turn in (
        "Aveți loc liber mâine după-amiază?",
        "Vreau o programare mâine dimineață",
        "Aș dori să mă programez la un detartraj.",
        "Aveți ceva marți după-amiază?",
        "Când pot veni la o consultație?",
        "Se poate muta programarea pe joi?",
    ):
        assert llm.filler_for(turn, []) in llm.FILLERS["lookup"], turn
    assert llm.filler_for("Aș vrea să anulez programarea de joi", []) in llm.FILLERS["cancel"]


class _NoStore:
    async def history(self, ctx):
        return []

    async def append(self, ctx, role, content, text=None):
        pass


class _KnowsIt:
    deps = type("D", (), {"conversations": _NoStore()})()

    async def respond_stream(self, ctx, text):
        yield {"type": "text", "delta": "De luni până vineri suntem deschiși de la nouă la nouăsprezece."}
        yield {"type": "done", "reply": Reply(text="")}


class _ChecksAnyway:
    """No diary word in the question, and the model went to the diary."""

    deps = type("D", (), {"conversations": _NoStore()})()

    async def respond_stream(self, ctx, text):
        yield {"type": "tool", "name": "find_available_slots"}
        yield {"type": "text", "delta": "Doctorul Marin are liber vineri de la zece."}
        yield {"type": "done", "reply": Reply(text="")}


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    import app.main as main_module

    importlib.reload(main_module)
    return TestClient(main_module.app)


def _said(client: TestClient, turn: str, call_id: str) -> str:
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "system", "content": "x"}, {"role": "user", "content": turn}], "call": {"id": call_id}},
    )
    frames = [json.loads(f.split("data: ", 1)[1]) for f in r.text.strip().split("\n\n")[:-1]]
    return "".join(f["choices"][0]["delta"].get("content", "") for f in frames)


def test_the_hours_are_said_straight_away(client: TestClient) -> None:
    client.app.state.orchestrator = _KnowsIt()
    said = _said(client, "Bună ziua. Care e programul dumneavoastră?", "call-hours")
    assert "<flush />" not in said, said
    assert said.strip().startswith("De luni până vineri"), said


def test_a_check_she_did_not_announce_is_still_said(client: TestClient) -> None:
    """When the model goes to the diary on a question with no diary word, the
    bridge says so at that moment, not before."""
    client.app.state.orchestrator = _ChecksAnyway()
    said = _said(client, "Doctorul Marin vine și el la clinică?", "call-checks")
    bridge, answer = [p.strip() for p in said.split("<flush />")]
    assert bridge + " " in llm.BRIDGE["find_available_slots"], said
    assert answer == "Doctorul Marin are liber vineri de la zece."


# --- clock times, now written in digits ------------------------------------


def _voiced(client: TestClient, pieces: list[str]) -> str:
    class _Splits:
        deps = type("D", (), {"conversations": _NoStore()})()

        async def respond_stream(self, ctx, text):
            for p in pieces:
                yield {"type": "text", "delta": p}
            yield {"type": "done", "reply": Reply(text="")}

    client.app.state.orchestrator = _Splits()
    return _said(client, "Aveți ceva vineri?", "call-split").split("<flush />")[-1].strip()


def test_a_time_split_anywhere_by_the_stream_is_said_whole(client: TestClient) -> None:
    """The model writes "10:30" and the voice endpoint says it; the stream may
    cut the text anywhere. "la 10:30." held only "30." and went out as "la
    zece:30"; "o" + "ra 9" left "9" a digit (11 Oct)."""
    text = "Vineri avem liber de la 9:00 la 10:30. Vă convine ora 9 sau ora 10?"
    whole = "Vineri avem liber de la nouă la zece și jumătate. Vă convine ora nouă sau ora zece?"
    assert _voiced(client, [text]) == whole
    for i in range(1, len(text)):
        assert _voiced(client, [text[:i], text[i:]]) == whole, (text[:i], text[i:])
    assert _voiced(client, ["Vineri avem liber de la 9:00 l", "a 10:30.", " Vă convine o", "ra 9 sau o", "ra 10?"]) == whole
