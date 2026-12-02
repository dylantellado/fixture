"""The user's scheduling rules, as a pluggable check on a meeting before it is booked.

The web app owns each user's rules and sends them with every request (`rules`),
in the drafter's rules format version 2: the root README's Data contract,
"Rules (format version 2)"; defaults in src/drafter/rules/default_rules.json,
validation in src/drafter/rules.py. pipeline.py calls
deps.rules_check.check(meeting, request.rules, ...) on every agreed time and
books it only if the answer has no problems.

Today the only implementation is BusyTimesOnly: it checks nothing beyond what
the tracker always checks in code (no clash with a busy time, the meeting is on
the calendar range sent, it's in the future). Wiring in the full check means
writing a class with the same check() method that applies the rules the request
carries (allowed hours per weekday, the buffer around Fixed and Protected
events; see README "Wiring it in") and passing it as Deps.rules_check in main.py.

Busy times are never a setting: the clash check in booking.py runs whatever
this check says.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from times import Interval

DEFAULT_MEETING_MINUTES = 30
# The drafter's rules format version ("version" in src/drafter/rules/default_rules.json).
# test_booking.py checks it still matches.
RULES_FORMAT_VERSION = "2.0"


@dataclass
class RulesResult:
    problems: list[str]  # why the meeting breaks the rules; empty means it's allowed
    detail: str  # one line for the response's check


class BookingRules(Protocol):
    name: str  # reported as the response's rules_check

    def check(self, meeting: Interval, rules: dict | None, *, tz: ZoneInfo, now: datetime,
              busy: list[Interval]) -> RulesResult: ...


class BusyTimesOnly:
    """Until the rules check is wired in: no extra rules (busy times are checked in booking.py)."""

    name = "busy_times_only"

    def check(self, meeting: Interval, rules: dict | None, *, tz: ZoneInfo, now: datetime,
              busy: list[Interval]) -> RulesResult:
        received = f" Your rules were received (version {rules_version(rules)})." if rules else ""
        return RulesResult([], "Not checked yet: until the rules check is wired in, Fixture checks only your "
                               "busy times." + received)


def rules_version(rules: dict | None) -> str | None:
    """The rules' version, computed the way the drafter does: "2.0" for no changes, else
    "2.0+" and 8 hex characters of the sha256 of the rules as compact, sorted JSON. The
    web app sends its stored (canonical) rules, so this matches the drafter's rules_version
    for the same user. None if no rules were sent. Safe to log: it's only a hash."""
    if rules is None:
        return None
    if not rules:
        return RULES_FORMAT_VERSION
    canonical = json.dumps(rules, sort_keys=True, separators=(",", ":"))
    return f"{RULES_FORMAT_VERSION}+{hashlib.sha256(canonical.encode()).hexdigest()[:8]}"


def default_meeting_minutes(rules: dict | None) -> int:
    """The rules' default_meeting_minutes (format v2: 10-240) if valid, else 30. Used when
    the thread names no length and the offer wasn't a range."""
    value = (rules or {}).get("default_meeting_minutes")
    if isinstance(value, int) and not isinstance(value, bool) and 10 <= value <= 240:
        return value
    return DEFAULT_MEETING_MINUTES
