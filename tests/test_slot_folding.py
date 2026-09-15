"""Availability is told as ranges per day, not as the first eight slots.

A caller asked for the evening and was told only the morning was free. The
tool had returned eight half-hour starts from 09:00 — 09:00 to 12:30 — and the
model took the list for the whole day.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.booking.base import Slot
from app.core.tools import _fold_slots

TZ = ZoneInfo("Europe/Bucharest")


def _slots(day: datetime, hours: list[tuple[int, int]], staff="Dr. Ionescu"):
    out = []
    for h0, h1 in hours:
        t = day.replace(hour=h0, minute=0)
        while t.hour < h1:
            out.append(Slot(starts_at=t, ends_at=t + timedelta(minutes=30), staff_id="s", staff_name=staff))
            t += timedelta(minutes=30)
    return out


def test_a_full_day_is_one_range() -> None:
    day = datetime(2026, 9, 16, tzinfo=TZ)
    folded = _fold_slots(_slots(day, [(9, 19)]), TZ)
    assert folded["days"] == [
        {"date": "2026-09-16", "weekday": "miercuri", "free": [{"from": "09:00", "until": "18:30", "staff": "Dr. Ionescu"}]}
    ]


def test_a_gap_splits_the_range_and_days_stay_apart() -> None:
    d1 = datetime(2026, 9, 16, tzinfo=TZ)
    d2 = datetime(2026, 9, 17, tzinfo=TZ)
    folded = _fold_slots(_slots(d1, [(9, 11), (14, 16)]) + _slots(d2, [(9, 10)]), TZ)
    assert [d["date"] for d in folded["days"]] == ["2026-09-16", "2026-09-17"]
    assert folded["days"][0]["free"] == [
        {"from": "09:00", "until": "10:30", "staff": "Dr. Ionescu"},
        {"from": "14:00", "until": "15:30", "staff": "Dr. Ionescu"},
    ]


def test_two_staff_are_two_ranges() -> None:
    day = datetime(2026, 9, 16, tzinfo=TZ)
    folded = _fold_slots(_slots(day, [(9, 10)], "A") + _slots(day, [(9, 10)], "B"), TZ)
    assert [r["staff"] for r in folded["days"][0]["free"]] == ["A", "B"]
