"""What our own voice agent needs to know about a business before a call.

The counterpart of `assistant.py` for the line we run ourselves
(`app/channels/phone`, LiveKit) instead of Vapi. It lives here, not in the
channel, for the same reason: it reads the Knowledge Base, which the
channel-isolation test forbids inside a channel. The phrases and the
vocabulary are the Vapi line's own, imported, so the two lines say the same
things and hear the same words.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.repos import KnowledgeBaseRepo
from app.config import settings
from app.voice.assistant import ANNOUNCEMENT, _vocabulary, spoken_name


@dataclass(frozen=True)
class Line:
    """One business's phone line, as the agent uses it for a call."""

    business_id: str
    name: str
    #: The legal line and then the business's own greeting, said on pickup.
    greeting: str
    #: Words the transcriber should expect: services, staff, the name.
    vocabulary: list[str]
    #: Soniox's general context: what kind of call this is.
    context: dict[str, str]
    #: Written form -> spoken form, applied to everything the voice reads.
    #: "Dr." was read as "doctorița" on a real call; "DentPlus" as an
    #: English brand ("plas").
    replacements: dict[str, str] = field(default_factory=dict)


async def line_for(business_id: str, kb_repo: KnowledgeBaseRepo | None = None) -> Line:
    kb = await (kb_repo or KnowledgeBaseRepo()).get(business_id)
    greeting = kb.greeting or f"Bună ziua, ați sunat la {kb.name}. Cu ce vă pot ajuta?"
    return Line(
        business_id=business_id,
        name=kb.name,
        greeting=f"{ANNOUNCEMENT} {greeting}" if settings.phone_announcement else greeting,
        vocabulary=_vocabulary(kb),
        context={
            "domain": "recepție telefonică, programări",
            "topic": f"apel la {kb.name}: programări, servicii, nume și prenume de persoane din România",
        },
        replacements={"Dr.": "doctor", **spoken_name(kb.name)},
    )
