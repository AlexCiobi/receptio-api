"""Meta Cloud API send client.

Per-tenant: the token and phone number id come from the `businesses` row, not
from process env, so one deployment serves every client.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

logger = logging.getLogger(__name__)

GRAPH_API = "https://graph.facebook.com/v21.0"

#: WhatsApp rejects bodies over 4096 characters outright.
MAX_BODY = 4000


def _chunk(text: str, limit: int = MAX_BODY) -> list[str]:
    """Split on paragraph, then line, then hard boundaries."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(" "))
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _template_param(value: str) -> str:
    """Meta refuses newlines, tabs and runs of 4+ spaces inside a parameter."""
    return " ".join(str(value).split())


class WhatsAppClient:
    def __init__(self, phone_number_id: str, token: str | None) -> None:
        self._phone_number_id = phone_number_id
        self._token = token

    @property
    def _configured(self) -> bool:
        return bool(self._phone_number_id and self._token)

    async def send(self, to: str, body: str) -> bool:
        """Send a text reply, chunked and retried."""
        if not self._configured:
            logger.info("[MOCK WhatsApp] to %s:\n%s", to, body)
            return True

        for part in _chunk(body):
            ok = await self._post(
                {
                    "messaging_product": "whatsapp",
                    "to": to,
                    "type": "text",
                    "text": {"body": part},
                }
            )
            if not ok:
                return False
        return True

    async def send_template(
        self, to: str, name: str, language: str, parameters: list[str]
    ) -> bool:
        """Send a pre-approved template with positional body parameters.

        The only way to reach someone more than 24 hours after their last
        message. Meta substitutes {{1}}, {{2}}, … in the approved body with
        `parameters`, in order. Parameters may not contain newlines or more
        than four consecutive spaces; Meta rejects the message otherwise.
        """
        if not self._configured:
            logger.info("[MOCK WhatsApp template] to %s: %s %s", to, name, parameters)
            return True

        return await self._post(
            {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "template",
                "template": {
                    "name": name,
                    "language": {"code": language},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [
                                {"type": "text", "text": _template_param(p)} for p in parameters
                            ],
                        }
                    ],
                },
            }
        )

    async def mark_read(self, message_id: str) -> None:
        if not self._configured:
            return
        await self._post(
            {
                "messaging_product": "whatsapp",
                "status": "read",
                "message_id": message_id,
            }
        )

    async def _post(self, payload: dict) -> bool:
        url = f"{GRAPH_API}/{self._phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {self._token}"}

        delay = 0.5
        async with httpx.AsyncClient(timeout=15.0) as client:
            for attempt in range(3):
                try:
                    response = await client.post(url, json=payload, headers=headers)
                    if response.status_code < 400:
                        return True
                    # 4xx other than rate limiting will not improve on retry.
                    if response.status_code != 429 and response.status_code < 500:
                        logger.error(
                            "WhatsApp send rejected %s: %s",
                            response.status_code,
                            response.text[:300],
                        )
                        return False
                except httpx.HTTPError as exc:
                    logger.warning("WhatsApp send attempt %s failed: %s", attempt + 1, exc)

                await asyncio.sleep(delay)
                delay *= 2

        logger.error("WhatsApp send failed after retries")
        return False
