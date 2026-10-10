"""Channel-agnostic conversation types.

`ChannelContext` is the only thing a channel adapter passes into the
orchestrator. It deliberately carries no channel-specific payload -- a WhatsApp
message, a Vapi call and a website chat turn all reduce to the same shape.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field


class Channel(StrEnum):
    VOICE = "voice"
    WHATSAPP = "whatsapp"
    WEB = "web"


class ChannelContext(BaseModel):
    """Identifies who is talking, on behalf of which business, over which channel."""

    business_id: str
    channel: Channel

    #: Stable per-conversation key within the channel: a phone number for
    #: WhatsApp, a call id for voice, a session id for web. Opaque to the core.
    conversation_key: str

    contact_id: str | None = None
    contact_name: str | None = None
    contact_phone: str | None = None

    #: What the customer actually said, as the channel heard it, oldest first
    #: (on the phone: Vapi's final transcripts). When set, stored turns whose
    #: words are not among them were never heard and are left out of what the
    #: model reads. None: the stored history is the conversation.
    heard: list[str] | None = None


class Reply(BaseModel):
    """What the orchestrator hands back. Channels render this; they never decide it."""

    text: str
    #: Set when the agent decided a human must take over.
    escalated: bool = False
    #: Names of tools that ran this turn, for logging and dashboard display.
    tools_used: list[str] = Field(default_factory=list)


class Role(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
