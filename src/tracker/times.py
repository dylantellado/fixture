"""Time helpers: intervals, formatting, meeting length, email dates. No LLM.

Interval, to_utc, clock, format_interval, iso_local and meeting_minutes are
copied from src/drafter/slots.py (services don't import from each other), so
times are formatted the same way in drafts and in tracked meetings. The
drafter's free-slot code isn't needed here: the tracker never picks times, it
only checks a time the thread already agreed on.

All comparisons are on timezone-aware datetimes (UTC inside Interval). The
user's time zone (an IANA name) is used only to format times and to read
times written without a zone in the user's own emails.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

UTC = timezone.utc


@dataclass(frozen=True, order=True)
class Interval:
    """A time range. start and end are timezone-aware (UTC inside this module)."""

    start: datetime
    end: datetime

    @property
    def minutes(self) -> int:
        return round((self.end - self.start).total_seconds() / 60)

    def overlaps(self, other: "Interval") -> bool:
        """True if they share any time. Touching (one ends when the other starts) isn't overlapping."""
        return self.start < other.end and other.start < self.end


def to_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("times must include a UTC offset")
    return moment.astimezone(UTC)


def interval(start: datetime, end: datetime) -> Interval:
    return Interval(to_utc(start), to_utc(end))


# --- Email dates ----------------------------------------------------------------------


def parse_email_date(header: str) -> datetime | None:
    """An email Date header ("Mon, 09 Nov 2026 08:41:00 -0500") or an ISO time, as an aware
    datetime in the sender's offset. None if missing, unreadable or without an offset."""
    header = (header or "").strip()
    if not header:
        return None
    try:
        moment = datetime.fromisoformat(header)
    except ValueError:
        try:
            moment = parsedate_to_datetime(header)
        except (TypeError, ValueError, IndexError):
            return None
    # "-0000" means "offset unknown" in email headers; parsedate_to_datetime returns it naive.
    return moment if moment and moment.tzinfo is not None else None


# --- Meeting length (copied from src/drafter/slots.py) ---------------------------------

# "45 minutes", "a 20-min call", "15 mins"
_MINUTES = re.compile(r"\b(\d{1,3}) ?-?(?:minutes?|mins?)\b", re.IGNORECASE)
# "an hour", "one hour", "1 hour", "1.5 hours", "2 hrs", "hour-long", "half an hour"
_HOURS = re.compile(r"\b(?:(an|one|a full)|([1-3](?:\.5)?)) ?-?(?:hours?|hrs?)\b|\bhour-long\b", re.IGNORECASE)
_HALF_HOUR = re.compile(r"\bhalf (?:an )?hour\b|\bhalf-hour\b", re.IGNORECASE)


def meeting_minutes(texts: list[str], default: int) -> tuple[int, str]:
    """Meeting length asked for in the email, else the default. Returns (minutes, "email" or "default").

    texts are message bodies, most recent first; the first one that names a
    length wins. Only plausible meeting lengths (10 to 180 minutes) count, so
    "running 5 minutes late" or "within 24 hours" are ignored.
    """
    for text in texts:
        candidates = []  # (position in text, minutes); the earliest mention wins
        half_hours = [match.span() for match in _HALF_HOUR.finditer(text)]
        candidates += [(start, 30) for start, _ in half_hours]
        for match in _MINUTES.finditer(text):
            value = int(match.group(1))
            if 10 <= value <= 180:
                candidates.append((match.start(), value))
        for match in _HOURS.finditer(text):
            # "half an hour" contains "an hour"; that part was already counted as 30 minutes.
            if any(start <= match.start() < end for start, end in half_hours):
                continue
            value = 60 if not match.group(2) else round(float(match.group(2)) * 60)
            candidates.append((match.start(), value))
        if candidates:
            return min(candidates)[1], "email"
    return default, "default"


# --- Formatting (copied from src/drafter/slots.py) ------------------------------------


def clock(moment: datetime) -> str:
    """'2:00 PM'."""
    return f"{moment.hour % 12 or 12}:{moment:%M} {moment:%p}"


def format_interval(interval: Interval, tz: ZoneInfo) -> str:
    """'Tue, Nov 17, 2:00–2:30 PM EST' (or '11:30 AM–12:00 PM EST' across noon), in the user's zone."""
    start, end = interval.start.astimezone(tz), interval.end.astimezone(tz)
    day = f"{start:%a}, {start:%b} {start.day}"
    if start.strftime("%p") == end.strftime("%p"):
        times = f"{clock(start)[:-3]}–{clock(end)}"
    else:
        times = f"{clock(start)}–{clock(end)}"
    return f"{day}, {times} {end.tzname()}"


def iso_local(moment: datetime, tz: ZoneInfo) -> str:
    """ISO 8601 in the user's zone, to the minute: '2026-11-17T14:00:00-05:00'."""
    return moment.astimezone(tz).replace(microsecond=0).isoformat()


def day_label(moment: datetime) -> str:
    """'Mon, Nov 9' (no leading zero)."""
    return f"{moment:%a}, {moment:%b} {moment.day}"


def time_out(value: Interval | None, tz: ZoneInfo) -> dict | None:
    """{start, end, label} in the user's time zone, as the API returns times."""
    if value is None:
        return None
    return {"start": iso_local(value.start, tz), "end": iso_local(value.end, tz),
            "label": format_interval(value, tz)}


def days_between(earlier: datetime, later: datetime) -> float:
    return (to_utc(later) - to_utc(earlier)) / timedelta(days=1)
