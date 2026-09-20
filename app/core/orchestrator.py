"""The shared brain.

Every channel -- voice, WhatsApp, website -- enters here and nowhere else. A fix
to prompting, intent handling or KB retrieval lands in one place and applies to
all three. `tests/test_channel_isolation.py` enforces that structurally.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator

from anthropic import AsyncAnthropic

from app.config import settings
from app.core.deps import Dependencies
from app.core.prompt import build_system_prompt
from app.core.tools import ToolDispatcher, build_tools
from app.models.conversation import Channel, ChannelContext, Reply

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
        async for event in self.respond_stream(ctx, user_text):
            if event["type"] == "done":
                return event["reply"]
        raise RuntimeError("stream ended without a reply")  # pragma: no cover

    async def respond_stream(
        self, ctx: ChannelContext, user_text: str
    ) -> AsyncIterator[dict[str, Any]]:
        """The same turn, as it happens.

        Yields `{"type": "text", "delta": str}` as the model writes, so a voice
        channel can start speaking the first sentence while the last is still
        being generated; `{"type": "tool", "name": str}` when a tool runs; and
        finally `{"type": "done", "reply": Reply}`. `respond` is this, drained.
        """
        store = self._deps.conversations
        # The KB and the history do not depend on each other: one round trip,
        # not two. This turn's message is added locally and *not yet written*:
        # everything the turn produces is queued and flushed together when the
        # turn completes, in conversation order. Vapi sends a speculative
        # request on every pause in the caller's speech and cancels it when
        # they go on — five requests for one sentence, on a real call — and
        # writing the user message up front put every one of those partial
        # transcripts into the history the model reads.
        kb, history, caller = await asyncio.gather(
            self._deps.kb.get(ctx.business_id), store.history(ctx), self._caller_name(ctx)
        )
        history = [*history, {"role": "user", "content": user_text}]
        pending: list[tuple[str, Any, str | None]] = [("user", user_text, None)]

        async def flush() -> None:
            while pending:
                role, content, text = pending.pop(0)
                await store.append(ctx, role=role, content=content, text=text)

        system = build_system_prompt(kb, ctx.channel, caller_name=caller)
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

        try:
            for _ in range(MAX_TOOL_ROUNDS):
                try:
                    async with self._client.messages.stream(**self._params(ctx, system, tools, messages)) as stream:
                        async for delta in stream.text_stream:
                            yield {"type": "text", "delta": delta}
                        response = await stream.get_final_message()
                except Exception:
                    # The model call failed — a 400 for a malformed history, a
                    # 529, a timeout. The customer gets an honest apology on the
                    # channel they used, not a 500 the channel cannot render.
                    logger.exception(
                        "model call failed (business=%s conversation=%s)",
                        ctx.business_id,
                        ctx.conversation_key,
                    )
                    await flush()
                    text = _fallback(kb)
                    yield {"type": "text", "delta": text}
                    yield {"type": "done", "reply": Reply(text=text, escalated=False, tools_used=tools_used)}
                    return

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
                    pending.append(("assistant", response.content, text))
                    await flush()
                    if not text:
                        text = _fallback(kb)
                        yield {"type": "text", "delta": text}
                    yield {
                        "type": "done",
                        "reply": Reply(
                            text=text, escalated=dispatcher.escalated, tools_used=tools_used
                        ),
                    }
                    return

                # Persist the assistant turn *including* tool_use blocks. The demo
                # dropped these, so the model had no memory that a booking ran and
                # would happily book the same slot twice.
                messages.append({"role": "assistant", "content": response.content})
                pending.append(("assistant", response.content, None))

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
                        yield {"type": "tool", "name": block.name}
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
                pending.append(("user", results, None))
        except asyncio.CancelledError:
            # The caller gave up on this turn before it finished — on the phone,
            # because they kept talking and Vapi cancelled its speculative
            # request. Nothing was heard, so nothing is remembered — unless a
            # tool already ran: then the booking is real, and the model must
            # know about it next turn.
            if tools_used:
                await flush()
            raise

        logger.warning(
            "tool loop hit MAX_TOOL_ROUNDS (business=%s conversation=%s)",
            ctx.business_id,
            ctx.conversation_key,
        )
        await flush()
        text = _fallback(kb)
        yield {"type": "text", "delta": text}
        yield {"type": "done", "reply": Reply(text=text, escalated=True, tools_used=tools_used)}

    async def warm(self, business_id: str, channel: Channel) -> None:
        """Pay the first turn's fixed costs before the caller has said a word.

        Called when a call is answered. The Knowledge Base read fills the
        fifteen-second cache, and a tiny model call writes the prompt cache
        for this business, so the first real turn — the one that sets the
        caller's impression — is not also the slow one. About a cent; the
        greeting takes four seconds to say, which is plenty of time.
        """
        try:
            kb = await self._deps.kb.get(business_id)
            ctx = ChannelContext(business_id=business_id, channel=channel, conversation_key="warm")
            params = self._params(ctx, build_system_prompt(kb, channel), build_tools(kb), [{"role": "user", "content": "."}])
            params["max_tokens"] = 16
            await self._client.messages.create(**params)
        except Exception:
            logger.warning("warm-up failed for %s", business_id, exc_info=True)

    async def _caller_name(self, ctx: ChannelContext) -> str | None:
        """A returning customer is recognised from the channel's identity.

        WhatsApp hands us a profile name; on the phone there is only the
        number, and the business may already know whose it is.
        """
        if ctx.contact_name:
            return ctx.contact_name
        if not ctx.contact_phone:
            return None
        try:
            return await self._deps.contacts.lookup(ctx)
        except Exception:  # noqa: BLE001 — a failed look-up must not cost the turn
            logger.warning("contact look-up failed for %s", ctx.conversation_key, exc_info=True)
            return None

    def _params(self, ctx: ChannelContext, system, tools, messages) -> dict[str, Any]:
        return dict(
            model=settings.model_for(ctx.channel),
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
