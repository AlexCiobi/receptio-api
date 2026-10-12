"""What a speech-to-speech model needs for a call: its instructions and its tools.

12 Oct, evening: with Claude in a transcriber -> model -> voice chain, his
calls on our own line still waited 3–4s for each answer (Claude's first
sentence alone 1.1–1.5s). The next attempt hands the whole turn to a model
that hears and speaks itself (Gemini Live), on the same LiveKit line. The
facts and the booking rules stay ours: the same system prompt the other
channels read, the same tools against the same database. It lives here, not
in the channel, because it reads the prompt and the tools, which the
channel-isolation test keeps out of channels.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.core.deps import Dependencies
from app.core.orchestrator import _render_free
from app.core.prompt import build_system_prompt
from app.core.tools import FIND_SLOTS, ToolDispatcher, build_tools
from app.models.conversation import Channel, ChannelContext
from app.voice.assistant import ANNOUNCEMENT, spoken_name

#: The voice channel's style asks for clock times in digits because, on the
#: other lines, our code says them. Here the model itself speaks, so that
#: rule is turned around; the rest of the style (short, one idea, no lists)
#: holds.
SPOKEN_RULES = """

### Vorbești tu, direct
Aici tu rostești răspunsul cu vocea ta; nu există un sistem care să citească textul după tine.
Ignoră regula despre orele scrise cu cifre: spune orele în cuvinte, cum se spun la telefon în
română: 9:00 = „nouă”, 14:30 = „paisprezece și jumătate”, 12:00 = „douăsprezece”, 18:00 =
„optsprezece”. Prețurile și numerele, tot în cuvinte. Vorbește natural și cald, în ritm normal,
ca o recepționeră; răspunde imediat și scurt, fără introduceri.
Înainte să cauți în agendă spune doar „O clipă, verific.” și apoi folosește unealta. La
programul clinicii, prețuri și adresă răspunzi direct, fără nicio formulă de așteptare.
Când clientul își ia rămas-bun, răspunde scurt și încheie cu „La revedere!”.
Regula despre salutul „deja rostit” nu se aplică la prima ta replică: prima ta replică, la
preluarea apelului, este salutul de deschidere de mai jos, spus exact. După el nu mai saluta."""


@dataclass
class RealtimeLine:
    instructions: str
    greeting: str
    #: Tool schemas in the OpenAI/JSON-schema shape LiveKit's raw tools take.
    tools: list[dict[str, Any]]
    #: Runs one tool and returns what the model reads back.
    run: Callable[[str, dict[str, Any]], Awaitable[str]]


def _raw_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Anthropic tool -> {name, description, parameters}, without what Gemini rejects."""
    params = copy.deepcopy(tool["input_schema"])

    def clean(node: Any) -> None:
        if isinstance(node, dict):
            node.pop("additionalProperties", None)
            node.pop("strict", None)
            for v in node.values():
                clean(v)
        elif isinstance(node, list):
            for v in node:
                clean(v)

    clean(params)
    return {"name": tool["name"], "description": tool["description"], "parameters": params}


async def realtime_line(deps: Dependencies, business_id: str, call_id: str, caller: str | None) -> RealtimeLine:
    kb = await deps.kb.get(business_id)
    system = build_system_prompt(kb, Channel.VOICE)
    greeting_text = kb.greeting or f"Bună ziua, ați sunat la {kb.name}. Cu ce vă pot ajuta?"
    ctx = ChannelContext(
        business_id=business_id,
        channel=Channel.VOICE,
        conversation_key=call_id,
        contact_phone=caller,
    )
    dispatcher = ToolDispatcher(
        ctx=ctx,
        kb=kb,
        booking=deps.booking,
        search=deps.retrieval.search,
        ensure_contact=lambda name, phone: deps.contacts.ensure(ctx, name, phone),
    )

    async def run(name: str, args: dict[str, Any]) -> str:
        payload = await dispatcher.dispatch(name, args)
        if dispatcher.escalated:
            try:
                await deps.conversations.mark_escalated(ctx)
            except Exception:  # noqa: BLE001 — the call goes on
                pass
        return payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    # The diary's next free times, read now: "aveți loc mâine?" is answered
    # from them with no tool round (that round took ~2s after "O clipă,
    # verific." on the simulated call). Booking still goes through the tool,
    # which checks the time again.
    free = None
    try:
        data = json.loads(await dispatcher.dispatch(FIND_SLOTS, {}))
        free = _render_free(data) if data.get("status") == "ok" else None
    except Exception:  # noqa: BLE001 — the call goes on without the list
        free = None
    diary = (
        "\n\n### Orele libere din agendă, citite la începutul apelului\n"
        "(pentru o consultație; ore de început din 30 în 30 de minute, între «de la» și «până la» inclusiv)\n"
        f"{free}\n"
        "Lista asta ESTE verificarea în agendă: când clientul întreabă de ore libere în zilele astea, "
        "răspunde direct din ea, fără unealtă și fără „o clipă”: propune una sau două ore potrivite, cu "
        "numele colegului. Unealta de disponibilitate o folosești doar pentru alt serviciu sau alte zile. "
        "Programarea propriu-zisă o faci întotdeauna cu unealta de programare."
        if free
        else ""
    )

    # "DentPlus" read as an English brand ("plas") on the Vapi line (10 Oct).
    said = spoken_name(kb.name)
    pronounce = "".join(f"\nNumele „{w}” se pronunță „{s}”, în română." for w, s in said.items())
    for written, spoken in said.items():
        greeting_text = greeting_text.replace(written, spoken)
    opening = f"\n\nSalutul de deschidere (prima ta replică, exact): „{ANNOUNCEMENT} {greeting_text}”"
    return RealtimeLine(
        instructions="\n\n".join(b["text"] for b in system) + SPOKEN_RULES + pronounce + diary + opening,
        greeting=f"{ANNOUNCEMENT} {greeting_text}",
        tools=[_raw_schema(t) for t in build_tools(kb)],
        run=run,
    )
