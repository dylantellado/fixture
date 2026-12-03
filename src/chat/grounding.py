"""The grounding check: every date and clock time the reply names must come from somewhere real.

The chat's trust rule. Gemini phrases the answer, but it may not invent a time.
A date or time in the reply passes only if it also appears in
  - a tool result (computed or looked up by code from the request), or
  - one of the user's own messages in this conversation, or
  - the request's "now" (today's date, weekday and the current time).
The assistant's earlier replies don't count: they come back from the browser, so
they're not trusted; a follow-up has to look the fact up again.

What counts as a mention (find_mentions):
  dates     "Dec 3", "December 3rd", "3 December", "12/3", "2026-12-03"
  times     "2:30 PM", "2pm", "2–3 PM" (both ends; the first takes the second's AM/PM),
            "14:30", "noon", "midnight". "2:30" with no AM/PM could be either, so it
            passes if either one is known.
  weekdays  "Thursday", "Thu"; it passes if a known date falls on it or a source names it.
And one consistency rule: a weekday written right before a date ("Fri, Dec 3") must be
that date's weekday (the year is the one nearest to now).

Not covered (known limits): a bare hour with no AM/PM or minutes ("at 3"), relative
words ("tomorrow", "next week") and durations. The check is deliberately literal:
it can reject a correct reply that rewrites a time in a new way (the retry and the
fallback handle that); it should never accept an invented one.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime

MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
          "nov": 11, "dec": 12}
WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

_MONTH = (r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
          r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?")
_MER = r"([ap])\.?\s?m\b\.?"           # am, pm, a.m., p.m.
_HM = r"(\d{1,2})(?::([0-5]\d))?"     # 2, 2:30
_DASH = r"\s*(?:-|–|—|to|until|till)\s*"

# Order matters: each pattern's matches are blanked out before the next runs, so
# "2026-12-03T14:00" isn't also read as a clock time, and "2–3 PM" isn't read as "3 PM" alone.
ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
MONTH_DAY = re.compile(r"\b" + _MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?!:\d)(?:,?\s+(\d{4})\b)?",
                       re.IGNORECASE)
DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MONTH + r"(?![a-z])(?:,?\s+(\d{4})\b)?",
                       re.IGNORECASE)
NUMERIC_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?\b")
TIME_RANGE = re.compile(r"\b" + _HM + r"\s*(?:" + _MER + r")?" + _DASH + _HM + r"\s*" + _MER, re.IGNORECASE)
TIME_MER = re.compile(r"\b" + _HM + r"\s*" + _MER, re.IGNORECASE)
NOON = re.compile(r"\b(noon|midnight)\b", re.IGNORECASE)
CLOCK = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
# Full weekday names in any case; short ones only capitalized ("Sun", not "sun").
WEEKDAY_FULL = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)s?\b", re.IGNORECASE)
WEEKDAY_SHORT = re.compile(r"\b(Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat|Sun)\b\.?")


@dataclass(frozen=True)
class Mention:
    kind: str               # "date", "time" or "weekday"
    text: str               # as written, for the retry message
    values: frozenset       # date: {(month, day)}; time: {minutes after midnight}; weekday: {0..6}
    start: int              # position in the text
    end: int
    year: int | None = None  # dates only, when written


@dataclass
class Facts:
    """Every date, time and weekday the sources name."""

    dates: set = field(default_factory=set)
    times: set = field(default_factory=set)
    weekdays: set = field(default_factory=set)


# --- Reading mentions --------------------------------------------------------------------------


def _minutes(hour: int, minute: int, meridiem: str | None) -> set[int]:
    """Minutes after midnight this clock time can mean. Empty if it isn't a real time."""
    if meridiem:
        if not 1 <= hour <= 12:
            return set()
        return {(hour % 12 + (12 if meridiem.lower() == "p" else 0)) * 60 + minute}
    if hour > 23:
        return set()
    if hour == 0 or hour > 12:
        return {hour * 60 + minute}
    return {(hour % 12) * 60 + minute, (hour % 12 + 12) * 60 + minute}  # no AM/PM: either


def _blank(text: str, match: re.Match) -> str:
    return text[:match.start()] + " " * (match.end() - match.start()) + text[match.end():]


def _date(month: int, day: int) -> bool:
    try:
        date(2024, month, day)  # a leap year, so Feb 29 counts
        return True
    except ValueError:
        return False


def _year(value: str | None) -> int | None:
    if not value:
        return None
    return int(value) + (2000 if len(value) == 2 else 0)


def find_mentions(text: str) -> list[Mention]:
    """Every date, time and weekday named in the text, in order."""
    found: list[Mention] = []
    work = text

    def add(kind, match, values, year=None):
        if values:
            found.append(Mention(kind, match.group(0).strip().rstrip(".,"), frozenset(values), match.start(), match.end(), year))

    for match in list(ISO.finditer(work)):
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if _date(month, day):
            add("date", match, {(month, day)}, year)
            if match.group(4):
                add("time", match, {int(match.group(4)) * 60 + int(match.group(5))})
        work = _blank(work, match)
    for pattern, month_group, day_group in ((MONTH_DAY, 1, 2), (DAY_MONTH, 2, 1)):
        for match in list(pattern.finditer(work)):
            month, day = MONTHS[match.group(month_group)[:3].lower()], int(match.group(day_group))
            if _date(month, day):
                add("date", match, {(month, day)}, _year(match.group(3)))
                work = _blank(work, match)
    for match in list(NUMERIC_DATE.finditer(work)):
        month, day = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12 and _date(month, day):
            add("date", match, {(month, day)}, _year(match.group(3)))
            work = _blank(work, match)
    for match in list(TIME_RANGE.finditer(work)):
        h1, m1, mer1, h2, m2, mer2 = match.groups()
        second = _minutes(int(h2), int(m2 or 0), mer2)
        first = _minutes(int(h1), int(m1 or 0), mer1 or mer2)
        if not mer1 and first and second and min(first) >= min(second):
            # "11–1 PM": the start is on the other side of noon.
            first = _minutes(int(h1), int(m1 or 0), "a" if mer2.lower() == "p" else "p")
        if first and second:
            add("time", match, first)
            add("time", match, second)
            work = _blank(work, match)
    for match in list(TIME_MER.finditer(work)):
        add("time", match, _minutes(int(match.group(1)), int(match.group(2) or 0), match.group(3)))
        work = _blank(work, match)
    for match in list(NOON.finditer(work)):
        add("time", match, {720 if match.group(1).lower() == "noon" else 0})
        work = _blank(work, match)
    for match in list(CLOCK.finditer(work)):
        add("time", match, _minutes(int(match.group(1)), int(match.group(2)), None))
        work = _blank(work, match)
    for pattern in (WEEKDAY_FULL, WEEKDAY_SHORT):
        for match in list(pattern.finditer(work)):
            add("weekday", match, {WEEKDAYS[match.group(1)[:3].lower()]})
            work = _blank(work, match)
    return sorted(found, key=lambda m: (m.start, m.kind))


def resolve(month: int, day: int, year: int | None, today: date) -> date | None:
    """The calendar date a month and day most likely mean: the written year, else the one nearest today."""
    if year:
        try:
            return date(year, month, day)
        except ValueError:
            return None
    options = []
    for candidate in (today.year - 1, today.year, today.year + 1):
        try:
            options.append(date(candidate, month, day))
        except ValueError:
            continue
    return min(options, key=lambda d: abs((d - today).days)) if options else None


# --- Building the facts and checking a reply ---------------------------------------------------


def strings_in(value) -> list[str]:
    """Every string inside a tool result (dicts and lists, any depth)."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings_in(v)]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in strings_in(v)]
    return []


def build_facts(texts: list[str], now: datetime) -> Facts:
    """The known dates, times and weekdays: from the texts (tool results and the user's
    messages) and from now (in the user's zone)."""
    facts = Facts()
    today = now.date()
    facts.dates.add((today.month, today.day))
    facts.weekdays.add(today.weekday())
    facts.times.add(now.hour * 60 + now.minute)
    for text in texts:
        for mention in find_mentions(text):
            if mention.kind == "date":
                facts.dates |= mention.values
                (month, day), = mention.values
                resolved = resolve(month, day, mention.year, today)
                if resolved:
                    facts.weekdays.add(resolved.weekday())
            elif mention.kind == "time":
                facts.times |= mention.values
            else:
                facts.weekdays |= mention.values
    return facts


def check(reply: str, facts: Facts, now: datetime) -> list[str]:
    """Problems with the reply, one line each for the model; an empty list means it's grounded."""
    problems = []
    mentions = find_mentions(reply)
    for mention in mentions:
        if mention.kind == "date" and not mention.values & facts.dates:
            problems.append(f'"{mention.text}" is not a date in any tool result or the user\'s messages')
        elif mention.kind == "time" and not mention.values & facts.times:
            problems.append(f'"{mention.text}" is not a time in any tool result or the user\'s messages')
        elif mention.kind == "weekday" and not mention.values & facts.weekdays:
            problems.append(f'"{mention.text}" is not a day in any tool result or the user\'s messages')
    # A weekday right before a date must be that date's weekday ("Fri, Dec 3" when Dec 3 is a Thursday fails).
    for weekday, following in zip(mentions, mentions[1:]):
        if weekday.kind != "weekday" or following.kind != "date":
            continue
        if not re.fullmatch(r"[\s,.]*(?:the\s+)?", reply[weekday.end:following.start]):
            continue
        (month, day), = following.values
        resolved = resolve(month, day, following.year, now.date())
        if resolved and resolved.weekday() not in weekday.values:
            problems.append(f'"{weekday.text} {following.text}": {following.text} is a '
                            f'{WEEKDAY_NAMES[resolved.weekday()]}')
    return problems
