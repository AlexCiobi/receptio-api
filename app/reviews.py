"""Automatic replies to reviews.

Drafts a reply in the business's voice, from the same Knowledge Base the
receptionist uses, so a review answer never contradicts what the agent tells
callers.

Two rules the code enforces rather than trusts a prompt with:
  * a low-star review is never auto-published — it is drafted and left for a
    human, because the worst possible answer to an angry customer is a fluent
    one written by a machine;
  * nothing is published for a business that has not switched publishing on.
"""

from __future__ import annotations

import logging

from anthropic import AsyncAnthropic

from app import db
from app.config import settings
from app.repos import KnowledgeBaseRepo

logger = logging.getLogger(__name__)

#: At or below this, a person answers.
HUMAN_THRESHOLD = 3


async def draft_reply(business_id: str, review_id: str) -> str | None:
    review = await db.fetchrow(
        """
        select id, author, rating, body, source
        from reviews where id = $1 and business_id = $2
        """,
        review_id,
        business_id,
    )
    if review is None:
        return None

    kb = await KnowledgeBaseRepo().get(business_id)

    tone = (
        "Recenzia e critică. Nu te apăra, nu explica, nu contrazice. "
        "Recunoaște problema, cere scuze scurt și invită persoana să ia legătura "
        "direct. Maximum trei propoziții."
        if (review["rating"] or 5) <= HUMAN_THRESHOLD
        else "Recenzia e pozitivă. Mulțumește scurt și personal. "
        "Maximum două propoziții, fără formule șablon."
    )

    system = (
        f"Scrii răspunsul public al afacerii „{kb.name}” la o recenzie.\n\n"
        f"{tone}\n\n"
        "Reguli: scrii în română, la persoana întâi plural. Nu promiți "
        "compensații, reduceri sau despăgubiri. Nu inventezi detalii despre "
        "vizita clientului. Nu menționezi prețuri. Nu folosi emoji."
    )

    client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    response = await client.messages.create(
        model=settings.model,
        max_tokens=300,
        thinking={"type": "adaptive"},
        output_config={"effort": "low"},
        system=system,
        messages=[
            {
                "role": "user",
                "content": (
                    f"Recenzie {review['rating']}/5 de la {review['author'] or 'un client'}:\n"
                    f"{review['body']}"
                ),
            }
        ],
    )

    text = "\n".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        return None

    await db.execute(
        "update reviews set draft_reply = $2, drafted_at = now() where id = $1",
        review_id,
        text,
    )
    return text


async def handle_new_review(business_id: str, review_id: str) -> dict:
    """Draft, then publish only if it is safe and the business allows it."""
    from app.events import bus

    config = await bus.is_enabled(business_id, "review_reply")
    if config is None:
        return {"status": "disabled"}

    review = await db.fetchrow(
        "select rating from reviews where id = $1 and business_id = $2",
        review_id,
        business_id,
    )
    if review is None:
        return {"status": "not_found"}

    text = await draft_reply(business_id, review_id)
    if text is None:
        return {"status": "failed"}

    rating = review["rating"] or 5
    auto = bool(config.get("auto_publish")) and rating > HUMAN_THRESHOLD

    if not auto:
        await bus.emit(
            business_id,
            "review.needs_human",
            {"review_id": review_id, "rating": rating},
        )
        return {"status": "drafted", "reply": text, "reason": "needs_human"}

    await db.execute(
        "update reviews set published_reply = draft_reply, published_at = now() where id = $1",
        review_id,
    )
    await bus.record_run(business_id, "review_reply")
    return {"status": "published", "reply": text}
