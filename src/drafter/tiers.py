"""Calendar events by tier, and what each tier does to the times Fixture offers.

The caller sends two lists (schemas.py):
  busy    free/busy blocks: the authority on what is busy. Every block is
          blocked, whatever its tier: a busy time is never offered (in code).
  events  the same calendars' events with their titles, used only to find each
          event's tier (rules.EventTiers.tier_for). Titles never go to Gemini
          and are never logged.
Each item has an optional "calendar" label (e.g. "0") so a calendar's blocks are
matched only with that calendar's events.

What each tier does (rules format version 2):

  Tier        Offered in a draft?   Buffer around it   When no time is free
  fixed       never                 yes                never suggested
  protected   never                 yes                suggested only if moving Flexible
                                                       events frees nothing, marked as
                                                       needing your approval
  flexible    never                 no (back to back   suggested first: "moving it opens
                                    is fine)           these times"

Parts of a busy block that none of its calendar's events explain (a calendar
shared as free/busy only, or an event Fixture couldn't read) get the default
tier. So with the default tier Protected, busy time that Fixture can't tie to a
Flexible event of the same calendar keeps the buffer. Calendar labels must
match: a block labeled "" is never explained by an event labeled "0".

Suggestions are advice for the user, shown by Fixture only: they never go in a
draft, and nothing here changes a calendar.
"""

from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

import slots
from rules import BUFFERED_TIERS, Rules
from slots import Interval

MAX_SUGGESTIONS = 3  # events suggested for moving
MAX_OPENED_TIMES = 3  # times shown per suggestion
MAX_EVENTS_TRIED = 25  # events tried, soonest first (each try recomputes free time)


@dataclass(frozen=True)
class Block:
    """A free/busy block from one calendar."""

    interval: Interval
    calendar: str = ""


@dataclass(frozen=True)
class Event:
    """A calendar event with its title and tier."""

    interval: Interval
    title: str
    calendar: str
    tier: str


@dataclass(frozen=True)
class Suggestion:
    event: Event
    needs_approval: bool  # True for Protected events
    opens: list[Interval]  # allowed times that moving the event would free


def subtract(interval: Interval, cuts: list[Interval]) -> list[Interval]:
    """The parts of interval that none of the cuts cover."""
    pieces = [interval]
    for cut in cuts:
        next_pieces = []
        for piece in pieces:
            if not piece.overlaps(cut):
                next_pieces.append(piece)
                continue
            if piece.start < cut.start:
                next_pieces.append(Interval(piece.start, cut.start))
            if cut.end < piece.end:
                next_pieces.append(Interval(cut.end, piece.end))
        pieces = next_pieces
    return pieces


def layout(blocks: list[Block], events: list[Event], rules: Rules) -> tuple[list[Interval], list[Interval]]:
    """(busy, buffered): every blocked time, and the part of it that gets the buffer."""
    busy = [b.interval for b in blocks] + [e.interval for e in events]
    buffered = [e.interval for e in events if e.tier in BUFFERED_TIERS]
    if rules.event_tiers.default in BUFFERED_TIERS:
        # Busy time no event explains gets the default tier.
        for block in blocks:
            covered = [e.interval for e in events if e.calendar == block.calendar]
            buffered += subtract(block.interval, covered)
    return slots.merge_intervals(busy), slots.merge_intervals(buffered)


def build_calendar(busy: list[tuple[datetime, datetime, str]], events: list[tuple[datetime, datetime, str, str]],
                   rules: Rules, now: datetime, tz: ZoneInfo,
                   busy_until: datetime | None = None) -> tuple[slots.Calendar, list[Block], list[Event]]:
    """The Calendar the rules are checked against, plus the blocks and tiered events it was built from.

    busy: (start, end, calendar label); events: (start, end, title, calendar label).
    """
    block_list = [Block(Interval(slots.to_utc(s), slots.to_utc(e)), cal) for s, e, cal in busy
                  if slots.to_utc(e) > slots.to_utc(s)]
    event_list = [Event(Interval(slots.to_utc(s), slots.to_utc(e)), title, cal, rules.event_tiers.tier_for(title))
                  for s, e, title, cal in events if slots.to_utc(e) > slots.to_utc(s)]
    hard, buffered = layout(block_list, event_list, rules)
    cal = slots.Calendar(busy=hard, rules=rules, now=now, tz=tz, busy_until=busy_until, buffered=buffered)
    return cal, block_list, event_list


def without_event(cal: slots.Calendar, blocks: list[Block], events: list[Event], moved: Event) -> slots.Calendar:
    """The calendar as it would be if `moved` weren't there (other events and calendars stay)."""
    freed = []
    for block in blocks:
        if block.calendar == moved.calendar:
            freed += [Block(piece, block.calendar) for piece in subtract(block.interval, [moved.interval])]
        else:
            freed.append(block)
    hard, buffered = layout(freed, [e for e in events if e is not moved], cal.rules)
    return replace(cal, busy=hard, buffered=buffered)


def move_suggestions(cal: slots.Calendar, blocks: list[Block], events: list[Event], minutes: int) -> list[Suggestion]:
    """Events the user could move to free a `minutes`-long meeting time, when nothing is free.

    Flexible events first. Protected events only if no Flexible move frees
    anything, marked as needing approval. Fixed events never. Soonest first.
    """
    upcoming = sorted((e for e in events if e.interval.end > cal.earliest and e.interval.start < cal.horizon_end),
                      key=lambda e: e.interval.start)
    for tier, needs_approval in (("flexible", False), ("protected", True)):
        found = []
        for event in [e for e in upcoming if e.tier == tier][:MAX_EVENTS_TRIED]:
            alternative = without_event(cal, blocks, events, event)
            opens = [s for s in slots.free_slots(alternative, minutes) if not slots.is_allowed(s.start, s.end, cal)]
            if opens:
                found.append(Suggestion(event, needs_approval, opens[:MAX_OPENED_TIMES]))
            if len(found) == MAX_SUGGESTIONS:
                break
        if found:
            return found
    return []
