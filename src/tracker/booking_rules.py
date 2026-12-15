"""The user's scheduling rules, checked on an agreed meeting before it is booked.

The web app owns each user's rules and sends them with every request (`rules`),
in the drafter's rules format version 2: the root README's Data contract,
"Rules (format version 2)". pipeline.py (through booking.calendar_checks) calls
deps.rules_check.check(meeting, request.rules, ...) on every agreed time.

UserRules is the full check. It judges a time exactly as the drafter does,
because rules.py, tiers.py, slots.py and rules/default_rules.json are identical
copies of the drafter's (test_rules_check.py fails if they drift):

  blocks (the stage is needs_review, nothing to approve):
    - overlapping a busy calendar event, whatever its tier (booking.py's no_clash
      checks this too; no rule can turn it off)
    - the buffer around Fixed and Protected events (event titles set the tier;
      none around Flexible ones)
    - outside that weekday's hours, or on a day without meetings
    - rules that aren't valid (Fixture can't tell what they allow)
  warns (the event is still ready; the user sees the warning and must confirm it
  when approving):
    - min_notice_hours and horizon_days. They limit the times Fixture offers;
      for a time both sides already agreed, the user decides.

The calendar sent to the check leaves out this meeting's own event (an event
Fixture created for the thread, or one with someone from the thread), so a booked
meeting never breaks the rules by overlapping itself.

Busy times are never a setting: booking.py's no_clash runs whatever this check says.
"""

import hashlib
import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from pydantic import ValidationError

import rules as rules_format
import slots
import tiers
from times import Interval

DEFAULT_MEETING_MINUTES = 30
# The defaults' version ("version" in rules/default_rules.json, an identical copy of the
# drafter's), so a rules_version here always matches the drafter's for the same rules.
# test_booking.py checks it still matches.
RULES_FORMAT_VERSION = rules_format.DEFAULTS["version"]
TIER_NAMES = {"fixed": "Fixed", "protected": "Protected", "flexible": "Flexible"}


@dataclass
class RulesResult:
    problems: list[str]  # why the meeting breaks the rules; empty means it may be booked
    detail: str  # one line for the response's check
    warnings: list[str] = field(default_factory=list)  # rules it breaks that the user may accept (notice, horizon)


@dataclass(frozen=True)
class BusyTime:
    """A busy time on the user's calendar, and the event's title (only to find its tier).

    The title never goes to Gemini and is never logged. "" (no title, or free/busy
    only) gets the default tier, as in the drafter.
    """

    interval: Interval
    title: str = ""


class BookingRules(Protocol):
    name: str  # reported as the response's rules_check

    def check(self, meeting: Interval, rules: dict | None, *, tz: ZoneInfo, now: datetime,
              busy: list[BusyTime]) -> RulesResult: ...


class UserRules:
    """The full rules check (format version 2), with the drafter's own code (see the module docstring)."""

    name = "rules_v2"

    def check(self, meeting: Interval, rules: dict | None, *, tz: ZoneInfo, now: datetime,
              busy: list[BusyTime]) -> RulesResult:
        try:
            effective = rules_format.rules_for("", rules or {})
        except ValidationError as error:
            fields = sorted({e["field"] for e in rules_format.friendly_errors(error)})
            return RulesResult([f"your saved rules aren't valid ({', '.join(fields)}), so Fixture can't check "
                                "them; open Settings and save them again"], "")

        # Every busy time is also an "event" with its title, so tiers.py gives it a tier
        # ("" = the default tier) and the buffer follows the tier, as in the drafter.
        blocks = [(b.interval.start, b.interval.end, "") for b in busy]
        events = [(b.interval.start, b.interval.end, b.title, "") for b in busy]
        # No busy_until: whether the calendar covers the meeting is booking.py's calendar_checked_that_far.
        cal, _, tiered = tiers.build_calendar(blocks, events, effective, now, tz)
        every = slots.check_time(meeting.start, meeting.end, cal)

        # The same check without the notice and horizon limits: what it still finds always blocks.
        days_ahead = math.ceil((meeting.end - slots.to_utc(now)) / timedelta(days=1)) + 1
        relaxed = replace(cal, rules=effective.model_copy(
            update={"min_notice_hours": 0, "horizon_days": max(effective.horizon_days, days_ahead)}))
        blocking = slots.check_time(meeting.start, meeting.end, relaxed)
        soft = [p for p in every if p not in blocking]

        problems = [_with_tier(p, meeting, tiered, effective) for p in blocking]
        warnings = [f"Breaks your rules, but both sides already agreed to it: {p}." for p in soft]
        version = effective.version
        if problems:
            detail = ""
        elif warnings:
            detail = (f"Follows your hours and buffers (rules v{version}), but not your notice or how-far-ahead "
                      "limit; you'll be asked to confirm.")
        else:
            detail = f"Follows your rules (v{version}): your hours that day, notice, how far ahead, and buffers."
        return RulesResult(problems, detail, warnings)


def _with_tier(problem: str, meeting: Interval, tiered: list[tiers.Event], rules: rules_format.Rules) -> str:
    """Name the tier of the event behind an overlap or buffer problem, e.g. "(a Fixed event)"."""
    span = slots.Interval(slots.to_utc(meeting.start), slots.to_utc(meeting.end))
    if problem == "it overlaps a busy calendar event":
        near = [e.tier for e in tiered if e.interval.overlaps(span)]
    elif problem == f"it is within {rules.buffer_minutes} minutes of a busy calendar event":
        pad = timedelta(minutes=rules.buffer_minutes)
        near = [e.tier for e in tiered if e.tier in rules_format.BUFFERED_TIERS
                and slots.Interval(e.interval.start - pad, e.interval.end + pad).overlaps(span)]
    else:
        return problem
    strictest = next((t for t in rules_format.TIERS if t in near), None)
    return f"{problem} (a {TIER_NAMES[strictest]} event)" if strictest else problem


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
