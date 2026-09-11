"""The review reply has one prompt, and the star rating picks its tone."""

from __future__ import annotations

import pytest

from app import reviews
from app.models.kb import KnowledgeBase


class _Block:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _Response:
    def __init__(self) -> None:
        self.content = [_Block("Ne pare rău.")]


@pytest.mark.anyio
async def test_low_rating_uses_the_critical_tone(monkeypatch) -> None:
    captured = {}

    class _Messages:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return _Response()

    class _Client:
        def __init__(self, **kwargs) -> None:
            self.messages = _Messages()

    monkeypatch.setattr(reviews, "AsyncAnthropic", _Client)
    kb = KnowledgeBase(business_id="b", name="Clinica Test")

    text = await reviews.compose_reply(kb, 2, "Ana", "Am așteptat o oră.")

    assert text == "Ne pare rău."
    assert "critică" in captured["system"]
    assert "Clinica Test" in captured["system"]
    assert "2/5" in captured["messages"][0]["content"]


def test_three_stars_and_below_need_a_person() -> None:
    assert reviews.needs_human(3)
    assert reviews.needs_human(1)
    assert not reviews.needs_human(4)
    assert reviews.needs_human(None) is False, "no rating is treated as five stars"
