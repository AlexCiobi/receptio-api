"""Knowledge Base domain models.

One `KnowledgeBase` per business. This is the single source of truth that every
channel (voice, WhatsApp, website) reads from -- see `app/kb/service.py`.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class Service(BaseModel):
    """A bookable service offered by the business."""

    id: str
    name: str
    description: str | None = None
    duration_min: int | None = None
    price_display: str | None = None  # e.g. "200-350 RON"; display text, never math


class StaffMember(BaseModel):
    """A person the business schedules against."""

    id: str
    name: str
    role: str | None = None
    specialties: list[str] = Field(default_factory=list)


class Faq(BaseModel):
    question: str
    answer: str
    category: str | None = None


class Policies(BaseModel):
    """Business rules the agent must state consistently across channels."""

    cancellation: str | None = None
    deposit: str | None = None
    late_arrival: str | None = None
    other: dict[str, str] = Field(default_factory=dict)


class KnowledgeBase(BaseModel):
    """Everything the agent is allowed to assert about one business.

    Structured fields are rendered into the system prompt on every request.
    Freeform documents are *not* -- they are retrieved on demand via the
    `search_knowledge` tool so the cached prompt prefix stays small.
    """

    business_id: str
    name: str
    phone: str | None = None
    address: str | None = None
    email: str | None = None
    timezone: str = "Europe/Bucharest"
    locale: str = "ro"

    greeting: str | None = None
    hours: dict[str, str] = Field(default_factory=dict)
    services: list[Service] = Field(default_factory=list)
    staff: list[StaffMember] = Field(default_factory=list)
    faqs: list[Faq] = Field(default_factory=list)
    policies: Policies = Field(default_factory=Policies)

    escalation_sla: str | None = None
    emergency_keywords: list[str] = Field(default_factory=list)

    #: True when this business has indexed freeform documents. Gates whether the
    #: `search_knowledge` tool is offered at all -- never offer a tool that can
    #: only return nothing.
    has_documents: bool = False
