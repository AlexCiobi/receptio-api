"""The shared brain.

Every channel -- voice, WhatsApp, website -- enters here and nowhere else. A fix
to prompting, intent handling or KB retrieval lands in one place and applies to
all three. `tests/test_channel_isolation.py` enforces that structurally.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator

from anthropic import AsyncAnthropic, Timeout

from app.config import settings
from app.core.deps import Dependencies
from app.core.prompt import build_system_prompt, caller_context
from app.core.tools import ToolDispatcher, build_tools
from app.models.conversation import Channel, ChannelContext, Reply

logger = logging.getLogger(__name__)

#: Hard ceiling on tool round-trips per turn. The demo supported exactly one and
#: silently returned empty text on a second, so a booking that needed a
#: availability check *and* a confirmation could not complete.
MAX_TOOL_ROUNDS = 6

#: Output ceiling per channel. Voice replies are spoken, so they must be short.
_MAX_TOKENS = {"voice": 300, "whatsapp": 700, "web": 900}

#: After our own model fails once, this long on Claude before trying it again:
#: a PC that is off would otherwise cost every message a timeout first.
LOCAL_COOLDOWN_S = 60.0


class Orchestrator:
    """Stateless per-request coordinator over the KB, the model and the tools."""

    def __init__(self, deps: Dependencies) -> None:
        self._deps = deps
        #: Read-only access for adapters that need the same tools (voice).
        self.deps = deps
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)
        #: Our own model behind a tunnel, when configured. No retries: Claude
        #: is the retry.
        self._local = (
            AsyncAnthropic(
                base_url=settings.local_llm_url,
                api_key=settings.local_llm_key or "local",
                max_retries=0,
                timeout=Timeout(45.0, connect=5.0),
            )
            if settings.local_llm_url
            else None
        )
        self._local_down_until = 0.0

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
        kb, history = await asyncio.gather(
            self._deps.kb.get(ctx.business_id), store.history(ctx)
        )
        if ctx.heard is not None:
            history = _only_heard(history, ctx.heard)
        history = [*history, {"role": "user", "content": user_text}]
        pending: list[tuple[str, Any, str | None]] = [("user", user_text, None)]

        async def flush() -> None:
            while pending:
                role, content, text = pending.pop(0)
                await store.append(ctx, role=role, content=content, text=text)

        system = build_system_prompt(kb, ctx.channel)
        known = await self._caller(ctx, kb)
        if known:
            system = [*system, known]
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

        #: Whether our own model already answered a round of this turn.
        local_rounds = False

        try:
            for _ in range(MAX_TOOL_ROUNDS):
                local = self._use_local(ctx)
                final: list[Any] = []
                try:
                    if local:
                        try:
                            params = self._params(ctx, system, tools, messages, local=True)
                            async for delta in _stream(self._local, params, final):
                                yield {"type": "text", "delta": delta}
                        except Exception:
                            logger.warning(
                                "local model failed, Claude answers (business=%s conversation=%s)",
                                ctx.business_id,
                                ctx.conversation_key,
                                exc_info=True,
                            )
                            self._local_down_until = time.monotonic() + LOCAL_COOLDOWN_S
                            local = False
                    if not local:
                        # With thinking on, Claude wants its own thinking at the
                        # head of an assistant turn that used tools; a turn our
                        # model began has none, and the API refuses it.
                        params = self._params(ctx, system, tools, messages, thinking=not local_rounds)
                        async for delta in _stream(self._client, params, final):
                            yield {"type": "text", "delta": delta}
                    response = final[-1]
                    local_rounds = local_rounds or local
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
        """Pay a turn's fixed costs before the caller has finished speaking.

        The Knowledge Base read fills the fifteen-second cache, and a model
        request with `max_tokens=0` runs the prefill of this business's
        prompt and returns, generating nothing. Measured on 10 Oct: after
        more than ~6s with no request the model's first word took
        1.46–1.49s; with one of these 0.5–3s before, 0.62–0.67s. The voice
        channel repeats it every few seconds through a call. Same params as
        a real turn (model, thinking, effort, system, tools), or it warms a
        prefix no turn reads.
        """
        try:
            kb = await self._deps.kb.get(business_id)
            ctx = ChannelContext(business_id=business_id, channel=channel, conversation_key="warm")
            local = self._use_local(ctx)
            params = self._params(
                ctx, build_system_prompt(kb, channel), build_tools(kb), [{"role": "user", "content": "."}], local=local
            )
            if local:
                # Ollama refuses max_tokens=0; one token prefills the same prompt.
                params["max_tokens"] = 1
                await self._local.messages.create(**params)
            else:
                params["max_tokens"] = 0
                await self._client.messages.create(**params)
        except Exception:
            logger.warning("warm-up failed for %s", business_id, exc_info=True)

    async def _caller(self, ctx: ChannelContext, kb) -> dict | None:
        """The diary's name and bookings for this WhatsApp number, as a system block."""
        if ctx.channel is not Channel.WHATSAPP or not ctx.contact_phone:
            return None
        try:
            name, upcoming = await asyncio.gather(
                self._deps.contacts.name_for(ctx.business_id, ctx.contact_phone),
                self._deps.contacts.upcoming(ctx.business_id, ctx.contact_phone),
            )
        except Exception:
            logger.warning("could not read the caller's appointments", exc_info=True)
            return None
        return caller_context(name, upcoming, kb.timezone)

    def _use_local(self, ctx: ChannelContext) -> bool:
        return (
            self._local is not None
            and settings.local_for(ctx.channel)
            and time.monotonic() >= self._local_down_until
        )

    def _params(
        self, ctx: ChannelContext, system, tools, messages, *, local: bool = False, thinking: bool = True
    ) -> dict[str, Any]:
        if local:
            # Thinking off: on the DentPlus scenarios it tripled the time to
            # the answer (3s to 9s) and changed none of them (27 Oct).
            model: dict[str, Any] = dict(
                model=settings.local_llm_model,
                thinking={"type": "disabled"},
                # The SDK no longer takes it as an argument (Claude has no
                # temperature since 5); Ollama still reads it from the body.
                extra_body={"temperature": settings.local_llm_temperature},
            )
        else:
            model = dict(
                model=settings.model_for(ctx.channel),
                thinking={"type": "adaptive"} if thinking else {"type": "disabled"},
                output_config={"effort": settings.effort_for(ctx.channel)},
            )
        return dict(
            **model,
            max_tokens=_MAX_TOKENS.get(ctx.channel, 700),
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
            "usage business=%s channel=%s model=%s in=%s out=%s cache_read=%s cache_write=%s",
            ctx.business_id,
            ctx.channel,
            getattr(response, "model", None),
            getattr(usage, "input_tokens", None),
            getattr(usage, "output_tokens", None),
            getattr(usage, "cache_read_input_tokens", None),
            getattr(usage, "cache_creation_input_tokens", None),
        )


async def _stream(client: AsyncAnthropic, params: dict[str, Any], final: list[Any]) -> AsyncIterator[str]:
    """One model call: its text as it comes, then the whole message into `final`."""
    async with client.messages.stream(**params) as stream:
        async for delta in stream.text_stream:
            yield delta
        final.append(await stream.get_final_message())


def _only_heard(history: list[dict[str, Any]], heard: list[str]) -> list[dict[str, Any]]:
    """The stored turns the customer actually took part in.

    On the phone a turn can be answered before the caller has finished: Vapi
    asks at every pause, the model answers "Da. Poftim?" in a second, the
    caller goes on, and nobody hears that answer. It was stored all the same,
    and on a real call (10 Oct) the model then believed it had listed the
    services and asked "Pentru ce serviciu?" three times. A turn stays if its
    words are one of the caller's transcripts, or several in a row (a turn
    split by a pause and put back together); or if it ran a tool, because a
    booking is real whether or not the answer was heard.
    """
    said = [" ".join(h.split()) for h in heard if h and h.strip()]
    spans = set()
    for i in range(len(said)):
        joined = ""
        for j in range(i, len(said)):
            joined = f"{joined} {said[j]}".strip()
            spans.add(joined)

    out: list[dict[str, Any]] = []
    group: list[dict[str, Any]] = []
    keep = True

    def close() -> None:
        ran_tool = any(
            isinstance(m["content"], list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in m["content"])
            for m in group
        )
        if keep or ran_tool:
            out.extend(group)

    for m in history:
        if m["role"] == "user" and isinstance(m["content"], str):
            close()
            group, keep = [], " ".join(m["content"].split()) in spans
        group.append(m)
    close()
    return out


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
