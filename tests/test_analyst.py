"""The Analyst's loop, its sending rules and its door.

The SQL guard has its own file; the walls in the database are checked
against Supabase by hand (see the vault note Tehnic/Analist.md).
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.analyst import agent as agent_mod
from app.analyst import apply as apply_mod
from app.analyst import store
from app.analyst.agent import Analyst

BUSINESS = {"id": "b1", "name": "Clinica Test", "timezone": "Europe/Bucharest", "is_sandbox": False,
            "analyst_enabled": True, "has_whatsapp": True}


class _Block:
    def __init__(self, type: str, **kw) -> None:
        self.type = type
        self.__dict__.update(kw)

    def model_dump(self, exclude_none=True):
        return {k: v for k, v in self.__dict__.items() if v is not None}


class _Response:
    def __init__(self, content, stop_reason) -> None:
        self.content = content
        self.stop_reason = stop_reason
        self.usage = _Block("usage", input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0)


class _Event:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _Stream:
    def __init__(self, response) -> None:
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        async def gen():
            for block in self._response.content:
                if block.type == "text":
                    yield _Event(block.text)
        return gen()

    async def get_final_message(self):
        return self._response


class _Client:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.requests = []
        outer = self

        class _Messages:
            def stream(self, **params):
                outer.requests.append(params)
                return _Stream(outer.responses.pop(0))

        class _Beta:
            messages = _Messages()

        self.beta = _Beta()


@pytest.fixture
def written(monkeypatch):
    rows: list = []

    async def history(thread_id):
        return []

    async def append_many(thread_id, business_id, new_rows):
        rows.extend(new_rows)
        return [f"m{i}" for i in range(len(new_rows))]

    monkeypatch.setattr(store, "history", history)
    monkeypatch.setattr(store, "append_many", append_many)
    return rows


async def _drain(analyst, question="Câte programări am?"):
    return [e async for e in analyst.ask(BUSINESS, "t1", question)]


@pytest.mark.anyio
async def test_parallel_tool_calls_run_and_return_in_one_message(monkeypatch, written):
    ran = []

    async def fake_run(self, name, args):
        ran.append((name, args["purpose"]))
        return json.dumps({"rows": [[1]]}), False

    monkeypatch.setattr(agent_mod.AnalystTools, "run", fake_run)
    client = _Client([
        _Response([
            _Block("tool_use", id="u1", name="query_data", input={"sql": "select 1", "purpose": "A"}),
            _Block("tool_use", id="u2", name="query_data", input={"sql": "select 2", "purpose": "B"}),
        ], "tool_use"),
        _Response([_Block("text", text="Aveți 12 programări.")], "end_turn"),
    ])
    events = await _drain(Analyst(client))

    assert sorted(ran) == [("query_data", "A"), ("query_data", "B")]
    second = client.requests[1]["messages"]
    assert second[-1]["role"] == "user"
    assert [r["tool_use_id"] for r in second[-1]["content"]] == ["u1", "u2"]
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Aveți 12 programări."]
    assert events[-1]["type"] == "done"
    # user, assistant(tool_use), user(tool_result), assistant(answer)
    assert [r["role"] for r in written] == ["user", "assistant", "user", "assistant"]
    assert written[0]["text"] == "Câte programări am?"
    assert written[-1]["text"] == "Aveți 12 programări."


@pytest.mark.anyio
async def test_requests_use_the_strong_model_with_fallbacks_and_a_fixed_system_prompt(monkeypatch, written):
    client = _Client([_Response([_Block("text", text="Bun.")], "end_turn")])
    await _drain(Analyst(client))
    params = client.requests[0]
    assert params["model"] == "claude-opus-5-5"
    assert params["thinking"] == {"type": "adaptive"}
    assert params["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in params["betas"]
    assert "tool_choice" not in params
    # Today's date rides on the question, never in the cached system prompt.
    assert "[Acum:" in params["messages"][-1]["content"][0]["text"]
    assert "[Acum:" not in params["system"][0]["text"]


@pytest.mark.anyio
async def test_a_tool_call_cut_off_by_max_tokens_is_not_run(monkeypatch, written):
    ran = []

    async def fake_run(self, name, args):
        ran.append(name)
        return "{}", False

    monkeypatch.setattr(agent_mod.AnalystTools, "run", fake_run)
    client = _Client([
        _Response([_Block("tool_use", id="u1", name="query_data", input={"sql": "select"})], "max_tokens"),
        _Response([_Block("text", text="Gata.")], "end_turn"),
    ])
    await _drain(Analyst(client))
    assert ran == []
    result = client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True


@pytest.mark.anyio
async def test_a_failure_mid_turn_keeps_the_history_valid(monkeypatch, written):
    async def fake_run(self, name, args):
        return "{}", False

    monkeypatch.setattr(agent_mod.AnalystTools, "run", fake_run)

    client = _Client([_Response([_Block("tool_use", id="u1", name="query_data", input={"sql": "select 1", "purpose": "x"})], "tool_use")])
    events = await _drain(Analyst(client))  # the second round has no response: the stream call raises

    assert any(e["type"] == "error" for e in events)
    roles = [r["role"] for r in written]
    assert roles == ["user", "assistant", "user", "assistant"]
    # Every tool call written has its result right after it.
    assert written[2]["content"][0]["tool_use_id"] == "u1"


@pytest.mark.anyio
async def test_the_last_round_has_no_tools_and_must_answer(monkeypatch, written):
    async def fake_run(self, name, args):
        return "{}", False

    monkeypatch.setattr(agent_mod.AnalystTools, "run", fake_run)
    rounds = [
        _Response([_Block("tool_use", id=f"u{i}", name="query_data", input={"sql": "select 1", "purpose": "x"})], "tool_use")
        for i in range(agent_mod.MAX_ROUNDS - 1)
    ]
    client = _Client([*rounds, _Response([_Block("text", text="Ce am aflat: ...")], "end_turn")])
    events = await _drain(Analyst(client))

    last = client.requests[-1]
    assert last["tool_choice"] == {"type": "none"}
    assert last["messages"][-1]["content"][-1]["text"].startswith("[Sistem: ai ajuns la limita")
    assert "tool_choice" not in client.requests[0]
    assert [e["text"] for e in events if e["type"] == "delta"] == ["Ce am aflat: ..."]
    # The wrap-up note is stored with the tool results it followed.
    assert written[-2]["content"][-1]["type"] == "text"


@pytest.mark.anyio
async def test_a_refusal_keeps_only_words(monkeypatch, written):
    client = _Client([_Response([_Block("tool_use", id="u1", name="query_data", input={})], "refusal")])
    await _drain(Analyst(client))
    final = written[-1]
    assert final["role"] == "assistant"
    assert all(block["type"] == "text" for block in final["content"])


# ------------------------------------------------------------------ apply --

def _proposal(**kw):
    return {"id": "p1", "contact_id": "c1", "contact_name": "Ana Pop", "contact_phone": "0745 111 222",
            "text": "Bună ziua!", "reason": "", "status": "pending", **kw}


@pytest.fixture
def proposals(monkeypatch):
    state = {"p1": _proposal()}
    sets, sent = [], []

    async def get(business_id, ids):
        return [state[i] for i in ids if i in state]

    async def set_proposal(business_id, pid, status, text=None):
        sets.append((pid, status))
        state[pid] = {**state[pid], "status": status, "text": text or state[pid]["text"]}

    async def send_whatsapp(business_id, to, text):
        sent.append((to, text))
        return True

    async def record(*a):
        return None

    monkeypatch.setattr(store, "proposals", get)
    monkeypatch.setattr(store, "set_proposal", set_proposal)
    monkeypatch.setattr(apply_mod.notify, "send_whatsapp", send_whatsapp)
    monkeypatch.setattr(apply_mod.notify, "_record", record)
    return {"state": state, "sets": sets, "sent": sent}


def _window(monkeypatch, is_open: bool):
    async def window(business_id, contact_id):
        return is_open

    monkeypatch.setattr(store, "whatsapp_window_open", window)


@pytest.mark.anyio
async def test_open_window_sends_on_the_clinic_number(monkeypatch, proposals):
    _window(monkeypatch, True)
    out = await apply_mod.apply(BUSINESS, [{"id": "p1", "approve": True}])
    assert out == [{"id": "p1", "status": "sent"}]
    assert proposals["sent"] == [("+40745111222", "Bună ziua!")]


@pytest.mark.anyio
async def test_closed_window_gives_a_wa_me_link_and_sends_nothing(monkeypatch, proposals):
    _window(monkeypatch, False)
    out = await apply_mod.apply(BUSINESS, [{"id": "p1", "approve": True, "text": "Text editat"}])
    assert out[0]["status"] == "manual"
    assert out[0]["link"] == "https://wa.me/40745111222?text=Text%20editat"
    assert proposals["sent"] == []


@pytest.mark.anyio
async def test_sandbox_never_sends_and_never_links(monkeypatch, proposals):
    _window(monkeypatch, True)
    out = await apply_mod.apply({**BUSINESS, "is_sandbox": True}, [{"id": "p1", "approve": True}])
    assert out[0]["status"] == "approved" and "link" not in out[0]
    assert proposals["sent"] == []


@pytest.mark.anyio
async def test_no_whatsapp_number_configured_means_a_link_not_a_mock_send(monkeypatch, proposals):
    _window(monkeypatch, True)
    out = await apply_mod.apply({**BUSINESS, "has_whatsapp": False}, [{"id": "p1", "approve": True}])
    assert out[0]["status"] == "manual"
    assert proposals["sent"] == []


@pytest.mark.anyio
async def test_a_second_click_never_sends_twice(monkeypatch, proposals):
    _window(monkeypatch, True)
    await apply_mod.apply(BUSINESS, [{"id": "p1", "approve": True}])
    await apply_mod.apply(BUSINESS, [{"id": "p1", "approve": True}])
    assert len(proposals["sent"]) == 1


@pytest.mark.anyio
async def test_rejected_is_recorded(monkeypatch, proposals):
    out = await apply_mod.apply(BUSINESS, [{"id": "p1", "approve": False}])
    assert out == [{"id": "p1", "status": "rejected"}]
    assert proposals["sets"] == [("p1", "rejected")]


@pytest.mark.parametrize(
    "raw, digits",
    [("0745 111 222", "40745111222"), ("+40 745 111 222", "40745111222"), ("0040745111222", "40745111222"),
     ("+44 20 7946 0958", "442079460958"), ("123", None), (None, None)],
)
def test_wa_number(raw, digits):
    assert apply_mod._wa_number(raw) == digits


# ------------------------------------------------------------------- door --

def test_routes_refuse_without_the_shared_secret(monkeypatch):
    from app.analyst import router as router_mod
    from app.main import app

    monkeypatch.setattr(router_mod.settings, "analyst_proxy_secret", "s3cret")

    async def business(business_id):
        return {**BUSINESS, "id": business_id}

    monkeypatch.setattr(store, "business", business)
    client = TestClient(app)
    assert client.get("/analyst/status", headers={"x-business-id": "b1"}).status_code == 401
    assert client.get("/analyst/status", headers={"x-analyst-secret": "wrong", "x-business-id": "b1"}).status_code == 401


def test_routes_refuse_when_no_secret_is_configured(monkeypatch):
    from app.analyst import router as router_mod
    from app.main import app

    monkeypatch.setattr(router_mod.settings, "analyst_proxy_secret", "")
    client = TestClient(app)
    assert client.get("/analyst/status", headers={"x-analyst-secret": "", "x-business-id": "b1"}).status_code == 401


def test_a_business_without_the_add_on_gets_403(monkeypatch):
    from app.analyst import router as router_mod
    from app.main import app

    monkeypatch.setattr(router_mod.settings, "analyst_proxy_secret", "s3cret")

    async def business(business_id):
        return {**BUSINESS, "analyst_enabled": False}

    monkeypatch.setattr(store, "business", business)
    client = TestClient(app)
    r = client.get("/analyst/threads", headers={"x-analyst-secret": "s3cret", "x-business-id": "b1"})
    assert r.status_code == 403
