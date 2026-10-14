"""One question to the Analyst, answered as it happens.

The loop follows app/core/orchestrator.py (stream a round, run its tools,
send all results back in one message) but owns nothing of the receptionist's:
no knowledge base, no booking, no channel. Analysis wants the opposite of the
phone line's trade-offs: the strongest model, time to think, many queries in
parallel.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator

from anthropic import AsyncAnthropic

from app.analyst import store
from app.analyst.prompt import question_text, system_prompt
from app.analyst.tools import TOOLS, AnalystTools
from app.config import settings

logger = logging.getLogger(__name__)

#: Model rounds per question: a careful analysis runs 4-8 queries. The last
#: round has no tools and must answer: on 14 Oct a question about calls ran
#: 23 queries over 12 rounds, chasing an oddity in the data, and the owner got
#: nothing but "maximum steps".
MAX_ROUNDS = 14

_WRAP_UP = (
    "[Sistem: ai ajuns la limita de pași pentru această întrebare. Nu mai poți rula interogări. "
    "Scrie acum răspunsul final din ce ai aflat, în structura obișnuită, și spune ce a rămas neverificat.]"
)
#: Output per round, thinking included.
MAX_TOKENS = 32000
#: A refused request is re-run server-side on the model Anthropic recommends
#: for its category, inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

#: USD per million tokens, Claude Opus 5.5 (input, output, cache read, cache write).
_PRICE = {"input": 4.0, "output": 20.0, "cache_read": 0.20, "cache_write": 5.0}

_INTERRUPTED = "Analiza s-a întrerupt înainte de final. Încearcă din nou întrebarea; dacă se repetă, reformuleaz-o mai pe scurt."


class Analyst:
    def __init__(self, client: AsyncAnthropic | None = None) -> None:
        self._client = client or AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def ask(
        self, business: dict[str, Any], thread_id: str, question: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Yields `step`, `delta`, `table`, `proposals`, then `done` (or `error`)."""
        events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def emit(event: dict[str, Any]) -> None:
            await events.put(event)

        task = asyncio.create_task(self._run(business, thread_id, question, emit))
        task.add_done_callback(lambda _: events.put_nowait(None))
        try:
            while (event := await events.get()) is not None:
                yield event
            await task
        finally:
            if not task.done():
                # The browser went away. The turn finishes on its own so the
                # thread stays whole; nobody is listening to it any more.
                logger.info("analyst stream closed early (thread=%s)", thread_id)

    async def _run(self, business: dict[str, Any], thread_id: str, question: str, emit) -> None:
        system = system_prompt(business)
        user = {"role": "user", "content": [{"type": "text", "text": question_text(question, business["timezone"])}]}
        messages = [*await store.history(thread_id), user]
        # Written together at the end, in order; a turn that breaks off writes
        # only up to its last complete tool round, plus a line saying so.
        pending: list[dict[str, Any]] = [{"role": "user", "content": user["content"], "text": question}]
        ui: list[dict[str, Any]] = []
        answer: list[str] = []
        usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "rounds": 0}

        async def collect(event: dict[str, Any]) -> None:
            if event["type"] in ("table", "proposals"):
                ui.append(event["item"])
            await emit(event)

        tools = AnalystTools(business, thread_id, collect)

        try:
            for round_no in range(MAX_ROUNDS):
                last = round_no == MAX_ROUNDS - 1
                if last and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
                    # Appended after the tool results, never edited in later:
                    # the history stays append-only.
                    messages[-1] = {**messages[-1], "content": [*messages[-1]["content"], {"type": "text", "text": _WRAP_UP}]}
                    if pending and pending[-1]["role"] == "user":
                        pending[-1] = {**pending[-1], "content": messages[-1]["content"]}
                async with self._client.beta.messages.stream(
                    model=settings.analyst_model,
                    max_tokens=MAX_TOKENS,
                    thinking={"type": "adaptive"},
                    output_config={"effort": settings.analyst_effort},
                    system=system,
                    tools=TOOLS,
                    **({"tool_choice": {"type": "none"}} if last else {}),
                    messages=messages,
                    # The history grows by a tool round each time: cache it up
                    # to the last message, so round five does not pay again
                    # for rounds one to four.
                    cache_control={"type": "ephemeral"},
                    betas=[FALLBACK_BETA],
                    fallbacks="default",
                ) as stream:
                    async for event in stream:
                        if event.type == "text" and event.text:
                            answer.append(event.text)
                            await emit({"type": "delta", "text": event.text})
                    response = await stream.get_final_message()
                _add_usage(usage, response)

                tool_blocks = [b for b in response.content if b.type == "tool_use"]
                if response.stop_reason == "refusal":
                    note = "\n\nNu pot continua cu această cerere."
                    answer.append(note)
                    await emit({"type": "delta", "text": note})
                    # A refusal can stop mid-tool-call; only the words are kept,
                    # so the next question does not inherit a call with no result.
                    pending.append(_final([{"type": "text", "text": "".join(answer).strip()}], answer, ui, usage))
                    break
                if response.stop_reason == "tool_use" and tool_blocks:
                    messages.append({"role": "assistant", "content": response.content})
                    results = await asyncio.gather(*(tools.run(b.name, dict(b.input)) for b in tool_blocks))
                    tool_results = [
                        {"type": "tool_result", "tool_use_id": b.id, "content": text, **({"is_error": True} if err else {})}
                        for b, (text, err) in zip(tool_blocks, results)
                    ]
                    messages.append({"role": "user", "content": tool_results})
                    pending.append({"role": "assistant", "content": response.content})
                    pending.append({"role": "user", "content": tool_results})
                    continue
                if response.stop_reason == "max_tokens" and tool_blocks:
                    # A tool input cut off by the ceiling parses as a valid
                    # partial object; running it would run half a query.
                    messages.append({"role": "assistant", "content": response.content})
                    tool_results = [
                        {"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                         "content": "Răspunsul a atins limita de lungime înainte să se termine apelul. Fă pași mai mici."}
                        for b in tool_blocks
                    ]
                    messages.append({"role": "user", "content": tool_results})
                    pending.append({"role": "assistant", "content": response.content})
                    pending.append({"role": "user", "content": tool_results})
                    continue
                pending.append(_final(response.content, answer, ui, usage))
                break
            else:
                note = "\n\nAm ajuns la numărul maxim de pași pentru o întrebare. Ce am aflat până acum e mai sus; întreabă mai departe ca să continui."
                answer.append(note)
                await emit({"type": "delta", "text": note})
                pending.append(_final([{"type": "text", "text": note}], answer, ui, usage))
        except Exception:
            logger.exception("analyst turn failed (business=%s thread=%s)", business["id"], thread_id)
            await emit({"type": "error", "text": _INTERRUPTED})
            pending = _complete_rounds(pending)
            pending.append(_final([{"type": "text", "text": _INTERRUPTED}], [_INTERRUPTED], ui, usage))

        ids = await store.append_many(thread_id, business["id"], pending)
        usage["usd"] = round(_cost(usage), 4)
        logger.info("analyst turn business=%s thread=%s usage=%s", business["id"], thread_id, usage)
        await emit({"type": "done", "message_id": ids[-1], "usage": usage})


def _final(content: Any, answer: list[str], ui: list[dict[str, Any]], usage: dict[str, Any]) -> dict[str, Any]:
    text = "".join(answer).strip()
    usage["usd"] = round(_cost(usage), 4)
    return {"role": "assistant", "content": content, "text": text or "(fără răspuns)", "ui": ui, "usage": dict(usage)}


def _complete_rounds(pending: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The turn's messages up to its last tool result: the history must alternate
    and every tool call must have its result, or the next question fails."""
    keep = list(pending)
    while keep and keep[-1]["role"] == "assistant":
        keep.pop()
    return keep


def _add_usage(total: dict[str, Any], response: Any) -> None:
    u = getattr(response, "usage", None)
    total["rounds"] += 1
    if u is None:
        return
    total["input"] += getattr(u, "input_tokens", 0) or 0
    total["output"] += getattr(u, "output_tokens", 0) or 0
    total["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
    total["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0


def _cost(u: dict[str, Any]) -> float:
    return sum(u[k] * _PRICE[k] for k in _PRICE) / 1_000_000
