"""The shared brain.

Every channel -- voice, WhatsApp, website -- enters here and nowhere else. A fix
to prompting, intent handling or KB retrieval lands in one place and applies to
all three. `tests/test_channel_isolation.py` enforces that structurally.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator

from anthropic import AsyncAnthropic

from app.config import settings
from app.core.deps import Dependencies
from app.core.prompt import LEAN_BOOK, LEAN_ESCAPE, LEAN_NAME, build_system_prompt, caller_context, lean_rule, phone_conversation_rules
from app.core.tools import BOOK, CANCEL, FIND_SLOTS, ToolDispatcher, build_tools
from app.models.conversation import Channel, ChannelContext, Reply

logger = logging.getLogger(__name__)

#: Hard ceiling on tool round-trips per turn. The demo supported exactly one and
#: silently returned empty text on a second, so a booking that needed a
#: availability check *and* a confirmation could not complete.
MAX_TOOL_ROUNDS = 6

#: How long the diary's free times read for a lean turn stay good. The voice
#: line's keep-warm loop reads them every few seconds; a booking made through
#: this orchestrator drops them at once.
LEAN_SLOTS_TTL = 20.0

#: Output ceiling per channel. Voice replies are spoken, so they must be short.
#: The ceiling includes the model's thinking: at 300 on the phone, Claude
#: once thought through all of it and wrote nothing (his sixth call, 12 Oct:
#: "nu am reușit să procesez cererea"). The answers stay short by the prompt.
_MAX_TOKENS = {"voice": 1200, "whatsapp": 1400, "web": 1600}


class Orchestrator:
    """Stateless per-request coordinator over the KB, the model and the tools."""

    def __init__(self, deps: Dependencies, lean_model: str | None = None) -> None:
        self._deps = deps
        #: A faster model for lean turns, as a LiveKit Inference id (only our
        #: own voice line passes one). 12 Oct, on DentPlus's prompt: Haiku's
        #: first sentence at a median ~1.1–1.3s, gpt-5.4-mini's at 0.75s,
        #: with correct Romanian. Turns with tools stay with Claude.
        self._lean_model = lean_model
        self._lean_llm = None
        #: Read-only access for adapters that need the same tools (voice).
        self.deps = deps
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)
        #: business id -> (read at, free times as text), for lean turns.
        self._free_slots: dict[str, tuple[float, str | None]] = {}

    async def respond(self, ctx: ChannelContext, user_text: str) -> Reply:
        """Produce the reply for one inbound message on any channel."""
        async for event in self.respond_stream(ctx, user_text):
            if event["type"] == "done":
                return event["reply"]
        raise RuntimeError("stream ended without a reply")  # pragma: no cover

    async def respond_stream(
        self, ctx: ChannelContext, user_text: str, lean: bool = False
    ) -> AsyncIterator[dict[str, Any]]:
        """The same turn, as it happens.

        Yields `{"type": "text", "delta": str}` as the model writes, so a voice
        channel can start speaking the first sentence while the last is still
        being generated; `{"type": "tool", "name": str}` when a tool runs; and
        finally `{"type": "done", "reply": Reply}`. `respond` is this, drained.

        `lean` asks without the tools, for a voice turn that should not need
        them (the hours, a price): the first word comes ~0.7s sooner. If the
        model answers `LEAN_ESCAPE` instead, the turn yields `{"type":
        "lean_miss"}`, writes nothing, and the channel asks again without
        `lean`. Off by default; only our own voice line turns it on.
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
        tools = build_tools(kb)
        if self._lean_model:
            # Our own voice line (only it passes a lean model): how she talks.
            system = [*system, phone_conversation_rules()]
        if not lean and self._lean_model:
            # Claude answers this turn on our own line: it gets the caller too.
            extra = caller_context(await self._lean_booked(ctx, kb))
            if extra:
                system = [*system, extra]
        if lean:
            started = asyncio.get_running_loop().time()
            free, booked = await asyncio.gather(self._lean_free_slots(ctx, kb), self._lean_booked(ctx, kb))
            logger.info(
                "lean turn: free slots %s in %.2fs",
                "known" if free else "unknown",
                asyncio.get_running_loop().time() - started,
            )
            system, tools = [*system, lean_rule(free, booked)], []

        dispatcher = ToolDispatcher(
            ctx=ctx,
            kb=kb,
            booking=self._deps.booking,
            search=self._deps.retrieval.search,
            ensure_contact=lambda name, phone: self._deps.contacts.ensure(ctx, name, phone),
        )

        messages: list[dict[str, Any]] = list(history)
        tools_used: list[str] = []

        if lean and self._lean_model:
            try:
                text = ""
                head: str | None = ""
                if self._lean_model.startswith("anthropic/"):
                    # Claude on our own key: LiveKit's inference credit ran
                    # out mid-call on 13 Oct ("LLM token credit quota
                    # exceeded") and the line went quiet.
                    deltas = _lean_stream_claude(self._client, self._lean_model[len("anthropic/"):], system, messages)
                else:
                    if self._lean_llm is None:
                        from livekit.agents.inference import LLM as InferenceLLM

                        # One instance per call: its HTTP connection stays warm
                        # between turns (a fresh one cost ~0.8s on the first turn).
                        self._lean_llm = InferenceLLM(model=self._lean_model)
                    deltas = _lean_stream(self._lean_llm, system, messages)
                async for delta in deltas:
                    if head is not None:
                        head += delta
                        start = head.lstrip()
                        if start.startswith(LEAN_ESCAPE):
                            logger.info("lean miss for %r", user_text[:80])
                            yield {"type": "lean_miss"}
                            return
                        if start.startswith((LEAN_BOOK, LEAN_NAME)):
                            continue  # the whole line, then act on it below
                        if LEAN_ESCAPE.startswith(start) or LEAN_BOOK.startswith(start) or LEAN_NAME.startswith(start):
                            continue
                        delta, head = head, None
                    text += delta
                    yield {"type": "text", "delta": delta}
                if head and head.strip().startswith(LEAN_NAME):
                    async for event in self._lean_rename(ctx, head.strip()[len(LEAN_NAME):], pending, flush):
                        yield event
                    return
                if head and head.strip().startswith(LEAN_BOOK):
                    async for event in self._lean_book(ctx, kb, dispatcher, head.strip()[len(LEAN_BOOK):], pending, flush, tools_used):
                        yield event
                    return
                if head and head.strip():
                    if LEAN_ESCAPE.startswith(head.strip()):
                        yield {"type": "lean_miss"}
                        return
                    text += head
                    yield {"type": "text", "delta": head}
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("lean model %s failed; asking again with Claude", self._lean_model)
                yield {"type": "lean_miss"}
                return
            text = text.strip()
            if not text:
                yield {"type": "lean_miss"}
                return
            pending.append(("assistant", [{"type": "text", "text": text}], text))
            await flush()
            yield {"type": "done", "reply": Reply(text=text, escalated=False, tools_used=[])}
            return

        retried_without_thinking = no_thinking = False
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                try:
                    params = self._params(ctx, system, tools, messages)
                    if no_thinking:
                        params["thinking"] = {"type": "disabled"} if "haiku" in params["model"] else {"type": "between_tools"}
                    async with self._client.messages.stream(**params) as stream:
                        head = "" if lean else None
                        async for delta in stream.text_stream:
                            if head is not None:
                                # Held until it cannot be the marker any more.
                                head += delta
                                start = head.lstrip()
                                if start.startswith(LEAN_ESCAPE):
                                    logger.info("lean miss for %r", user_text[:80])
                                    yield {"type": "lean_miss"}
                                    return
                                if LEAN_ESCAPE.startswith(start):
                                    continue
                                delta, head = head, None
                            yield {"type": "text", "delta": delta}
                        if head:
                            if head.strip().startswith(LEAN_ESCAPE[: len(head.strip())]) and head.strip():
                                yield {"type": "lean_miss"}
                                return
                            yield {"type": "text", "delta": head}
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
                    if lean and not text:
                        # Nothing said (thinking ran out the tokens, or it
                        # had nothing without a tool): ask again with them.
                        logger.warning("lean turn produced no text (stop=%s)", response.stop_reason)
                        yield {"type": "lean_miss"}
                        return
                    if not text and not retried_without_thinking:
                        # Thinking only, no words: once more without thinking
                        # rather than an apology on the line.
                        logger.warning("turn produced no text (stop=%s); again without thinking", response.stop_reason)
                        retried_without_thinking = True
                        no_thinking = True
                        continue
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
                        if block.name in (BOOK, CANCEL):
                            self._free_slots.pop(ctx.business_id, None)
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

                # On our own voice line a booking that went through is confirmed
                # from the tool's own result, without a second model round: that
                # round took ~2s while the caller waited after "notez
                # programarea" (12 Oct, text probe: 5.3s to the confirmation).
                if self._lean_model and len(tool_blocks) == 1 and tool_blocks[0].name == BOOK:
                    said = _confirmation(dict(tool_blocks[0].input), seen.get(f"{BOOK}:{sorted(dict(tool_blocks[0].input).items())}"), kb)
                    if said:
                        pending.append(("assistant", [{"type": "text", "text": said}], said))
                        await flush()
                        yield {"type": "text", "delta": said}
                        yield {"type": "done", "reply": Reply(text=said, escalated=dispatcher.escalated, tools_used=tools_used)}
                        return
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

    async def warm(self, business_id: str, channel: Channel, lean: bool = False) -> None:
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
            system, tools = build_system_prompt(kb, channel), build_tools(kb)
            if lean:
                free = await self._lean_free_slots(ctx, kb, max_age=LEAN_SLOTS_TTL / 4)
                if self._lean_model:
                    # Another model answers lean turns: keep its connection open
                    # (the first turn of a call waited ~1.9s, the next ~0.8s).
                    await self._warm_lean_llm(system)
                    return
                system, tools = [*system, lean_rule(free)], []
            params = self._params(ctx, system, tools, [{"role": "user", "content": "."}])
            params["max_tokens"] = 0
            await self._client.messages.create(**params)
        except Exception:
            logger.warning("warm-up failed for %s", business_id, exc_info=True)

    async def _lean_booked(self, ctx: ChannelContext, kb) -> str | None:
        """The caller's appointments ahead, as lines; None if none or unknown."""
        if not ctx.contact_phone:
            return None
        try:
            rows, name = await asyncio.gather(
                self._deps.contacts.upcoming(ctx.business_id, ctx.contact_phone),
                self._deps.contacts.name_for(ctx.business_id, ctx.contact_phone),
            )
        except Exception:
            logger.warning("could not read the caller's appointments", exc_info=True)
            return None
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(kb.timezone)
        lines = []
        for r in rows:
            when = r["starts_at"].astimezone(tz)
            weekday = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"][when.weekday()]
            lines.append(
                f"- {weekday} {when.day} {_MONTHS_RO[when.month - 1]}, {when:%H:%M}"
                + (f", {r['service_name']}" if r["service_name"] else "")
                + (f", cu {r['staff_name']}" if r["staff_name"] else "")
                + (f", pe numele {r['contact_name']}" if r["contact_name"] else "")
            )
        known = (
            f"CALLER:{name}" if name else ""
        )
        return "\n".join(([known] if known else []) + lines) or None

    async def _lean_rename(self, ctx, line: str, pending, flush):
        """The caller corrected the name on their booking: the contact is renamed, nothing rebooked."""
        try:
            start, end = line.index("{"), line.rindex("}") + 1
            name = (json.loads(line[start:end]).get("customer_name") or "").strip()
            assert name and ctx.contact_phone
        except (ValueError, AssertionError):
            yield {"type": "lean_miss"}
            return
        await self._deps.contacts.ensure(ctx, name, ctx.contact_phone)
        said = f"Am corectat, programarea este acum pe numele {name}. Mai aveți alte întrebări?"
        pending.append(("assistant", [{"type": "text", "text": said}], said))
        await flush()
        yield {"type": "text", "delta": said}
        yield {"type": "done", "reply": Reply(text=said, escalated=False, tools_used=[])}

    async def _warm_lean_llm(self, system: list[dict] | None = None) -> None:
        if self._lean_model.startswith("anthropic/"):
            if system:
                # The lean request has no tools, so the main path's warm-up
                # (with tools) fills another cache: prefill this one too.
                await self._client.messages.create(
                    model=self._lean_model[len("anthropic/"):],
                    max_tokens=0,
                    thinking=_lean_thinking(self._lean_model),
                    system=_cached_tail([*system, phone_conversation_rules()]),
                    messages=[{"role": "user", "content": "."}],
                )
            return
        from livekit.agents import llm as lk_llm
        from livekit.agents.inference import LLM as InferenceLLM

        if self._lean_llm is None:
            self._lean_llm = InferenceLLM(model=self._lean_model)
        now = asyncio.get_running_loop().time()
        if now - getattr(self, "_lean_warmed_at", -1e9) < 20:
            return
        self._lean_warmed_at = now
        chat = lk_llm.ChatContext()
        chat.add_message(role="user", content="Răspunde doar: da")
        try:
            async with self._lean_llm.chat(chat_ctx=chat) as stream:
                async for _ in stream:
                    break
        except Exception:
            logger.debug("lean warm-up failed", exc_info=True)

    async def _lean_book(self, ctx, kb, dispatcher, line: str, pending, flush, tools_used):
        """Book what the lean model wrote after LEAN_BOOK, through the same tool.

        12 Oct, text probe: the name given, Claude took 5.6s to the
        confirmation (it checked the diary again, then booked). The fast
        model writes the booking; `book_appointment` checks the time and
        writes it; she confirms from its result. Anything off goes back to
        Claude with the tools (`lean_miss`).
        """
        try:
            start, end = line.index("{"), line.rindex("}") + 1
            args = json.loads(line[start:end])
            assert args.get("starts_at") and args.get("customer_name")
        except (ValueError, AssertionError):
            logger.warning("lean booking line unreadable: %r", line[:200])
            yield {"type": "lean_miss"}
            return
        args = {k: v for k, v in args.items() if k in ("starts_at", "service", "staff", "customer_name") and v}
        tools_used.append(BOOK)
        yield {"type": "tool", "name": BOOK}
        payload = await dispatcher.dispatch(BOOK, args)
        said = _confirmation(args, payload, kb)
        if not said:
            logger.info("lean booking not made (%s); asking Claude", payload[:200] if isinstance(payload, str) else payload)
            yield {"type": "lean_miss"}
            return
        self._free_slots.pop(ctx.business_id, None)
        pending.append(("assistant", [{"type": "text", "text": said}], said))
        await flush()
        yield {"type": "text", "delta": said}
        yield {"type": "done", "reply": Reply(text=said, escalated=False, tools_used=list(tools_used))}

    async def _lean_free_slots(self, ctx: ChannelContext, kb, max_age: float = LEAN_SLOTS_TTL) -> str | None:
        """The next free times, as lines the model can read; None if unknown."""
        loop = asyncio.get_running_loop()
        hit = self._free_slots.get(ctx.business_id)
        if hit and loop.time() - hit[0] < max_age:
            return hit[1]
        try:
            dispatcher = ToolDispatcher(
                ctx=ctx,
                kb=kb,
                booking=self._deps.booking,
                search=self._deps.retrieval.search,
                ensure_contact=lambda name, phone: self._deps.contacts.ensure(ctx, name, phone),
            )
            data = json.loads(await dispatcher.dispatch(FIND_SLOTS, {}))
            text = _render_free(data) if data.get("status") == "ok" else None
        except Exception:
            logger.warning("could not read free slots for %s", ctx.business_id, exc_info=True)
            text = None
        self._free_slots[ctx.business_id] = (loop.time(), text)
        return text

    def _params(self, ctx: ChannelContext, system, tools, messages) -> dict[str, Any]:
        if not tools:
            model = settings.model_for(ctx.channel)
            return dict(
                model=model,
                max_tokens=_MAX_TOKENS.get(ctx.channel, 700),
                # A lean turn reads its answer off the prompt. With the free
                # times in it, adaptive thinking spent all 300 tokens thinking
                # and said nothing, twice out of three (12 Oct).
                thinking={"type": "disabled"} if "haiku" in model else {"type": "adaptive"},
                output_config={"effort": settings.effort_for(ctx.channel)},
                system=system,
                messages=messages,
            )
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


async def _lean_stream(model, system: list[dict], messages: list[dict[str, Any]]) -> AsyncIterator[str]:
    """A lean turn's text from a LiveKit Inference model, history as plain text.

    Imported here, lazily: only the voice line's process has livekit-agents.
    Tool blocks are left out of the history; their outcome is in the text
    of the turns that followed them.
    """
    from livekit.agents import llm as lk_llm

    chat = lk_llm.ChatContext()
    chat.add_message(role="system", content="\n\n".join(b["text"] for b in system))
    for m in messages:
        content = m["content"]
        if isinstance(content, list):
            content = "\n".join(
                (b.get("text") if isinstance(b, dict) else getattr(b, "text", None)) or ""
                for b in content
                if (b.get("type") if isinstance(b, dict) else getattr(b, "type", None)) == "text"
            )
        if content and content.strip():
            chat.add_message(role=m["role"], content=content)
    async with model.chat(chat_ctx=chat) as stream:
        async for chunk in stream:
            if chunk.delta and chunk.delta.content:
                yield chunk.delta.content


def _plain_history(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The conversation as alternating user/assistant text, tool blocks left out."""
    out: list[dict[str, str]] = []
    for m in messages:
        content = m["content"]
        if isinstance(content, list):
            content = "\n".join(
                (b.get("text") if isinstance(b, dict) else getattr(b, "text", None)) or ""
                for b in content
                if (b.get("type") if isinstance(b, dict) else getattr(b, "type", None)) == "text"
            )
        if not (content and content.strip()):
            continue
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n" + content
        else:
            out.append({"role": m["role"], "content": content})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _lean_thinking(model: str) -> dict:
    return {"type": "disabled"} if "haiku" in model else {"type": "between_tools"}


def _cached_tail(system: list[dict]) -> list[dict]:
    """The system blocks with a cache breakpoint on the last one."""
    return [*system[:-1], {**system[-1], "cache_control": {"type": "ephemeral"}}]


async def _lean_stream_claude(client, model: str, system: list[dict], messages: list[dict[str, Any]]) -> AsyncIterator[str]:
    """A lean turn from Claude: no tools, no thinking, the history as plain text."""
    async with client.messages.stream(
        model=model,
        max_tokens=400,
        thinking=_lean_thinking(model),
        # The free times and the caller's bookings stay the same through a
        # call: from the second turn on the whole prompt is read from cache.
        system=_cached_tail(system),
        messages=_plain_history(messages),
    ) as stream:
        async for delta in stream.text_stream:
            yield delta
        usage = (await stream.get_final_message()).usage
        logger.info("lean claude: cache read %s, written %s, uncached %s", usage.cache_read_input_tokens, usage.cache_creation_input_tokens, usage.input_tokens)


_MONTHS_RO = ["ianuarie", "februarie", "martie", "aprilie", "mai", "iunie", "iulie", "august", "septembrie", "octombrie", "noiembrie", "decembrie"]


def _render_free(data: dict[str, Any]) -> str | None:
    """Free times per day and per colleague: "marți 13 octombrie: Dr. Ionescu 09:00–10:30, 13:00–17:00".

    One line per day with every colleague's ranges together: in the flat
    form gpt-5.4-mini offered Dr. Marin at 13:00, a range that was Dr.
    Ionescu's (12 Oct).
    """
    lines = []
    for day in data.get("days") or []:
        per_staff: dict[str, list[str]] = {}
        for r in day.get("free") or []:
            span = r["from"] if r["from"] == r["until"] else f"{r['from']}–{r['until']}"
            per_staff.setdefault(r.get("staff") or "oricine", []).append(span)
        if per_staff:
            y, m, d = (int(x) for x in day["date"].split("-"))
            who = "; ".join(f"{staff}: {', '.join(spans)}" for staff, spans in per_staff.items())
            lines.append(f"- {day['weekday']} {d} {_MONTHS_RO[m - 1]}: {who}")
    return "\n".join(lines) or None


def _confirmation(args: dict[str, Any], payload: str | None, kb) -> str | None:
    """What she says once a booking went through, from the tool's own result."""
    try:
        data = json.loads(payload or "{}")
    except ValueError:
        return None
    if data.get("status") != "ok" or not data.get("starts_at"):
        return None
    from datetime import datetime
    from zoneinfo import ZoneInfo

    when = datetime.fromisoformat(data["starts_at"]).astimezone(ZoneInfo(kb.timezone))
    weekday = ["luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică"][when.weekday()]
    service = (args.get("service") or "").strip()
    staff = data.get("staff_name")
    name = (args.get("customer_name") or "").strip()
    parts = [f"Gata, v-am programat{(' la ' + service.lower()) if service else ''} {weekday}, {when.day} {_MONTHS_RO[when.month - 1]}, la {when:%H:%M}"]
    if staff:
        parts.append(f"cu {staff}")
    if name:
        parts.append(f"pe numele {name}")
    return ", ".join(parts) + ". Mai aveți alte întrebări?"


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
