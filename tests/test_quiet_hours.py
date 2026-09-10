"""A reminder must not arrive in the middle of the night.

The outbox runs a handler on the next pass of the worker, not at the instant an
event falls due. On a host that sleeps when idle — which is what the free plan
does — that pass can be hours late and land at 02:00, woken by a stranger typing
into the website widget. Lateness is deferred to the morning instead.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.events.handlers.automations import _next_sending_time

TZ = "Europe/Bucharest"
ZONE = ZoneInfo(TZ)


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 9, 15, hour, minute, tzinfo=ZONE)


def test_daytime_sends_immediately() -> None:
    assert _next_sending_time(_at(10, 30), TZ) is None
    assert _next_sending_time(_at(8, 0), TZ) is None
    assert _next_sending_time(_at(21, 0), TZ) is None


def test_after_the_evening_cutoff_waits_for_tomorrow_morning() -> None:
    later = _next_sending_time(_at(23, 40), TZ)

    assert later is not None
    local = later.astimezone(ZONE)
    assert (local.hour, local.minute) == (8, 0)
    assert local.date() == _at(23, 40).date() + timedelta(days=1)


def test_before_dawn_waits_for_this_morning() -> None:
    """02:00 is not tomorrow's problem — it is this morning's."""
    later = _next_sending_time(_at(2, 15), TZ)

    assert later is not None
    local = later.astimezone(ZONE)
    assert (local.hour, local.minute) == (8, 0)
    assert local.date() == _at(2, 15).date()


def test_the_window_follows_the_business_timezone() -> None:
    """09:00 in Bucharest is 07:00 in London, which is still too early there."""
    nine_in_bucharest = _at(9, 0)

    assert _next_sending_time(nine_in_bucharest, TZ) is None
    assert _next_sending_time(nine_in_bucharest, "Europe/London") is not None
