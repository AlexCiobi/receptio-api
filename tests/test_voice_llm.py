"""Vapi gets the phone's words from our orchestrator, in OpenAI's shape.

The URL is the credential: business id plus an HMAC of it under VAPI_SECRET.
A wrong token is a 403 before anything is read. A good one streams the reply
as chat.completion.chunk events and ends with [DONE], and a tool call the
model reaches for is voiced as a bridge sentence rather than a silence.
"""

from __future__ import annotations

import importlib
import json
import re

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
    assert a["voice"]["model"] == "eleven_multilingual_v2"
    assert "," not in a["voice"]["chunkPlan"]["punctuationBoundaries"], "a comma is not where a sentence ends"
    assert "tool-calls" not in a["serverMessages"]


def test_every_substantive_turn_gets_an_immediate_specific_filler() -> None:
    """The model's first word takes 1.3–2.5s on every turn (Vapi's
    modelLatency once the filler no longer masks it); the filler is what the
    caller hears in the meantime. Restricting it to diary turns left three
    seconds of silence on plain ones, on a real call."""
    assert llm.filler_for("Vreau o programare mâine dimineață", []) in llm.FILLERS["lookup"]
    assert llm.filler_for("Aș vrea să anulez programarea de joi", []) in llm.FILLERS["cancel"]
    assert llm.filler_for("Cât costă un detartraj acolo?", []) in llm.FILLERS["price"]
    assert llm.filler_for("Aveți parcare la clinică acolo?", []) in llm.FILLERS["default"]


def test_a_question_is_never_unfinished() -> None:
    assert not llm.looks_unfinished("Pot veni să mi-o rezolve un doctor, cel mai bun pe care îl aveți?")
    assert llm.looks_unfinished("Aș vrea marți sau miercuri, pe la.")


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
    for text in ("Aveți liber vineri?", "Vreau să anulez programarea de joi", "Aveți loc luni dimineață?") * 6:
        phrase = llm.filler_for(text, spoken)
        assert phrase is not None
        head = phrase.split()[0].lower().strip(",.")
        assert head not in [s.split()[0].lower().strip(",.") for s in spoken[-2:]], (phrase, spoken[-2:])
        spoken.append(phrase)


def test_fillers_are_varied_across_the_pool() -> None:
    openings = {p.split()[0].lower().strip(",.…") for pool in llm.FILLERS.values() for p in pool}
    assert len(openings) >= 4, openings
    assert any("acorda" in p for pool in llm.FILLERS.values() for p in pool), "the phrase Alexandru asked for"


def test_fillers_are_whole_phrases_in_plain_punctuation() -> None:
    """"Imediat." was 0.1s of rushed audio on a real call: a one-word chunk is
    read fast and flat, so every filler is at least two words. No ellipsis:
    ElevenLabs reads it as a hesitation and drew out the word before it
    ("prelungea ciudat cuvintele", 9 Oct). No `<break>`: read aloud."""
    for pool in list(llm.FILLERS.values()) + list(llm.BRIDGE.values()):
        for p in pool:
            assert len(p.split()) >= 2, p
            assert "…" not in p and "..." not in p and "<break" not in p, p
            assert p.rstrip().endswith((".", "?", "!")), p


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
    assert a["voice"]["stability"] == 0.5, "the setting of the call he liked best"
    # 0.9 and 0.95 both dragged on real calls, and v4 Turbo's own pace was
    # "prea lentă" (10 Oct): faster than ElevenLabs' default, never slower.
    assert a["voice"]["speed"] > 1.0
    assert not a["startSpeakingPlan"].get("customEndpointingRules"), "cost ~1s on every turn; the wait moved to our side"


def test_a_closing_without_a_question_ends_the_call() -> None:
    """"Nu, atât. Mulțumesc frumos." got "Vă așteptăm mâine" and the line
    stayed open; "te rog închide apelul" got a filler and "O zi bună" without
    the end-call phrase. A caller who says they are done is answered with a
    goodbye that ends the call."""
    for text in ("Nu, atât. Mulțumesc frumos.", "Nu, te rog închide apelul.", "Asta e tot, mulțumesc.", "Nimic altceva."):
        assert llm.is_farewell(text), text
    for text in ("Mulțumesc.", "Atât costă?", "Nu, și cât durează?"):
        assert not llm.is_farewell(text), text


def test_times_are_spoken_in_words() -> None:
    """"la ora 09:00" was read so fast the caller asked for it again. Digits
    are the voice's to rush; words it reads at the pace of speech."""
    f = llm.speak_numbers
    assert f("mâine la ora 09:00 dimineața") == "mâine la ora nouă dimineața"
    assert f("La 12:30 este posibil?") == "La douăsprezece și jumătate este posibil?"
    assert f("marți la 13:15, cu doctor Ionescu") == "marți la treisprezece și un sfert, cu doctor Ionescu"
    assert f("liber între 16:45 și 18:05") == "liber între șaisprezece și patruzeci și cinci și optsprezece și cinci"
    assert f("ora 9 sau ora 14") == "ora nouă sau ora paisprezece"
    assert f("costă 350 de lei, pe 22 septembrie") == "costă 350 de lei, pe 22 septembrie", "prices and dates are left alone"


def test_a_time_split_across_deltas_is_still_spoken_in_words(client: TestClient) -> None:
    class _Split:
        deps = type("D", (), {"conversations": _NoStore()})()

        async def respond_stream(self, ctx, text):
            for d in ("Avem loc mâine la ora 0", "9", ":", "30, cu doctor Ionescu. ", "Vă convine?"):
                yield {"type": "text", "delta": d}
            yield {"type": "done", "reply": Reply(text="")}

    client.app.state.orchestrator = _Split()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Aveți liber mâine dimineață?"}], "call": {"id": "call-split"}},
    )
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1])
    spoken = said.split("<flush />")[-1].strip()
    assert spoken == "Avem loc mâine la ora nouă și jumătate, cu doctor Ionescu. Vă convine?", said


def test_an_unfinished_turn_waits_for_the_rest_before_the_model(client: TestClient, monkeypatch) -> None:
    """"marți sau miercuri, pe la." — the caller was still talking. Vapi's own
    endpointing rule for this cost a second on every turn, so the wait lives
    here: on a turn that reads unfinished, the model is not called for a
    moment. If the caller goes on, Vapi cancels this request and sends the
    whole sentence; if not, the answer is a moment late."""
    import time

    monkeypatch.setattr(llm, "UNFINISHED_GRACE", 0.3)
    orch = client.app.state.orchestrator
    t0 = time.monotonic()
    client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Aș vrea marți sau miercuri, pe la."}], "call": {"id": "call-grace"}},
    )
    assert time.monotonic() - t0 >= 0.3
    assert orch.seen and orch.seen[-1][1].endswith("pe la.")
    t0 = time.monotonic()
    client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Vreau la prânz."}], "call": {"id": "call-grace"}},
    )
    assert time.monotonic() - t0 < 0.3


def test_bridges_name_the_appointment_not_the_caller() -> None:
    """"O clipă, o trec în agendă." right after "Alexandru Ciobanu." — "o" was
    the appointment, but the caller had just said his name."""
    for pool in llm.BRIDGE.values():
        for p in pool:
            assert not re.search(r"\b(o|îl|il|le)\s+(trec|notez|anulez|caut)\b", p.lower()), p


def test_no_hook_ever_hangs_up_on_a_caller(monkeypatch) -> None:
    """Silence hooks (ask at 8s, hang up at 16s) hung up on Alexandru while
    he was talking, on a call where the transcriber produced nothing. No
    hook may end the call; only Vapi's own long silence timeout does, and
    a transcriber failure has a fallback."""
    a = _assistant_for_test(monkeypatch)
    for h in a.get("hooks") or []:
        assert not any(d.get("type") == "tool" and d["tool"]["type"] == "endCall" for d in h["do"]), h
    assert a["silenceTimeoutSeconds"] >= 30
    assert a["transcriber"]["fallbackPlan"]["transcribers"][0]["provider"] == "azure"


def test_a_statement_ending_on_a_verb_or_noun_is_finished() -> None:
    """"…cel mai bun pe care îl aveți." waited the grace period on a real call."""
    for text in ("vreau la un medic top, cel mai top medic pe care îl aveți.", "Da, vreau.", "La ora nouă e bine.", "Îmi spuneți numele."):
        assert not llm.looks_unfinished(text), text
    for text in ("Aș vrea marți sau miercuri, pe la.", "La 10:30, cu", "Aș vrea o programare pentru", "Ăă, da. De."):
        assert llm.looks_unfinished(text), text
    assert llm.UNFINISHED_GRACE <= 1.0


def test_no_more_questions_is_a_goodbye_without_a_filler() -> None:
    for text in ("Nu mai am nicio întrebare.", "Nu, e totul clar.", "Nu mai am întrebări, mulțumesc."):
        assert llm.is_farewell(text), text
        assert llm.filler_for(text, []) is None, text
    assert not llm.is_farewell("E clar, și cât costă?")


def test_a_short_statement_gets_no_filler_but_a_long_one_or_a_question_does() -> None:
    assert llm.filler_for("Nu mai am nimic de adăugat acum.", []) is None
    assert llm.filler_for("Perfect, perfect. Dar între ora zece și unsprezece pot face pe acolo. Aveți sală de așteptare?", []) in llm.FILLERS["default"]
    assert llm.filler_for("Aveți parcare la clinică acolo?", []) in llm.FILLERS["default"]


def test_a_name_after_the_name_was_asked_gets_the_booking_bridge_at_once() -> None:
    """Three seconds of nothing between "Teodor Alexandru." and the bridge."""
    asked = "Îmi puteți spune numele complet, pentru cele două programări?"
    assert llm.filler_for("Teodor Alexandru.", [], asked) in llm.BRIDGE["book_appointment"]
    assert llm.filler_for("Teodor Alexandru.", [], "Vi se potrivește?") not in llm.BRIDGE["book_appointment"]
    assert llm.filler_for("Cât costă?", [], asked) is None or llm.filler_for("Cât costă?", [], asked) in llm.FILLERS["price"]


def test_a_hesitation_is_unfinished_and_gets_no_filler() -> None:
    """Alexandru stammered on purpose and the receptionist came in twice:
    "Aș vrea să spun..." and "Cât costă acest." both read as done."""
    for text in ("Ăă, da. Dar... Mai. Întâi, ă. Aș vrea să spun...", "Cât costă acest.", "Vreau programare ăăă", "Păi, hmmm", "Deci aaaa"):
        assert llm.hesitates(text) or llm.looks_unfinished(text), text
        assert llm.filler_for(text, []) is None, text
    assert llm.HESITATION_GRACE >= 2.0 > llm.UNFINISHED_GRACE


def test_asking_for_a_moment_is_answered_with_patience_not_the_model(client: TestClient) -> None:
    for text in ("Lăsați-mă puțin să mă gândesc.", "Stați puțin.", "O secundă, mă uit în calendar."):
        assert llm.wants_time(text), text
        assert llm.filler_for(text, []) is None, text
    assert not llm.wants_time("Stați puțin, aveți liber marți?")
    orch = client.app.state.orchestrator
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Lăsați-mă puțin să mă gândesc."}], "call": {"id": "call-think"}},
    )
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1])
    assert said in llm.THINKING_ACKS
    assert not orch.seen, "the model is not called"


def test_a_goodbye_waits_a_moment_before_it_ends_the_call(client: TestClient, monkeypatch) -> None:
    """"Nu, atât." — pause — "Deci rămâne mâine la 9, nu?" The canned goodbye
    for "Nu, atât." carries the end-call phrase; spoken on that speculative
    request it would have hung up mid-sentence. It waits, so a continuation
    cancels it."""
    import time

    monkeypatch.setattr(llm, "GOODBYE_GRACE", 0.3)
    t0 = time.monotonic()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Nu, atât."}], "call": {"id": "call-bye-grace"}},
    )
    assert time.monotonic() - t0 >= 0.3
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1])
    assert said in llm.GOODBYES + llm.CLOSING_GOODBYES


def test_an_answer_to_our_question_gets_a_short_acknowledgement() -> None:
    """"Da." to "Vă convine?" waited 2.5–4.1s in silence on every real call
    (21 Sept): no filler on an ack, and the model's first word at ~2.3s.
    After a 3s wait the caller starts again, and the receptionist starts
    at the same moment. An ack to a question of ours gets a word at once;
    an ack said into nothing still gets none."""
    asked = "Marți, ora nouă, cu doctorul Ionescu. Vă convine?"
    assert llm.filler_for("Da.", [], asked) in llm.FILLERS["ack_yes"]
    assert llm.filler_for("Da, e perfect.", [], asked) in llm.FILLERS["ack_yes"]
    assert llm.filler_for("Nu.", [], asked) in llm.FILLERS["ack_no"]
    assert llm.filler_for("Da.", [], "Am notat.") is None
    assert llm.filler_for("Da.", [], "") is None
    assert llm.filler_for("Alo?", [], asked) is None
    for p in llm.FILLERS["ack_no"]:
        assert "perfect" not in p.lower(), p  # never applaud a "no"


def test_a_plain_no_to_anything_else_is_a_goodbye_without_the_model() -> None:
    """"Nu." to "Mai aveți nevoie de altceva?" went through the model and the
    caller waited 2.6–3.7s for the goodbye, on every call. With the question
    known, it is the closing it is; without it, "Nu." is an answer."""
    anything_else = "Programarea este confirmată. Mai aveți nevoie de altceva?"
    assert llm.is_farewell("Nu.", anything_else)
    assert llm.is_farewell("Nu, mulțumesc.", "Mai aveți alte întrebări?")
    assert llm.is_farewell("Nu, nimic.", "Vă mai pot ajuta cu ceva?")
    assert not llm.is_farewell("Nu.", "Vă convine?")
    assert not llm.is_farewell("Nu.", "")
    assert not llm.is_farewell("Nu, aș mai vrea să întreb de preț.", anything_else)
    assert llm.closing_goodbye("Nu.") in llm.CLOSING_GOODBYES
    assert llm.closing_goodbye("Nu, mulțumesc.") in llm.GOODBYES
    for g in llm.CLOSING_GOODBYES:
        assert "la revedere" in g.lower(), g  # the end-call phrase
        assert not g.lower().startswith("cu plăcere"), g


def test_the_caller_is_told_it_is_a_machine_before_the_greeting(monkeypatch) -> None:
    """A legal line, spoken before the business's own greeting on every call:
    an automated assistant, and the call may be recorded (Vapi records by
    default). Platform-level, not the business's to edit."""
    from app.voice import assistant as mod

    a = _assistant_for_test(monkeypatch)
    assert a["firstMessage"].startswith(mod.ANNOUNCEMENT)
    assert a["firstMessage"].endswith("Bună ziua.")
    assert "asistent virtual" in mod.ANNOUNCEMENT and "înregistrat" in mod.ANNOUNCEMENT


def test_a_caller_who_thinks_aloud_is_given_time_before_the_filler(client: TestClient, monkeypatch) -> None:
    """Twice on one call (21 Sept, 09:03) the receptionist's filler came 1.1s
    after a pause the caller meant as thinking — "…cât mai. Devreme." and,
    two turns later, the complete "Cât mai devreme, săptămâna asta." — and
    they went on over her. No text tells a finished sentence from a pause;
    the turn that showed thinking does, and it marks the call: whoever
    thinks aloud once gets the extra wait on every turn after."""
    import time

    thought = "Bună ziua. Am dinții foarte, foarte, foarte, foarte... da, foarte negri și aș vrea să vin să. Săptămâna asta, cât mai. Devreme."
    assert llm.thinks_aloud(thought)
    assert llm.thinks_aloud("Aș vrea o programare, ăă, pentru un detartraj săptămâna asta.")
    assert llm.thinks_aloud("Vreau să vin cu. Copilul la o consultație mâine.")
    assert not llm.thinks_aloud("Cât mai devreme, săptămâna asta.")
    assert not llm.thinks_aloud("Aș dori un detartraj săptămâna asta, miercuri sau joi.")
    assert not llm.thinks_aloud("Foarte bine, mulțumesc.")

    assert llm.grace_for("Aș dori un detartraj săptămâna asta, miercuri sau joi.", "call-fluent") == 0
    assert llm.grace_for(thought, "call-thinker") == llm.THINKING_GRACE
    # the clean sentence two turns later, on the same call, still waits
    assert llm.grace_for("Cât mai devreme, săptămâna asta.", "call-thinker") == llm.THINKING_GRACE
    assert llm.grace_for("Cât mai devreme, săptămâna asta.", "call-fluent") == 0
    # a bare answer to our question is never made to wait
    assert llm.grace_for("Da.", "call-thinker") == 0

    monkeypatch.setattr(llm, "THINKING_GRACE", 0.3)
    orch = client.app.state.orchestrator
    t0 = time.monotonic()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": thought}], "call": {"id": "call-thinker-stream"}},
    )
    assert time.monotonic() - t0 >= 0.3
    frames = _frames(r.text)
    first = frames[1]["choices"][0]["delta"]["content"].replace(llm.FLUSH, "").strip()
    assert first in {f.strip() for f in llm.FILLERS["lookup"]}, first
    assert orch.seen, "the model runs during the wait, so the answer is not late by it"


def test_the_announcement_thanks_the_caller(monkeypatch) -> None:
    from app.voice import assistant as mod

    assert mod.ANNOUNCEMENT.endswith("Mulțumim frumos.")
    assert "poate fi înregistrat. Mulțumim frumos." in mod.ANNOUNCEMENT


def test_a_thinker_is_not_made_to_wait_on_a_turn_they_finished() -> None:
    """The 1.5s that stopped the talk-over cost 2.1–2.9s before her first
    sound on every turn of the 22 Sept call — "parcă s-a mișcat greunel".
    A turn that ends in "?" is finished (the rule `looks_unfinished` already
    keeps), and so is a short answer to a question of ours: neither is a
    pause for thought. Only an unfinished-looking turn from someone who has
    thought aloud still waits."""
    thinking = "Bună ziua. Ăă, mă dor. Foarte tare dinții, nu știu, e..."
    assert llm.grace_for(thinking, "call-t2") == llm.THINKING_GRACE

    # ends with a question mark — he is done, whatever else is in the turn
    asked = llm.grace_for("Da, aș dori să știu, vă rog frumos, ă. Cât costă detartrajul?", "call-t2")
    assert asked == 0, asked
    # a name, right after we asked for it
    assert llm.grace_for("Ciobanu-Alexandru.", "call-t2", "Îmi spuneți numele complet, vă rog?") == 0
    # the 21 Sept turn that talked over him: complete-looking, no question
    assert llm.grace_for("Cât mai devreme, săptămâna asta.", "call-t2") == llm.THINKING_GRACE
    # someone who never thought aloud waits for nothing
    assert llm.grace_for("Cât mai devreme, săptămâna asta.", "call-fluent2") == 0


def test_the_voice_is_his_on_multilingual_v2_faster_and_calmer(monkeypatch) -> None:
    """10 Oct, his fourth call: v4 Turbo is "prea lentă" and puts an accent on
    word endings "zici că e horny". Through Vapi v4 Turbo takes neither speed
    nor stability (measured: speed 1.15 left the greeting at 14.5–14.8 chars/s,
    stability 1.0 left its pitch swinging 3.7–3.9 semitones). Multilingual v2
    is the calmest measured (2.9 semitones, lower pitch) and takes speed; he
    chose it at 1.15. v4 Turbo, held to Romanian, if it fails."""
    from app.config import settings as s

    a = _assistant_for_test(monkeypatch)
    v = a["voice"]
    assert v["voiceId"] == s.voice_id == "gbLy9ep70G3JW53cTzFC"
    assert (v["model"], v["speed"], v["stability"]) == ("eleven_multilingual_v2", 1.05, 0.5)
    assert v["optimizeStreamingLatency"] == 0
    (fallback,) = v["fallbackPlan"]["voices"]
    assert (fallback["voiceId"], fallback["model"], fallback["language"]) == (s.voice_id, "eleven_v4_turbo", "ro")
    # The fallback needs the plan too, or "la 12:30" is "la 2:30" again.
    assert fallback["chunkPlan"] == v["chunkPlan"]


def test_the_receptionist_starts_speaking_after_0_4s_not_0_7(monkeypatch) -> None:
    """"Să răspundă imediat ce termin de vorbit" (10 Oct). 0.7s of Vapi's wait
    sat in front of every first sound; 0.4 is what the call he liked best ran
    on, and a breath mid-sentence is held on our side (UNFINISHED_GRACE)."""
    a = _assistant_for_test(monkeypatch)
    assert a["startSpeakingPlan"]["waitSeconds"] == 0.4


def test_the_number_answers_as_the_business_it_belongs_to(monkeypatch) -> None:
    """10 Oct: the keypad menu is gone. +1 219 285 7454 belongs to DentPlus
    again, and the call gets DentPlus's own receptionist, warmed up while the
    greeting plays."""
    import asyncio

    from app.channels.voice import router as voice_router
    from app.voice import assistant as mod

    class _Businesses:
        async def by_voice_number(self, number):
            assert number == "+12192857454"
            return {"id": "dentplus-id", "slug": "dentplus"}

    class _Repos:
        businesses = _Businesses()

    warmed = []

    class _Orchestrator:
        async def warm(self, business_id, channel):
            warmed.append((business_id, channel))

    async def _build(business_id):
        return {"name": f"Receptio — {business_id}"}

    monkeypatch.setattr(mod, "build_assistant", _build)

    async def run():
        out = await voice_router._assistant_request(
            {"call": {"phoneNumber": {"number": "+12192857454"}}}, _Repos(), _Orchestrator()
        )
        await asyncio.sleep(0)
        return out

    out = asyncio.run(run())
    assert out == {"assistant": {"name": "Receptio — dentplus-id"}}
    assert warmed[0] == ("dentplus-id", "voice")


def test_a_question_after_totul_e_clar_gets_its_filler() -> None:
    """10 Oct: "Ăă, totul este clar. Dar am o întrebare, de fapt. Cât durează
    și cât costă detartrajul?" got no filler — "totul este clar" reads as a
    goodbye — and three seconds of silence. A turn that asks for something
    is not a closing, the same rule `is_farewell` keeps."""
    asked = "Este totul clar sau mai aveți întrebări?"
    turn = "Ăă, totul este clar. Dar am o întrebare, de fapt. Cât durează și cât costă detartrajul?"
    assert not llm.is_farewell(turn, asked)
    assert llm.filler_for(turn, [], asked) in llm.FILLERS["price"]
    # A closing with nothing asked still gets none.
    assert llm.filler_for("Ăă, totul este clar. Mulțumesc frumos.", [], asked) is None


def test_the_waits_are_short_enough_to_feel_like_an_answer() -> None:
    """10 Oct: "a răspuns cam greu". One "Ăă" made him a thinker for the
    whole call and every filler after waited 1.5s; the goodbye waited 1s
    more. Both shortened: the filler still waits a little for a caller who
    pauses to think, and the goodbye a moment for a continuation."""
    # 0.7 still put 0.7s in front of his first two answers on 10 Oct, the
    # "lag la început de apel": "Aș dori o. Am o carie…" made him a thinker.
    assert llm.THINKING_GRACE <= 0.3
    assert llm.GOODBYE_GRACE <= 0.6


def test_the_model_is_kept_warm_for_the_whole_call(monkeypatch) -> None:
    """10 Oct, measured: after more than ~6s without a request, the model's
    first word takes 1.46–1.49s; with a max_tokens=0 request 0.5–3s before,
    0.62–0.67s. A caller is quiet longer than that between turns, every
    turn. So from the moment the call is answered until its end-of-call
    report, the prefix is warmed every few seconds."""
    import asyncio

    from app.channels.voice import router as voice_router

    monkeypatch.setattr(voice_router, "KEEP_WARM_EVERY", 0.01)

    class _Businesses:
        async def by_voice_number(self, number):
            return {"id": "dentplus-id", "slug": "dentplus"}

    class _Repos:
        businesses = _Businesses()

    warmed = []

    class _Orchestrator:
        async def warm(self, business_id, channel):
            warmed.append(business_id)

    async def _build(business_id):
        return {"name": "x"}

    from app.voice import assistant as mod

    monkeypatch.setattr(mod, "build_assistant", _build)

    async def run():
        call = {"id": "call-warm", "phoneNumber": {"number": "+12192857454"}}
        await voice_router._assistant_request({"call": call}, _Repos(), _Orchestrator())
        await asyncio.sleep(0.1)
        during = len(warmed)
        voice_router.stop_keeping_warm("call-warm")
        await asyncio.sleep(0.05)
        after = len(warmed)
        await asyncio.sleep(0.1)
        return during, after, len(warmed)

    during, after, later = asyncio.run(run())
    assert during >= 3, "warmed again and again while the call is on"
    assert later == after, "and not once after the call ended"
    assert "call-warm" not in voice_router._warming


def test_the_warm_up_writes_no_words_and_matches_real_turns(monkeypatch) -> None:
    """max_tokens=0: the API runs the prefill and returns, nothing is
    generated or billed as output. Same model, thinking, effort, system and
    tools as a real voice turn, or it warms a prefix no turn reads."""
    import asyncio

    import app.core.orchestrator as orch
    from app.core.deps import Dependencies
    from app.models.conversation import Channel
    from app.models.kb import KnowledgeBase

    sent = []

    class _Messages:
        async def create(self, **kw):
            sent.append(kw)

    class _Client:
        def __init__(self, *a, **k):
            self.messages = _Messages()

    class _KB:
        async def get(self, business_id):
            return KnowledgeBase(business_id=business_id, name="Clinica Test")

    monkeypatch.setattr(orch, "AsyncAnthropic", _Client)
    o = orch.Orchestrator(Dependencies(kb=_KB(), retrieval=None, conversations=None, contacts=None, booking=None))
    asyncio.run(o.warm("b1", Channel.VOICE))
    (kw,) = sent
    assert kw["max_tokens"] == 0
    assert "stream" not in kw
    assert kw["model"] == settings.voice_model
    assert kw["thinking"] == {"type": "adaptive"} and kw["output_config"] == {"effort": "low"}
    assert kw["system"] and kw["tools"]


def test_a_silent_caller_is_asked_then_signed_off_but_never_hung_up_on(monkeypatch) -> None:
    """10 Oct: after "Este totul clar?" he stayed silent 10–15s on purpose and
    the receptionist said nothing and did not close. Now: "Mai sunteți pe
    fir?" after 8s of silence, a sign-off at 18s (the hooks' own lines do
    not restart Vapi's clock: at 8s and 10s they came back to back). Neither ends the
    call — on 20 Sept a silence hook hung up on him while the transcriber
    heard nothing (it cannot tell a quiet caller from a deaf one); only
    Vapi's own 30s silence timeout does."""
    a = _assistant_for_test(monkeypatch)
    hooks = [h for h in a["hooks"] if h["on"] == "customer.speech.timeout"]
    assert [h["options"]["timeoutSeconds"] for h in hooks] == [8, 18]
    ask, sign_off = hooks
    assert ask["do"] == [{"type": "say", "exact": list(llm.STILL_THERE)}]
    assert sign_off["do"] == [{"type": "say", "exact": list(llm.SIGN_OFF)}]
    for h in hooks:
        assert h["options"]["triggerMaxCount"] == 1 and h["options"]["triggerResetMode"] == "onUserSpeech"
        assert all(action["type"] == "say" for action in h["do"]), "no endCall, ever"
    for line in llm.SIGN_OFF + llm.STILL_THERE:
        assert not any(p in line.lower() for p in a["endCallPhrases"]), "a sign-off that says la revedere hangs up"
    assert a["silenceTimeoutSeconds"] >= 30


def test_yes_to_are_you_there_gets_no_applause() -> None:
    """"Mai sunteți pe fir?" — "Da." is not an answer to be thanked for."""
    assert llm.filler_for("Da.", [], llm.STILL_THERE[0]) is None


def test_a_model_that_stalls_is_covered_by_a_filler(client: TestClient, monkeypatch) -> None:
    """10 Oct, 07:02: "Ok. Mulțumesc frumos." waited 8.7s for the model's
    first word, in silence; not reproducible after. If nothing has been said
    2.5s into a turn, the receptionist says a short "un moment"."""
    import asyncio

    monkeypatch.setattr(llm, "STALL_AFTER", 0.1)

    class _Slow:
        deps = type("D", (), {"conversations": _NoStore()})()

        async def respond_stream(self, ctx, text):
            await asyncio.sleep(0.4)
            yield {"type": "text", "delta": "Cu plăcere! La revedere!"}
            yield {"type": "done", "reply": Reply(text="Cu plăcere! La revedere!")}

    client.app.state.orchestrator = _Slow()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": [{"role": "user", "content": "Ok."}], "call": {"id": "call-stall"}},
    )
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1])
    stall, rest = said.split("<flush />")
    assert stall.strip() + " " in llm.STALLS, said
    assert rest.strip() == "Cu plăcere! La revedere!"


def test_a_caller_who_paused_gets_the_whole_sentence_heard_and_a_moment(client: TestClient, monkeypatch) -> None:
    """His mother's call, 10 Oct: the model gets both pieces of her sentence,
    and nothing is said until the patience wait has passed."""
    import time

    monkeypatch.setattr(llm, "PAUSER_GRACE", 0.4)
    got = {}

    class _Echo:
        deps = type("D", (), {"conversations": _NoStore()})()

        async def respond_stream(self, ctx, text):
            got["text"], got["heard"] = text, ctx.heard
            yield {"type": "text", "delta": "Joi avem liber la ora trei. Vă convine?"}
            yield {"type": "done", "reply": Reply(text="")}

    client.app.state.orchestrator = _Echo()
    messages = [
        {"role": "system", "content": "x"},
        {"role": "assistant", "content": "Bună ziua, ați sunat la Clinica DentPlus. Cu ce vă pot ajuta?"},
        {"role": "user", "content": "Aș vrea și eu o programare, vineri. Sau. Joi."},
        {"role": "assistant", "content": "Un moment, vă rog."},
        {"role": "user", "content": "Și să fie după ora 2."},
    ]
    t0 = time.monotonic()
    r = client.post(
        llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
        json={"messages": messages, "call": {"id": "call-mother"}},
    )
    elapsed = time.monotonic() - t0
    assert got["text"] == "Aș vrea și eu o programare, vineri. Sau. Joi. Și să fie după ora 2."
    assert got["heard"] == ["Aș vrea și eu o programare, vineri. Sau. Joi.", "Și să fie după ora 2."]
    assert elapsed >= 0.4, elapsed
    said = "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1])
    assert "Joi avem liber" in said


def test_once_closing_every_answer_asks_for_more_questions(client: TestClient) -> None:
    """10 Oct: after "Este totul clar sau mai aveți întrebări?" he asked the
    price, got it, and then there was silence: the answer ended on a full
    stop. Once the receptionist has asked that, every answer of hers that
    does not end on a question gets "Mai aveți alte întrebări?" — so the
    caller says "nu, mulțumesc" and the call can close."""

    def said_for(answer: str, asked: str) -> str:
        class _A:
            deps = type("D", (), {"conversations": _NoStore()})()

            async def respond_stream(self, ctx, text):
                yield {"type": "text", "delta": answer}
                yield {"type": "done", "reply": Reply(text=answer)}

        client.app.state.orchestrator = _A()
        messages = [
            {"role": "system", "content": "x"},
            {"role": "assistant", "content": asked},
            {"role": "user", "content": "Da, am o întrebare. Cât durează detartrajul?"},
        ]
        r = client.post(
            llm.llm_url("b1").replace("https://api.example", "") + "/chat/completions",
            json={"messages": messages, "call": {"id": f"call-close-{abs(hash(answer + asked))}"}},
        )
        return "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(r.text)[:-1]).split("<flush />")[-1].strip()

    closing = "Programarea este confirmată. Este totul clar sau mai aveți întrebări?"
    said = said_for("Detartrajul durează patruzeci și cinci de minute.", closing)
    assert said.endswith(llm.ANYTHING_ELSE_QUESTIONS), said
    # She asked something herself: nothing added.
    said = said_for("Durează patruzeci și cinci de minute. Doriți să mutăm programarea?", closing)
    assert said.endswith("Doriți să mutăm programarea?"), said
    # Before the closing question, answers are left alone.
    said = said_for("Detartrajul durează patruzeci și cinci de minute.", "Bună ziua, cu ce vă pot ajuta?")
    assert said == "Detartrajul durează patruzeci și cinci de minute.", said


def test_no_thanks_to_more_questions_closes_the_call() -> None:
    asked = llm.ANYTHING_ELSE_QUESTIONS
    assert llm.is_farewell("Nu, nu mai am, mulțumesc frumos.", asked)
    assert llm.is_farewell("Nu, mulțumesc.", asked)
    assert "La revedere" in llm.closing_goodbye("Nu, nu mai am, mulțumesc frumos.")
    # One more question is not a goodbye.
    assert not llm.is_farewell("Nu, mai am o întrebare.", asked)
    assert not llm.is_farewell("Da, mai am o întrebare.", asked)


def test_numbers_are_not_rushed(monkeypatch) -> None:
    """10 Oct: at 1.15 she stumbled over "patruzeci și cinci de minute" like
    someone talking too fast. Measured on a sentence full of numbers: 18.4
    characters a second at 1.15, 16.2 at 1.05, 15.6 at 1.0 (v4 Turbo, which
    he found slow, read the greeting at 14.8)."""
    a = _assistant_for_test(monkeypatch)
    assert 1.0 < a["voice"]["speed"] <= 1.05


def test_a_brand_written_in_camel_case_is_read_in_romanian(monkeypatch) -> None:
    """"Zice plas în loc de plus, la DentPlus": a name written as one word
    with a capital inside reads as English. Handed to the voice as "Dent
    plus", the second part is a Romanian word."""
    import asyncio

    from app.models.kb import KnowledgeBase
    from app.voice import assistant as mod

    class _KB:
        async def get(self, business_id):
            return KnowledgeBase(business_id=business_id, name="Clinica DentPlus", greeting="Bună ziua.")

    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    monkeypatch.setattr(mod, "KnowledgeBaseRepo", _KB)
    a = asyncio.run(mod.build_assistant("b1"))
    for plan in (a["voice"]["chunkPlan"], a["voice"]["fallbackPlan"]["voices"][0]["chunkPlan"]):
        reps = plan["formatPlan"]["replacements"]
        assert {"type": "exact", "key": "DentPlus", "value": "Dent plus"} in reps
        assert {"type": "exact", "key": "Dr.", "value": "doctor"} in reps
    assert mod.spoken_name("SmileCare Studio") == {"SmileCare": "Smile care"}
    assert mod.spoken_name("Clinica Dentară Sfânta Maria") == {}
