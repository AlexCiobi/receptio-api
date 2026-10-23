"""Meta WhatsApp Cloud API channel adapter.

Thin by design: verify, route to a tenant, hand the text to the orchestrator,
send the reply back. No prompt text, no tool logic, no KB access lives here --
`tests/test_channel_isolation.py` fails the build if any of that creeps in.
"""

from __future__ import annotations

import hashlib
import hmac
import logging

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

from app.channels.whatsapp.client import WhatsAppClient
from app.config import settings
from app.core.orchestrator import Orchestrator
from app.models.conversation import Channel, ChannelContext

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/whatsapp", tags=["whatsapp"])


def _verify_signature(raw_body: bytes, header: str | None) -> bool:
    """Validate Meta's X-Hub-Signature-256.

    demo-dentplus omitted this entirely, so its webhook accepted any POST from
    anyone on the internet and would happily bill Anthropic tokens for it.
    """
    secret = settings.whatsapp_app_secret
    if not secret:
        logger.error("WHATSAPP_APP_SECRET unset; rejecting inbound webhook")
        return False
    if not header or not header.startswith("sha256="):
        return False

    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


@router.get("")
async def verify(request: Request) -> PlainTextResponse:
    """Meta's one-time subscription handshake."""
    params = request.query_params
    if (
        params.get("hub.mode") == "subscribe"
        and params.get("hub.verify_token") == settings.whatsapp_verify_token
        and settings.whatsapp_verify_token
    ):
        return PlainTextResponse(params.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="verification failed")


@router.post("")
async def receive(
    request: Request,
    background: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None),
) -> dict[str, str]:
    """Acknowledge fast, process out of band.

    Meta retries anything slower than a few seconds, which is how you get
    duplicate replies.
    """
    raw = await request.body()
    if not _verify_signature(raw, x_hub_signature_256):
        raise HTTPException(status_code=403, detail="invalid signature")

    payload = await request.json()

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            phone_number_id = value.get("metadata", {}).get("phone_number_id")
            if not phone_number_id:
                continue

            for message in value.get("messages", []):
                if message.get("type") != "text":
                    # Images, audio and interactive replies are dropped for now.
                    # Logged rather than silently ignored so the gap is visible.
                    logger.info(
                        "unsupported WhatsApp message type=%s", message.get("type")
                    )
                    continue

                background.add_task(
                    _handle,
                    request.app.state.orchestrator,
                    request.app.state.repos,
                    phone_number_id,
                    message["id"],
                    message["from"],
                    message["text"]["body"],
                    value.get("contacts", [{}])[0].get("profile", {}).get("name"),
                )

    return {"status": "ok"}


def e164(number: str) -> str:
    """"+40700000002" from whatever Meta hands over."""
    digits = "".join(ch for ch in number if ch.isdigit())
    return f"+{digits}" if digits else number


async def _handle(
    orchestrator: Orchestrator,
    repos,
    phone_number_id: str,
    message_id: str,
    from_number: str,
    text: str,
    profile_name: str | None,
) -> None:
    """Route one inbound message to its tenant and reply."""
    try:
        if await repos.dedup.seen(message_id):
            return

        business = await repos.businesses.by_whatsapp_phone_number_id(phone_number_id)
        if business is None:
            logger.warning("no business for phone_number_id=%s", phone_number_id)
            return

        # asyncpg rows are mappings, not objects: `business.id` raised, the
        # exception was caught and logged, and every WhatsApp message in the
        # product's history was acknowledged to Meta and then dropped.
        ctx = ChannelContext(
            business_id=str(business["id"]),
            channel=Channel.WHATSAPP,
            conversation_key=from_number,
            contact_name=profile_name,
            # Meta sends "40700000002"; the phone line and every contact on
            # file say "+40700000002". Without the plus, a booking made by
            # phone was a stranger's on WhatsApp and could not be cancelled.
            contact_phone=e164(from_number),
        )

        client = WhatsAppClient(phone_number_id, business["whatsapp_token"])
        await client.mark_read(message_id)

        reply = await orchestrator.respond(ctx, text)
        await client.send(from_number, reply.text)

    except Exception:
        logger.exception("failed handling WhatsApp message id=%s", message_id)
