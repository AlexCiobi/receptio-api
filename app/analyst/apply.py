"""What "Aplică decizia" does with the messages the owner approved.

WhatsApp lets a business write freely only within 24 hours of the customer's
last message to it; outside that, only a template Meta has approved. So an
approved message goes out on the clinic's number when the window is open, and
otherwise comes back as a wa.me link the owner sends from their own phone.
A sandbox (the demo clinic) never sends and never links: its numbers are
made up and might belong to someone.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote

from app import notify
from app.analyst import store

logger = logging.getLogger(__name__)


async def apply(business: dict[str, Any], decisions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each decision -> {id, status, link?, note?}. Rejections are recorded too."""
    by_id = {d["id"]: d for d in decisions}
    current = {p["id"]: p for p in await store.proposals(business["id"], list(by_id))}
    out = []
    for pid, decision in by_id.items():
        proposal = current.get(pid)
        if proposal is None:
            out.append({"id": pid, "status": "unknown"})
            continue
        if proposal["status"] in ("sent", "manual", "rejected"):
            # Decided already: a second click never sends twice.
            out.append({"id": pid, "status": proposal["status"], **_link_for(business, proposal)})
            continue
        text = (decision.get("text") or proposal["text"]).strip()[:1000]
        if not decision.get("approve"):
            await store.set_proposal(business["id"], pid, "rejected")
            out.append({"id": pid, "status": "rejected"})
            continue
        proposal = {**proposal, "text": text}
        out.append(await _send(business, proposal))
    return out


async def _send(business: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    pid, text = proposal["id"], proposal["text"]
    if business.get("is_sandbox"):
        await store.set_proposal(business["id"], pid, "approved", text)
        return {"id": pid, "status": "approved", "note": "Cont demo: mesajul nu se trimite."}
    phone = _wa_number(proposal.get("contact_phone"))
    if not phone:
        await store.set_proposal(business["id"], pid, "failed", text)
        return {"id": pid, "status": "failed", "note": "Clientul nu are un număr de telefon."}
    if business.get("has_whatsapp") and proposal.get("contact_id") and await store.whatsapp_window_open(business["id"], proposal["contact_id"]):
        if await notify.send_whatsapp(business["id"], "+" + phone, text):
            await notify._record(business["id"], proposal["contact_id"], "whatsapp", text, "")
            await store.set_proposal(business["id"], pid, "sent", text)
            return {"id": pid, "status": "sent"}
        logger.warning("analyst proposal %s: WhatsApp send failed, falling back to a link", pid)
    await store.set_proposal(business["id"], pid, "manual", text)
    return {"id": pid, "status": "manual", "link": wa_link(phone, text)}


def _link_for(business: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any]:
    if proposal["status"] != "manual" or business.get("is_sandbox"):
        return {}
    phone = _wa_number(proposal.get("contact_phone"))
    return {"link": wa_link(phone, proposal["text"])} if phone else {}


def wa_link(phone_digits: str, text: str) -> str:
    return f"https://wa.me/{phone_digits}?text={quote(text)}"


def _wa_number(phone: str | None) -> str | None:
    """A number as wa.me wants it: country code and digits only."""
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if phone.strip().startswith("00"):
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 10:
        digits = "4" + digits  # 07xx xxx xxx, a Romanian mobile
    return digits if 10 <= len(digits) <= 15 else None
