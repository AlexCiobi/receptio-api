"""Ports the orchestrator depends on.

Declared as protocols so the core has no import edge into storage or channels,
and so tests can substitute in-memory doubles without a database.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from app.booking.base import BookingAdapter
from app.models.conversation import ChannelContext
from app.models.kb import KnowledgeBase


class KnowledgeBasePort(Protocol):
    async def get(self, business_id: str) -> KnowledgeBase:
        """Assemble the KB for a business. Single source of truth for all channels."""
        ...


class RetrievalPort(Protocol):
    async def search(self, business_id: str, query: str) -> list[dict[str, Any]]:
        """Return relevant chunks from the business's indexed documents."""
        ...


class ConversationStore(Protocol):
    async def history(self, ctx: ChannelContext) -> list[dict[str, Any]]:
        """Prior turns as Anthropic message dicts, oldest first."""
        ...

    async def append(
        self,
        ctx: ChannelContext,
        role: str,
        content: Any,
        text: str | None = None,
    ) -> None:
        """Persist one turn. `content` may contain tool_use / tool_result blocks."""
        ...


class ContactStore(Protocol):
    async def ensure(self, ctx: ChannelContext, name: str | None) -> str:
        """Find or create the contact for this conversation; return its id."""
        ...

    async def lookup(self, ctx: ChannelContext) -> str | None:
        """The name the business already has for this channel identity, if any."""
        ...


@dataclass(frozen=True)
class Dependencies:
    kb: KnowledgeBasePort
    retrieval: RetrievalPort
    conversations: ConversationStore
    contacts: ContactStore
    booking: BookingAdapter
