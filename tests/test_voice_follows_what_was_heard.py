"""On the phone, the model reads what was said, all of it, and nothing else.

10 Oct, his mother's call: she speaks slowly, with long pauses. "Aș vrea și
eu o programare, săptămâna viitoare, vineri. Sau. Joi." — pause, "Un moment,
vă rog." — "Și să fie după ora 2." The model was handed only the last piece
and never knew she wanted an appointment on Thursday or Friday. Meanwhile
answers to half-sentences ("Da. Poftim?") that the caller never heard were
in its history, so it believed it had listed the services. It asked "Pentru
ce serviciu?" three times and she gave up.
"""

from __future__ import annotations

import pytest

from app.channels.voice import llm
from app.core import orchestrator as orch
from app.models.conversation import Channel, ChannelContext

from tests.test_turn_writes_are_buffered import _Block, _Response, _client, _deps

GREETING = "Acest apel este preluat de un asistent virtual. Bună ziua, ați sunat la Clinica DentPlus. Cu ce vă pot ajuta?"


def _vapi(*pairs):
    return [{"role": "system", "content": "x"}] + [{"role": r, "content": c} for r, c in pairs]


def test_a_turn_split_by_our_filler_is_put_back_together() -> None:
    messages = _vapi(
        ("assistant", GREETING),
        ("user", "Bună ziua. Aș vrea și eu o programare, săptămâna viitoare, vineri. Sau. Joi."),
        ("assistant", "Un moment, vă rog."),
        ("user", "Și să fie după ora 2."),
    )
    assert llm.caller_turn(messages) == (
        "Bună ziua. Aș vrea și eu o programare, săptămâna viitoare, vineri. Sau. Joi. Și să fie după ora 2."
    )


def test_a_filler_cut_off_mid_word_still_counts_as_ours() -> None:
    messages = _vapi(
        ("assistant", GREETING),
        ("user", "Aș vrea o programare joi."),
        ("assistant", "Vă rog să-mi acordați un"),
        ("user", "După ora două."),
    )
    assert llm.caller_turn(messages) == "Aș vrea o programare joi. După ora două."


def test_a_real_answer_in_between_keeps_the_turns_apart() -> None:
    messages = _vapi(
        ("assistant", GREETING),
        ("user", "Aș vrea o programare joi."),
        ("assistant", "Un moment, verific agenda. Joi avem liber la ora două. Vă convine?"),
        ("user", "Da, perfect."),
    )
    assert llm.caller_turn(messages) == "Da, perfect."


def test_a_caller_who_goes_on_after_we_spoke_is_given_more_time() -> None:
    split = _vapi(
        ("assistant", GREETING),
        ("user", "Aș vrea o programare, vineri. Sau. Joi."),
        ("assistant", "Un moment, vă rog."),
        ("user", "Și să fie după ora 2."),
        ("assistant", "Joi avem liber la ora trei. Vă convine?"),
        ("user", "Păi joi."),
    )
    fluent = _vapi(("assistant", GREETING), ("user", "Aș vrea o programare joi după ora două."))
    assert llm.pauses_mid_sentence(split)
    assert not llm.pauses_mid_sentence(fluent)
    assert llm.patience_for(split, "Păi joi.") == llm.PAUSER_GRACE >= 1.5
    # A question too: "…cât. Costă?" — 1s — "La ce mi-ai făcut acolo
    # rezervare?" (10 Oct). It ends a sentence, not necessarily the turn.
    assert llm.patience_for(split, "Cât costă?") == llm.PAUSER_GRACE
    assert llm.patience_for(fluent, "Păi joi.") == 0
    assert llm.patience_for(fluent, "Cât costă?") == 0


class _History:
    def __init__(self, rows) -> None:
        self.rows, self.written = rows, []

    async def history(self, ctx):
        return list(self.rows)

    async def append(self, ctx, role, content, text=None):
        self.written.append((role, content))


@pytest.mark.anyio
async def test_turns_the_caller_never_heard_are_left_out(monkeypatch) -> None:
    seen = []

    def _recording_client(script):
        cls = _client(script)

        class _C(cls):
            def __init__(self, **kw):
                super().__init__(**kw)
                inner = self.messages.stream

                def stream(**kwargs):
                    seen.append(kwargs["messages"])
                    return inner(**kwargs)

                self.messages.stream = stream

        return _C

    rows = [
        {"role": "assistant", "content": [{"type": "text", "text": GREETING}]},
        {"role": "user", "content": "Și să fie după ora 2."},
        {"role": "assistant", "content": [{"type": "text", "text": "Pentru ce serviciu?"}]},
        # answered to a half-sentence, cancelled on the phone, never heard
        {"role": "user", "content": "Da. Poftim?"},
        {"role": "assistant", "content": [{"type": "text", "text": "Consultație, detartraj sau albire?"}]},
        # also never heard as such, but a booking ran: it stays
        {"role": "user", "content": "Ion Pop"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "book_appointment", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "{}"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "Am notat."}]},
    ]
    store = _History(rows)
    monkeypatch.setattr(orch, "AsyncAnthropic", _recording_client([_Response([_Block("text", text="Bine.")], "end_turn")]))
    o = orch.Orchestrator(_deps(store))
    heard = ["Și să fie după ora 2.", "Da.", "Poftim? N-am zis nimic."]
    ctx = ChannelContext(business_id="b", channel=Channel.VOICE, conversation_key="call-m", heard=heard)

    [e async for e in o.respond_stream(ctx, "Poftim? N-am zis nimic.")]

    sent = seen[0]
    texts = [m["content"] for m in sent if m["role"] == "user" and isinstance(m["content"], str)]
    assert texts == ["Și să fie după ora 2.", "Ion Pop", "Poftim? N-am zis nimic."]
    assert not any("albire" in str(m["content"]) for m in sent)


def test_the_voice_prompt_does_not_ask_the_same_question_again() -> None:
    from app.core.prompt import _CHANNEL_STYLE

    voice = _CHANNEL_STYLE[Channel.VOICE]
    assert "aceeași întrebare" in voice
    assert "consultație" in voice
    # After the closing question, every answer asks again (10 Oct).
    assert "Mai aveți alte întrebări?" in voice
