"""Every number the receptionist says, in Romanian words, before the voice gets it.

14 Oct, his call: GPT-4.1 wrote some numbers out itself and got them wrong
("doisprezece", "optsprezece trei zeci"), left others as digits ("16
octombrie", "350 lei") for Cartesia to read as it pleased, and he heard her
stumble over them. The model now writes every number in digits and this
module says them, the same way every time.
"""

from __future__ import annotations

import re

from app.channels.voice.llm import speak_numbers

_UNITS_M = ["zero", "unu", "doi", "trei", "patru", "cinci", "șase", "șapte", "opt", "nouă"]
_UNITS_F = ["zero", "una", "două", "trei", "patru", "cinci", "șase", "șapte", "opt", "nouă"]
_TEENS_M = ["zece", "unsprezece", "doisprezece", "treisprezece", "paisprezece", "cincisprezece",
            "șaisprezece", "șaptesprezece", "optsprezece", "nouăsprezece"]
_TENS = {2: "douăzeci", 3: "treizeci", 4: "patruzeci", 5: "cincizeci", 6: "șaizeci", 7: "șaptezeci",
         8: "optzeci", 9: "nouăzeci"}
_MONTHS = ("ianuarie|februarie|martie|aprilie|mai|iunie|iulie|august|septembrie|octombrie|noiembrie|decembrie")


def words(n: int, feminine: bool = False) -> str:
    """0-999999 in words, as said before a noun: "un", "o", "două", "doisprezece"."""
    if n < 0:
        return "minus " + words(-n, feminine)
    if n == 1:
        return "o" if feminine else "un"
    if n == 2:
        return "două" if feminine else "doi"
    if n < 10:
        return _UNITS_M[n]
    if n < 20:
        return "douăsprezece" if (n == 12 and feminine) else _TEENS_M[n - 10]
    if n < 100:
        tens, units = divmod(n, 10)
        if not units:
            return _TENS[tens]
        unit = _UNITS_F[units] if feminine else ("unu" if units == 1 else _UNITS_M[units])
        return f"{_TENS[tens]} și {unit}"
    if n < 1000:
        hundreds, rest = divmod(n, 100)
        head = "o sută" if hundreds == 1 else f"{'două' if hundreds == 2 else _UNITS_M[hundreds]} sute"
        return head + (f" {_tail(rest, feminine)}" if rest else "")
    thousands, rest = divmod(n, 1000)
    if thousands == 1:
        head = "o mie"
    else:
        head = f"{words(thousands, True)}{' de' if _needs_de(thousands) else ''} mii"
    return head + (f" {_tail(rest, feminine)}" if rest else "")


def _tail(rest: int, feminine: bool) -> str:
    """After hundreds or thousands, 1 is "unu"/"una": "o sută unu lei"."""
    return ("una" if feminine else "unu") if rest == 1 else words(rest, feminine)


def _needs_de(n: int) -> bool:
    """"douăzeci de lei", but "nouăsprezece lei", "o sută cinci lei"."""
    last = n % 100
    return n >= 20 and not (1 <= last <= 19)


def _amount(n: int, noun: str, feminine: bool) -> str:
    return f"{words(n, feminine)}{' de' if _needs_de(n) else ''} {noun}"


_PRICE = re.compile(r"\b(\d{1,6})(?:[.,]00)?\s*(?:de\s+)?(lei|RON|ron)\b")
_MINUTES = re.compile(r"\b(\d{1,3})\s*(?:de\s+)?(minute|min\.?)(?!\w)")
_HOURS_DURATION = re.compile(r"\b(\d{1,2})\s*(?:de\s+)?(ore)\b")
_DATE = re.compile(rf"\b(\d{{1,2}})\s+({_MONTHS})\b")
_LEFT = re.compile(r"(?<![\w:.,])(\d{1,6})(?![\w:.,]\d)")


def _date(m: re.Match) -> str:
    day = int(m.group(1))
    said = "întâi" if day == 1 else ("doi" if day == 2 else words(day))
    return f"{said} {m.group(2)}"


def say_numbers(text: str) -> str:
    """The text with every number in words: hours, prices, durations, dates, the rest."""
    text = speak_numbers(text)
    text = _PRICE.sub(lambda m: _amount(int(m.group(1)), "lei", False), text)
    text = _MINUTES.sub(lambda m: _amount(int(m.group(1)), "minute", True), text)
    text = _HOURS_DURATION.sub(lambda m: _amount(int(m.group(1)), "ore", True), text)
    text = _DATE.sub(_date, text)
    return _LEFT.sub(lambda m: words(int(m.group(1))), text)
