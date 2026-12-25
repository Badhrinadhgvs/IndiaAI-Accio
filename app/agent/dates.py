from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable

try:
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover - fallback when tzdata is unavailable
    IST = timezone(timedelta(hours=5, minutes=30))

VALID_SLOTS = ("morning", "afternoon", "evening")
MAX_DAY_OFFSET = 3


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist(now_fn: Callable[[], datetime] | None = None) -> date:
    dt = (now_fn or now_ist)()
    if dt.tzinfo is None:
        return dt.date()
    return dt.astimezone(IST).date()


def valid_delivery_dates(now_fn: Callable[[], datetime] | None = None) -> list[date]:
    today = today_ist(now_fn)
    out: list[date] = []
    for offset in range(0, MAX_DAY_OFFSET + 1):
        d = today + timedelta(days=offset)
        if d.weekday() != 6:  # Sunday excluded
            out.append(d)
    return out


@dataclass(frozen=True)
class DateValidationResult:
    valid: bool
    target_date: date | None
    reason: str | None  # "sunday" | "out_of_range" | "past"
    alternatives: list[date]


def validate_target_date(
    target: date,
    now_fn: Callable[[], datetime] | None = None,
) -> DateValidationResult:
    today = today_ist(now_fn)
    alternatives = valid_delivery_dates(now_fn)
    if target < today:
        return DateValidationResult(False, target, "past", alternatives)
    if (target - today).days > MAX_DAY_OFFSET:
        return DateValidationResult(False, target, "out_of_range", alternatives)
    if target.weekday() == 6:
        return DateValidationResult(False, target, "sunday", alternatives)
    return DateValidationResult(True, target, None, alternatives)


def resolve_day_offset(
    offset: int,
    now_fn: Callable[[], datetime] | None = None,
) -> DateValidationResult:
    today = today_ist(now_fn)
    return validate_target_date(today + timedelta(days=offset), now_fn)


def format_date_label(d: date) -> str:
    return f"{d.strftime('%a, %d %b')} ({d.isoformat()})"


def next_weekday_date(weekday: int, now_fn: Callable[[], datetime] | None = None) -> date:
    """Return the nearest date (today..+6 days) matching weekday (Mon=0..Sun=6)."""
    today = today_ist(now_fn)
    delta = (weekday - today.weekday()) % 7
    return today + timedelta(days=delta)
