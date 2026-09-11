"""A conversation with an unanswered tool call must not be poisoned for good.

Seen on the published playground: a response cut off by max_tokens stored an
assistant turn full of tool_use blocks with no tool_result after it, and from
then on every message in that chat came back as a 400 from the model API —
the customer could never get another answer.
"""

from __future__ import annotations

from app.repos import repair_history


def _use(id_: str) -> dict:
    return {"type": "tool_use", "id": id_, "name": "book_appointment", "input": {}}


def _result(id_: str) -> dict:
    return {"type": "tool_result", "tool_use_id": id_, "content": "{}"}


def test_unanswered_tool_use_is_removed() -> None:
    history = [
        {"role": "user", "content": "15:00 e perfect."},
        {"role": "assistant", "content": [{"type": "text", "text": "O clipă."}, _use("t1"), _use("t2")]},
        {"role": "user", "content": "Mai sunteți acolo?"},
    ]
    out = repair_history(history)
    assert out[1]["content"] == [{"type": "text", "text": "O clipă."}]
    assert len(out) == 3


def test_assistant_turn_left_empty_is_dropped() -> None:
    history = [
        {"role": "user", "content": "15:00 e perfect."},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "…"}, _use("t1")]},
        {"role": "user", "content": "Alo?"},
    ]
    out = repair_history(history)
    assert [m["role"] for m in out] == ["user", "user"]


def test_answered_tool_use_is_kept_whole() -> None:
    history = [
        {"role": "user", "content": "Vreau o programare."},
        {"role": "assistant", "content": [_use("t1")]},
        {"role": "user", "content": [_result("t1")]},
        {"role": "assistant", "content": [{"type": "text", "text": "Gata."}]},
    ]
    assert repair_history(history) == history


def test_window_opening_on_an_orphan_result_skips_it() -> None:
    history = [
        {"role": "user", "content": [_result("t0")]},
        {"role": "assistant", "content": [{"type": "text", "text": "Gata."}]},
        {"role": "user", "content": "Mulțumesc."},
    ]
    out = repair_history(history)
    assert out[0]["role"] == "assistant"
    assert len(out) == 2
