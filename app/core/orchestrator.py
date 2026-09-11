"""The shared brain.

Every channel -- voice, WhatsApp, website -- enters here and nowhere else. A fix
to prompting, intent handling or KB retrieval lands in one place and applies to
all three. `tests/test_channel_isolation.py` enforces that structurally.
"""

from __future__ import annotations

import logging
from typing import Any

from anthropic import AsyncAnthropic

from app.config import settings
from app.core.deps import Dependencies
from app.core.prompt import build_system_prompt
from app.core.tools import ToolDispatcher, build_tools
from app.models.conversation import ChannelContext, Reply

logger = logging.getLogger(__name__)

#: Hard ceiling on tool round-trips per turn. The demo supported exactly one and
#: silently returned empty text on a second, so a booking that needed a
#: availability check *and* a confirmation could not complete.
MAX_TOOL_ROUNDS = 6

#: Output ceiling per channel. Voice replies are spoken, so they must be short.
_MAX_TOKENS = {"voice": 300, "whatsapp": 700, "web": 900}


class Orchestrator:
    """Stateless per-request coordinator over the KB, the model and the tools."""

    def __init__(self, deps: Dependencies) -> None:
        self._deps = deps
        #: Read-only access for adapters that need the same tools (voice).
        self.deps = deps
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def respond(self, ctx: ChannelContext, user_text: str) -> Reply:
        """Produce the reply for one inbound message on any channel."""
        kb = await self._deps.kb.get(ctx.business_id)
        store = self._deps.conversations

        await store.append(ctx, role="user", content=user_text)
        history = await store.history(ctx)

        system = build_system_prompt(kb, ctx.channel)
        tools = build_tools(kb)

        dispatcher = ToolDispatcher(
            ctx=ctx,
            kb=kb,
            booking=self._deps.booking,
            search=self._deps.retrieval.search,
            ensure_contact=lambda name, phone: self._deps.contacts.ensure(ctx, name, phone),
        )

        messages: list[dict[str, Any]] = list(history)
        tools_used: list[str] = []

        for _ in range(MAX_TOOL_ROUNDS):
            try:
                response = await self._create(ctx, system, tools, messages)
            except Exception:
                # The model call failed — a 400 for a malformed history, a
                # 529, a timeout. The customer gets an honest apology on the
                # channel they used, not a 500 the channel cannot render.
                logger.exception(
                    "model call failed (business=%s conversation=%s)",
                    ctx.business_id,
                    ctx.conversation_key,
                )
                return Reply(text=_fallback(kb), escalated=False, tools_used=tools_used)

            self._log_usage(ctx, response)

            tool_blocks = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason == "max_tokens" and tool_blocks:
                # Cut off mid-tool-call. The blocks that did arrive are whole
                # (the API only returns complete ones); run the first and let
                # the model continue, rather than hand the caller a fallback.
                logger.warning(
                    "max_tokens with %d tool blocks (business=%s)", len(tool_blocks), ctx.business_id
                )
            elif response.stop_reason != "tool_use":
                text = _extract_text(response)
                await store.append(
                    ctx, role="assistant", content=response.content, text=text
                )
                return Reply(
                    text=text or _fallback(kb),
                    escalated=dispatcher.escalated,
                    tools_used=tools_used,
                )

            # Persist the assistant turn *including* tool_use blocks. The demo
            # dropped these, so the model had no memory that a booking ran and
            # would happily book the same slot twice.
            messages.append({"role": "assistant", "content": response.content})
            await store.append(ctx, role="assistant", content=response.content)

            results = []
            seen: dict[str, str] = {}
            for block in tool_blocks:
                # Identical calls in one response run once; the duplicates get
                # the same result. Parallel calls are disabled above, so this
                # is the belt to that braces.
                signature = f"{block.name}:{sorted(dict(block.input).items())}"
                if signature in seen:
                    payload = seen[signature]
                else:
                    tools_used.append(block.name)
                    payload = await dispatcher.dispatch(block.name, dict(block.input))
                    seen[signature] = payload
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": payload,
                    }
                )

            # All tool results go back in a single user message. Splitting them
            # trains the model out of parallel tool calls.
            messages.append({"role": "user", "content": results})
            await store.append(ctx, role="user", content=results)

        logger.warning(
            "tool loop hit MAX_TOOL_ROUNDS (business=%s conversation=%s)",
            ctx.business_id,
            ctx.conversation_key,
        )
        return Reply(text=_fallback(kb), escalated=True, tools_used=tools_used)

    async def _create(self, ctx: ChannelContext, system, tools, messages):
        return await self._client.messages.create(
            model=settings.model,
            max_tokens=_MAX_TOKENS.get(ctx.channel, 700),
            thinking={"type": "adaptive"},
            output_config={"effort": settings.effort_for(ctx.channel)},
            system=system,
            tools=tools,
            # One tool call per round. Booking is sequential by nature —
            # check, then book, then confirm — and the one time the model
            # was allowed to parallelise it emitted six identical
            # book_appointment calls in a single response, ran out of
            # output tokens, and the turn ended with no booking and no text.
            tool_choice={"type": "auto", "disable_parallel_tool_use": True},
            messages=messages,
        )

    def _log_usage(self, ctx: ChannelContext, response: Any) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        logger.info(
            "usage business=%s channel=%s in=%s out=%s cache_read=%s cache_write=%s",
            ctx.business_id,
            ctx.channel,
            getattr(usage, "input_tokens", None),
            getattr(usage, "output_tokens", None),
            getattr(usage, "cache_read_input_tokens", None),
            getattr(usage, "cache_creation_input_tokens", None),
        )


def _extract_text(response: Any) -> str:
    return "\n".join(
        block.text for block in response.content if block.type == "text"
    ).strip()


def _fallback(kb) -> str:
    contact = f" Ne puteți suna la {kb.phone}." if kb.phone else ""
    return (
        "Îmi pare rău, nu am reușit să procesez cererea. Transmit mesajul unui "
        f"coleg și revenim cât putem de repede.{contact}"
    )
