"""The assistant we hand Vapi must be one Vapi accepts.

A single character Vapi does not allow in `punctuationBoundaries` made the
whole assistant invalid, and a real call was answered by Vapi's English
error voice instead of the receptionist. Vapi's own validation is the only
authority; when a key is available, this asks it. Offline, it checks the
one rule that bit.
"""

from __future__ import annotations

import asyncio
import os

import httpx
import pytest

from app.config import settings
from app.models.kb import KnowledgeBase
from app.voice import assistant as mod

VAPI_ALLOWED_BOUNDARIES = {"。", "，", ".", "!", "?", ";", ")", "،", "۔", "।", "॥", "|", "||", ",", ":"}


class _KB:
    async def get(self, business_id):
        return KnowledgeBase(business_id=business_id, name="Clinica Test", greeting="Bună ziua.")


def _assistant(monkeypatch) -> dict:
    monkeypatch.setattr(settings, "vapi_secret", "test-secret")
    monkeypatch.setattr(settings, "public_url", "https://api.example")
    monkeypatch.setattr(mod, "KnowledgeBaseRepo", _KB)
    return asyncio.run(mod.build_assistant("b1"))


def test_punctuation_boundaries_are_ones_vapi_accepts(monkeypatch) -> None:
    a = _assistant(monkeypatch)
    assert set(a["voice"]["chunkPlan"]["punctuationBoundaries"]) <= VAPI_ALLOWED_BOUNDARIES


@pytest.mark.skipif(not os.environ.get("VAPI_VALIDATE_KEY"), reason="set VAPI_VALIDATE_KEY to validate against Vapi")
def test_vapi_accepts_the_assistant(monkeypatch) -> None:
    a = _assistant(monkeypatch)
    a["name"] = "VALIDATION-PROBE-delete-me"
    headers = {"Authorization": f"Bearer {os.environ['VAPI_VALIDATE_KEY']}"}
    r = httpx.post("https://api.vapi.ai/assistant", json=a, headers=headers, timeout=30)
    assert r.status_code < 400, r.text
    httpx.delete(f"https://api.vapi.ai/assistant/{r.json()['id']}", headers=headers, timeout=30)
