"""The speech-to-speech line reads the same prompt and tools, reshaped for Gemini.

Gemini's function declarations take an OpenAPI subset: `additionalProperties`
and `strict` (which our Anthropic tools carry) are dropped, nothing else.
"""

from __future__ import annotations

from app.core.tools import build_tools
from app.models.kb import KnowledgeBase
from app.voice.realtime import SPOKEN_RULES, _raw_schema


def test_tool_schemas_lose_only_what_gemini_rejects() -> None:
    tools = build_tools(KnowledgeBase(business_id="b", name="Test"))
    for tool in tools:
        raw = _raw_schema(tool)
        assert set(raw) == {"name", "description", "parameters"}
        assert "additionalProperties" not in str(raw) and "'strict'" not in str(raw)
        assert set(raw["parameters"]["properties"]) == set(tool["input_schema"]["properties"])


def test_she_says_the_hours_in_words_here() -> None:
    assert "Ignoră regula despre orele scrise cu cifre" in SPOKEN_RULES
    assert "La revedere!" in SPOKEN_RULES
