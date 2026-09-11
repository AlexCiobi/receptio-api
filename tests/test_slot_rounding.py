"""Asking for eleven must be able to get eleven."""

from __future__ import annotations

from datetime import datetime, timezone

from app.repos import _ceil_to_half_hour


def test_exact_half_hour_is_kept() -> None:
    at = datetime(2026, 9, 14, 11, 0, tzinfo=timezone.utc)
    assert _ceil_to_half_hour(at) == at


def test_a_second_past_rounds_up() -> None:
    at = datetime(2026, 9, 14, 11, 0, 1, tzinfo=timezone.utc)
    assert _ceil_to_half_hour(at) == datetime(2026, 9, 14, 11, 30, tzinfo=timezone.utc)


def test_mid_interval_rounds_up() -> None:
    at = datetime(2026, 9, 14, 11, 12, tzinfo=timezone.utc)
    assert _ceil_to_half_hour(at) == datetime(2026, 9, 14, 11, 30, tzinfo=timezone.utc)
