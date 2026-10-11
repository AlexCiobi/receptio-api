"""What the receptionist said in a turn, split the way the caller hears it.

`<flush />` marks where the voice is told to speak now: after a filler or a
bridge, and since 11 Oct after the first sentence of an answer too. So the
parts are told apart by what they say, not by where the flushes fall.
"""

from __future__ import annotations

from app.channels.voice import llm


def parts(said: str) -> tuple[list[str], str]:
    """(our fillers, bridges and stalls, in order; the answer)."""
    pieces = [p.strip() for p in said.split("<flush />") if p.strip()]
    ours = [p for p in pieces if llm.is_ours(p)]
    answer = " ".join(p for p in pieces if not llm.is_ours(p))
    return ours, answer
