"""Vapi gets the phone's words from our orchestrator, in OpenAI's shape.

The URL is the credential: business id plus an HMAC of it under VAPI_SECRET.
A wrong token is a 403 before anything is read. A good one streams the reply
as chat.completion.chunk events and ends with [DONE], and a tool call the
model reaches for is voiced as a bridge sentence rather than a silence.
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from app.channels.voice import llm
from app.config import settings
from app.models.conversation import Reply


class _NoStore:
    async def history(self, ctx):
        return []

    async def append(self, ctx, role, content, text=None):
        pass


class _Orchestrator:
    def __init__(self) -> None:
        self.seen = []
        self.deps = type("D", (), {"conversations": _NoStore()})()

    async def respond_stream(self, ctx, text):
        self.seen.append((ctx, text))
        yield {"type": "tool", "name": "find_available_slots"}
        yield {"type": "text", "delta": "Avem loc "}
        yield {"type": "text", "delta": "luni la nouă."}
        yield {"type": "done", "reply": Reply(text="Avem loc luni la nouă.", tools_used=["find_available_slots"])}


@pytest.fixture()
def client(monkeypatch) -> TestClient:
    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    import app.main as main_module

    importlib.reload(main_module)
    main_module.app.state.orchestrator = _Orchestrator()
    return TestClient(main_module.app)


def _frames(text: str) -> list[dict | str]:
    out = []
    for frame in text.strip().split("\n\n"):
        data = frame.split("data: ", 1)[1]
        out.append("[DONE]" if data == "[DONE]" else json.loads(data))
    return out


def test_wrong_token_is_refused(client: TestClient) -> None:
    r = client.post("/voice/llm/b1/not-the-token/chat/completions", json={"messages": []})
    assert r.status_code == 403


def test_turn_is_streamed_in_openai_shape_with_a_bridge(client: TestClient) -> None:
    url = llm.llm_url("b1")
    assert url.startswith("https://api.example/voice/llm/b1/")
    r = client.post(
        url.replace("https://api.example", "") + "/chat/completions",
        json={
            "model": "recepta-voice",
            "stream": True,
            "messages": [
                {"role": "system", "content": "Recepționer."},
                {"role": "assistant", "content": "Bună ziua."},
                {"role": "user", "content": "Vreau un detartraj luni."},
            ],
            "call": {"id": "call-42", "customer": {"number": "+40700000001"}},
        },
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")

    frames = _frames(r.text)
    assert frames[-1] == "[DONE]"
    deltas = [f["choices"][0]["delta"].get("content", "") for f in frames[:-1]]
    joined = "".join(deltas)
    assert joined.endswith(" <flush /> Avem loc luni la nouă."), joined
    # "Vreau un detartraj luni" is a look-up turn: the filler goes out at once
    # and the tool bridge stays quiet, so the caller hears one acknowledgement.
    first = joined.split(" <flush />")[0].strip()
    assert first in {f.strip() for f in llm.FILLERS["lookup"]}, first
    assert joined.count("<flush />") == 1
    assert frames[-2]["choices"][0]["finish_reason"] == "stop"
    assert all(f["object"] == "chat.completion.chunk" for f in frames[:-1])

    ctx, text = client.app.state.orchestrator.seen[0]
    assert text == "Vreau un detartraj luni."
    assert ctx.conversation_key == "call-42"
    assert ctx.contact_phone == "+40700000001"
    assert ctx.channel == "voice"


def test_assistant_points_vapi_at_our_llm(monkeypatch) -> None:
    """The assistant Vapi receives runs its model on our side, with no prompt in it."""
    import asyncio

    from app.models.kb import KnowledgeBase
    from app.voice import assistant as mod

    class _KB:
        async def get(self, business_id):
            return KnowledgeBase(business_id=business_id, name="Clinica Test", greeting="Bună ziua.")

    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    monkeypatch.setattr(mod, "KnowledgeBaseRepo", _KB)

    a = asyncio.run(mod.build_assistant("b1"))
    assert a["model"]["provider"] == "custom-llm"
    assert a["model"]["url"] == llm.llm_url("b1")
    assert "tools" not in a["model"]
    assert "Folosește DOAR" not in a["model"]["messages"][0]["content"], "the prompt stays on our side"
    assert a["transcriber"]["provider"] == "soniox" and a["transcriber"]["languages"] == ["ro"]
    assert "Clinica Test" in a["transcriber"]["customVocabulary"]
    assert a["voice"]["model"] == "eleven_flash_v2_5"
    assert "," not in a["voice"]["chunkPlan"]["punctuationBoundaries"], "a comma is not where a sentence ends"
    assert a["voice"]["optimizeStreamingLatency"] <= 3, "level 4 turns off text normalisation"
    assert "tool-calls" not in a["serverMessages"]


def test_every_substantive_turn_gets_an_immediate_specific_filler() -> None:
    assert llm.filler_for("Vreau o programare mâine dimineață", []) in llm.FILLERS["lookup"]
    assert llm.filler_for("Aș vrea să anulez programarea de joi", []) in llm.FILLERS["cancel"]
    assert llm.filler_for("Cât costă un detartraj acolo?", []) in llm.FILLERS["price"]
    assert llm.filler_for("Aveți parcare la clinică acolo?", []) in llm.FILLERS["default"]


def test_no_filler_ever_starts_with_yes() -> None:
    for phrases in list(llm.FILLERS.values()) + list(llm.BRIDGE.values()):
        for p in phrases:
            assert not p.lower().startswith(("da", "sigur", "mulțumesc")), p


def test_short_turns_fragments_goodbyes_and_acks_get_no_filler() -> None:
    for text in (
        "Niciuna.",                       # one word; the caller went straight on
        "Ăă, da. De.",                    # a breath, not a turn
        "Marian Andrei.",                 # a name: the model answers in a second
        "La 10:30, cu",                   # unfinished
        "Aș vrea o programare pentru",    # unfinished
        "Mulțumesc, o seară plăcută!",
        "O seară frumoasă, la revedere.",
        "Nu, atât, mulțumesc.",
        "Da", "Ok", "Nu", "Alo",
    ):
        assert llm.filler_for(text, []) is None, text


def test_no_phrase_repeats_back_to_back() -> None:
    spoken: list[str] = []
    for _ in range(12):
        phrase = llm.filler_for("Aveți liber vineri?", spoken)
        assert phrase not in spoken[-2:], (phrase, spoken[-2:])
        spoken.append(phrase)


def test_an_explicit_goodbye_is_answered_without_the_model() -> None:
    for text in ("Nu, asta, mulțumesc frumos, o zi frumoasă.", "Mulțumesc, la revedere!", "O seară plăcută.", "Bine, pa!"):
        assert llm.is_farewell(text), text
    for text in ("Mulțumesc.", "Mulțumesc, și cât costă?", "O zi frumoasă, dar aveți liber joi?", "Mulțumesc, da."):
        assert not llm.is_farewell(text), text


def test_farewell_turn_streams_a_canned_goodbye(client: TestClient) -> None:
    class _Store:
        rows = []

        async def append(self, ctx, role, content, text=None):
            _Store.rows.append((role, text or content))

    client.app.state.orchestrator.deps = type("D", (), {"conversations": _Store()})()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Mulțumesc, o zi frumoasă!"}], "call": {"id": "call-bye"}},
    )
    frames = _frames(r.text)
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in frames[:-1])
    assert said in llm.GOODBYES
    assert "la revedere" in said.lower(), "must contain Vapi's end-call phrase"
    assert [row[0] for row in _Store.rows] == ["user", "assistant"]


def _assistant_for_test(monkeypatch) -> dict:
    import asyncio

    from app.models.kb import KnowledgeBase
    from app.voice import assistant as mod

    class _KB:
        async def get(self, business_id):
            return KnowledgeBase(business_id=business_id, name="Clinica Test", greeting="Bună ziua.")

    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    monkeypatch.setattr(mod, "KnowledgeBaseRepo", _KB)
    return asyncio.run(mod.build_assistant("b1"))


def test_an_unfinished_sentence_makes_vapi_wait_for_the_rest(monkeypatch) -> None:
    """A real call: "marți sau miercuri, pe la." — Soniox closed the turn in the
    pause before "prânz", and the receptionist asked morning or afternoon. The
    rule with the highest precedence in Vapi's endpointing is a regex on the
    caller's transcript; a turn that ends on a word no sentence ends on waits."""
    import re

    a = _assistant_for_test(monkeypatch)
    rules = a["startSpeakingPlan"]["customEndpointingRules"]
    customer = [r for r in rules if r["type"] == "customer"]
    assert customer, "no customer rule"
    unfinished = next(r for r in customer if r["timeoutSeconds"] >= 1.0)
    pattern = re.compile(unfinished["regex"], re.IGNORECASE)
    for cut in ("marți sau miercuri, pe la.", "Ăă, da. De.", "La 10:30, cu", "Aș vrea o programare pentru", "vreau"):
        assert pattern.search(cut), cut
    for whole in ("Vreau la prânz.", "Ciobanu Alexandru.", "Da.", "Cât costă un detartraj?", "Marți la 12:30 e ok."):
        assert not pattern.search(whole), whole
    assert unfinished["timeoutSeconds"] <= 3


def test_vapi_does_not_reformat_romanian_text_for_the_voice(monkeypatch) -> None:
    """Vapi's formatters are English ones — colons become periods, "14:00"
    becomes "14", dates are rewritten — and on a real call the model's
    "la 12:30" reached the caller as "la 2:30", twice. ElevenLabs reads the
    text itself; only the markup strippers stay on."""
    a = _assistant_for_test(monkeypatch)
    plan = a["voice"]["chunkPlan"]["formatPlan"]
    assert plan["enabled"] is True, "formatting off entirely also drops the markup strippers"
    for f in ("colon", "time", "date", "number", "acronym", "dollarAmount"):
        assert f not in plan["formattersEnabled"], f


def test_no_opening_word_repeats_back_to_back() -> None:
    """Six fillers on one call, four of them "Un moment" — Alexandru heard the
    repetition, not the wording. Two phrases that start the same way are the
    same phrase to a listener."""
    spoken: list[str] = []
    for text in ("Aveți liber vineri?", "Cât costă un detartraj acolo?", "Aveți parcare la clinică acolo?") * 6:
        phrase = llm.filler_for(text, spoken)
        assert phrase is not None
        head = phrase.split()[0].lower().strip(",.")
        assert head not in [s.split()[0].lower().strip(",.") for s in spoken[-2:]], (phrase, spoken[-2:])
        spoken.append(phrase)


def test_fillers_are_varied_across_the_pool() -> None:
    openings = {p.split()[0].lower().strip(",.") for pool in llm.FILLERS.values() for p in pool}
    assert len(openings) >= 4, openings
    assert any("acorda" in p for pool in llm.FILLERS.values() for p in pool), "the phrase Alexandru asked for"


def test_fillers_are_whole_phrases_with_a_pause() -> None:
    """"Imediat." was 0.1s of rushed audio on a real call: a one-word chunk is
    read fast and flat. Every filler is at least two words with a comma, so
    the voice has a phrase to shape."""
    for pool in list(llm.FILLERS.values()) + list(llm.BRIDGE.values()):
        for p in pool:
            assert len(p.split()) >= 2 and "," in p, p


def test_the_greeting_vapi_spoke_opens_our_record_once(client: TestClient) -> None:
    """The model greeted twice on two calls in a row: Vapi speaks the greeting
    before the model exists, so the model's own history started with the
    caller's words and it opened with "Bună ziua" — whatever the prompt said.
    The greeting Vapi sends us is written as the first assistant line, once,
    however many speculative requests the first turn brings."""
    class _Store:
        rows = []

        async def history(self, ctx):
            return [{"role": r[0], "content": r[1]} for r in _Store.rows]

        async def append(self, ctx, role, content, text=None):
            _Store.rows.append((role, text or content))

    client.app.state.orchestrator.deps = type("D", (), {"conversations": _Store()})()
    body = {
        "messages": [
            {"role": "system", "content": "Recepționer."},
            {"role": "assistant", "content": "Bună ziua, ați sunat la Clinica Test. Cu ce vă pot ajuta?"},
            {"role": "user", "content": "Bună ziua. Aș dori un detartraj, vă rog."},
        ],
        "call": {"id": "call-greet"},
    }
    for _ in range(2):  # a speculative request and the real one
        assert client.post(llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions", json=body).status_code == 200
    greetings = [r for r in _Store.rows if r[0] == "assistant" and "ați sunat" in str(r[1])]
    assert len(greetings) == 1, _Store.rows
    assert _Store.rows[0] == greetings[0], "the greeting comes before anything else"


def test_a_greeting_echo_is_not_spoken(client: TestClient) -> None:
    """Defence for the same defect: if the model still opens with a greeting,
    the caller does not hear it."""
    class _Echo:
        deps = type("D", (), {"conversations": _NoStore()})()

        async def respond_stream(self, ctx, text):
            for d in ("Bună ", "ziua. ", "Pentru ce zi ", "doriți programarea?"):
                yield {"type": "text", "delta": d}
            yield {"type": "done", "reply": Reply(text="")}

    client.app.state.orchestrator = _Echo()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Bună ziua. Aș dori un detartraj, vă rog."}], "call": {"id": "call-echo"}},
    )
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1])
    spoken = said.split("<flush />")[-1].strip()
    assert spoken.startswith("Pentru ce zi"), said
    assert "Bună ziua" not in spoken


def test_the_call_ends_only_on_la_revedere_and_titles_are_read_in_full(monkeypatch) -> None:
    """"O zi bună vă dorim!" from the model hung up on a caller who still had
    a question. And "doamna Dr. Marin" was heard as "doctorița" — the data
    has no gender and the voice reads the abbreviation as it likes."""
    a = _assistant_for_test(monkeypatch)
    assert a["endCallPhrases"] == ["la revedere"]
    reps = a["voice"]["chunkPlan"]["formatPlan"]["replacements"]
    assert {"type": "exact", "key": "Dr.", "value": "doctor"} in reps
    assert a["voice"]["stability"] >= 0.65, "the first and second reply sounded like two voices"
    rule = a["startSpeakingPlan"]["customEndpointingRules"][0]
    assert rule["timeoutSeconds"] <= 1.2, "the rule cost every turn ~0.6s on a real call"
