"""The demo phone line: one number, a keypad menu, a receptionist per trade.

A prospect calls, hears what Receptio is, presses a key for their trade and
from then on talks to a receptionist of a fictional business in that trade,
exactly as their own customers would. Each key opens a fresh sandbox copied
from a template (`app/playground/sandbox.create`), so every caller books into
an empty diary that deletes itself after 24 hours, and nothing they say
reaches a real business.

Vapi sends a key press as a user message, "User's Keypad Entry: 3". The line
keeps no state of its own that matters: which trade a call is in is read back
from the messages Vapi re-sends on every turn (the last choice wins), and the
sandbox behind each (call, key) is only a cache, recreated after a restart.

This lives in `app/voice` for the same reason `assistant.py` does: it holds
text the caller hears, which the channel-isolation test keeps out of channels.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

from app import db
from app.models.conversation import Channel, ChannelContext
from app.playground import sandbox

logger = logging.getLogger(__name__)

HUB_SLUG = "receptio-demo-line"


@dataclass(frozen=True)
class Trade:
    template: str
    #: What the menu says, after "tasta ...".
    label: str
    #: Words that name the trade when the caller says it instead of pressing.
    words: tuple[str, ...]
    #: What the caller is invited to try.
    try_this: str = "face o programare sau întreba de prețuri și program"


#: Key → trade. Order is the menu's order, 1 to 9 then 0.
TRADES: dict[str, Trade] = {
    "1": Trade("template-clinica", "clinici dentare și cabinete medicale",
               ("stomatolog", "dentist", "dentar", "dinți", "medical", "medic", "clinic")),
    "2": Trade("template-restaurant", "restaurante și magazine",
               ("restaurant", "cafenea", "bistro", "magazin", "mâncare", "mancare"),
               "rezerva o masă sau întreba de meniu și program"),
    "3": Trade("template-salon", "saloane și frizerii",
               ("salon", "frizer", "coafur", "barber", "manichiur", "cosmetic", "înfrumuseț", "infrumuset")),
    "4": Trade("template-service", "service auto",
               ("service", "auto", "mașin", "masin", "itp", "vulcaniz")),
    "5": Trade("template-veterinar", "clinici veterinare",
               ("veterinar", "animal", "câine", "caine", "pisic")),
    "6": Trade("template-fitness", "săli de fitness",
               ("fitness", "sală", "sala", "yoga", "pilates", "antrenor", "sport")),
    "7": Trade("template-hotel", "hoteluri și pensiuni",
               ("hotel", "pensiun", "cazare", "cameră", "camera"),
               "rezerva o cameră sau întreba de prețuri"),
    "8": Trade("template-imobiliare", "imobiliare",
               ("imobiliar", "apartament", "vizionare", "chirie", "casă"),
               "cere o vizionare sau întreba de oferte"),
    "9": Trade("template-birou", "avocați și contabili",
               ("avocat", "contabil", "notar", "juridic", "birou", "consultanță", "consultanta")),
    "0": Trade("template-receptio", "", ("receptio", "cum funcționează", "cum functioneaza", "despre voi")),
}

#: Trades whose words overlap another's are tried first ("clinică veterinară"
#: is not a dental clinic, "cabinet de avocatură" is not a medical one).
_WORD_ORDER = ("5", "9", "0", "1", "2", "3", "4", "6", "7", "8")

_DIGIT_WORDS = {
    "zero": "0", "unu": "1", "unul": "1", "una": "1", "doi": "2", "două": "2", "doua": "2",
    "trei": "3", "patru": "4", "cinci": "5", "șase": "6", "sase": "6", "șapte": "7",
    "sapte": "7", "opt": "8", "nouă": "9", "noua": "9",
}
_SPOKEN_KEY = {"0": "zero", "1": "unu", "2": "doi", "3": "trei", "4": "patru", "5": "cinci",
               "6": "șase", "7": "șapte", "8": "opt", "9": "nouă"}

_KEYPAD = re.compile(r"keypad entry:?\s*([0-9*#]+)", re.IGNORECASE)
_MENU_WORDS = ("meniu", "meniul", "alt domeniu", "altă tastă", "alta tasta", "alte domenii")


def menu_text() -> str:
    first, *rest = "123456789"
    parts = [f"Pentru {TRADES[first].label}, apăsați {_SPOKEN_KEY[first]}."]
    parts += [f"{TRADES[k].label.capitalize()}, {_SPOKEN_KEY[k]}." for k in rest]
    parts.append("Și ca să aflați cum funcționează Receptio, zero.")
    return " ".join(parts)


#: After the legal announcement, before the menu. Short: the menu that
#: follows is ten options long, and a caller can press at any time.
PITCH = (
    "Bună ziua! Sunt Receptio, recepționera virtuală care răspunde la telefon "
    "pentru afacerea dumneavoastră, zi și noapte, și face programări direct în agendă. "
    "Alegeți domeniul și vorbiți cu mine ca un client. Puteți apăsa oricând."
)

REPROMPT = (
    "Nu am prins alegerea. Apăsați o tastă de la zero la nouă, sau spuneți domeniul, "
    "de exemplu restaurant sau frizerie."
)

#: The last thing a prospect hears. Ends on "La revedere" so Vapi's
#: `endCallPhrases` still closes the call.
GOODBYES = (
    "Vă mulțumim că ați testat Receptio! Așa ar răspunde clienților dumneavoastră, la orice oră. La revedere!",
    "Mulțumim pentru apel! Exact așa ar vorbi Receptio cu clienții dumneavoastră, zi și noapte. La revedere!",
)


def keypad_key(text: str) -> str | None:
    """The key pressed in this message, if it is a keypad entry."""
    m = _KEYPAD.search(text or "")
    if not m:
        return None
    digits = [c for c in m.group(1) if c.isdigit()]
    return digits[-1] if digits else None


def spoken_key(text: str) -> str | None:
    """A trade named aloud: "tasta trei", "doi", "restaurant". Only from the menu."""
    t = " " + " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split()) + " "
    words = t.split()
    for w in words:
        if w.isdigit() and len(w) == 1:
            return w
    # A number word counts on its own or after "tasta"; inside a sentence
    # ("am două întrebări") it is not a choice.
    if len(words) <= 3 or "tasta" in words:
        for w in words:
            if w in _DIGIT_WORDS:
                return _DIGIT_WORDS[w]
    for key in _WORD_ORDER:
        if any(word in t for word in TRADES[key].words):
            return key
    return None


def wants_menu(text: str) -> bool:
    t = (text or "").lower()
    return any(w in t for w in _MENU_WORDS)


@dataclass(frozen=True)
class Route:
    #: "intro": this turn chose a trade; "menu": asked for the menu again;
    #: "reprompt": nothing chosen yet and nothing recognised; "chat": talk to
    #: the receptionist of `key`.
    kind: str
    key: str | None = None


def _user_texts(messages: list[dict[str, Any]]) -> list[str]:
    out = []
    for m in messages:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        out.append((content or "").strip())
    return out


def route(messages: list[dict[str, Any]]) -> Route:
    """Where this turn goes, read from the whole call so far.

    A key press always wins, at any point. A trade said aloud counts only
    while no trade is chosen: inside a conversation, "două persoane" or "o
    cameră" are the caller's words to the receptionist, not a menu choice.
    """
    key: str | None = None
    last = Route("reprompt")
    for text in _user_texts(messages):
        pressed = keypad_key(text)
        if pressed is not None:
            key, last = pressed, Route("intro", pressed)
        elif wants_menu(text):
            key, last = None, Route("menu")
        elif key is None:
            said = spoken_key(text)
            if said is not None:
                key, last = said, Route("intro", said)
            else:
                last = Route("reprompt")
        else:
            last = Route("chat", key)
    return last


# ------------------------------------------------------------------ data --

_hub_id: str | None = None
_templates: dict[str, dict] = {}


async def hub_id() -> str | None:
    """The business the demo number is bound to. Looked up once."""
    global _hub_id
    if _hub_id is None:
        try:
            value = await db.fetchval("select id from businesses where slug = $1", HUB_SLUG)
        except Exception:
            # Not cached: asked again on the next turn.
            logger.warning("demo line: hub lookup failed", exc_info=True)
            return None
        if value is None:
            return None
        _hub_id = str(value)
    return _hub_id


async def is_hub(business_id: str) -> bool:
    return business_id == await hub_id()


async def _template(slug: str) -> dict:
    if slug not in _templates:
        row = await db.fetchrow(
            """
            select b.name, p.greeting from businesses b
            left join kb_profile p on p.business_id = b.id
            where b.slug = $1 and b.is_template
            """,
            slug,
        )
        _templates[slug] = dict(row) if row else {"name": slug, "greeting": None}
    return _templates[slug]


async def intro(key: str) -> str:
    """What the caller hears the moment they choose a trade.

    Short sentences, no colon, no second greeting. The first version said
    "Vorbiți cu mine ca un client: cereți o programare..." and then the
    business's own greeting; on the first real call it came out as "Vorbim.
    Cu mine ca un client. Ce. O programare", and the salon's greeting spoke
    to the caller as "tu" right after "dumneavoastră".
    """
    trade = TRADES[key]
    if key == "0":
        return "Sigur. Ce ați vrea să aflați despre Receptio?"
    t = await _template(trade.template)
    return (
        f"Gata! Acum vorbiți cu recepția de la {t['name']}. "
        f"Puteți {trade.try_this}, ca un client adevărat. Cu ce vă pot ajuta?"
    )


#: (call id, key) → the task that creates that call's sandbox for that key
#: and writes the intro into its conversation. Trimmed like llm.py's caches.
_sandboxes: dict[tuple[str, str], asyncio.Task] = {}


async def _open(call_id: str, key: str, caller: str | None, greeting: str | None, store) -> str:
    row = await sandbox.create(TRADES[key].template, caller, None, automations=False)
    business_id = str(row["id"])
    if greeting and store is not None:
        # The receptionist's greeting was spoken by us, not by the model; in
        # its record, so the model does not greet a second time.
        ctx = ChannelContext(business_id=business_id, channel=Channel.VOICE,
                             conversation_key=call_id, contact_phone=caller)
        try:
            await store.append(ctx, role="assistant",
                                             content=[{"type": "text", "text": greeting}], text=greeting)
        except Exception:
            logger.exception("demo line: could not record the intro for %s", business_id)
    logger.info("demo line: call %s key %s -> sandbox %s", call_id, key, business_id)
    return business_id


def open_sandbox(call_id: str, key: str, caller: str | None, greeting: str | None = None, store=None) -> asyncio.Task:
    """Start creating this call's sandbox for `key`, once."""
    task = _sandboxes.get((call_id, key))
    if task is None or (task.done() and task.exception() is not None):
        if len(_sandboxes) > 2000:
            for k in list(_sandboxes)[:1000]:
                _sandboxes.pop(k, None)
        task = asyncio.create_task(_open(call_id, key, caller, greeting, store))
        _sandboxes[(call_id, key)] = task
    return task


async def sandbox_for(call_id: str, key: str, caller: str | None) -> str:
    """The sandbox this call talks to for `key`, created if it is not there."""
    return await open_sandbox(call_id, key, caller)


# ------------------------------------------------------------- assistant --

def _vocabulary(rows) -> list[str]:
    terms = ["Receptio", "tasta", "meniu", "stomatologie", "restaurant", "magazin", "salon",
             "frizerie", "service", "veterinar", "fitness", "yoga", "pensiune", "hotel",
             "imobiliare", "avocat", "contabil", "programare", "detartraj"]
    terms += [r["term"] for r in rows]
    seen, out = set(), []
    for t in terms:
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:50]


async def build_demo_assistant(business_id: str) -> dict:
    """The hub's assistant: the usual voice, a pitch, a menu, the keypad on."""
    from app.voice.assistant import ANNOUNCEMENT, build_assistant

    assistant = await build_assistant(business_id)
    slugs = [t.template for t in TRADES.values()]
    rows = await db.fetch(
        """
        select b.name as term from businesses b where b.slug = any($1::text[])
        union all
        select s.name from kb_staff s join businesses b on b.id = s.business_id
        where b.slug = any($1::text[]) and s.role not in ('masă', 'post de lucru', 'cameră')
        """,
        slugs,
    )
    assistant["name"] = "Receptio linia demo"
    assistant["firstMessage"] = f"{ANNOUNCEMENT} {PITCH} {menu_text()}"
    # A key pressed during the pitch or the menu must not wait for its end.
    assistant["firstMessageInterruptionsEnabled"] = True
    # One key is the whole answer: processed a second after it is pressed.
    assistant["keypadInputPlan"] = {"enabled": True, "timeoutSeconds": 1, "delimiters": ["#"]}
    transcriber = assistant["transcriber"]
    transcriber["customVocabulary"] = _vocabulary(rows)
    transcriber["contextGeneral"] = [
        {"key": "domain", "value": "linie de demonstrație pentru o recepționeră virtuală, programări"},
        {"key": "topic", "value": "alegerea unui domeniu (clinică, restaurant, salon, service auto, veterinar, fitness, hotel, imobiliare, avocat), apoi programări, prețuri, nume de persoane din România"},
    ]
    return assistant
