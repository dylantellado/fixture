"""Check in code (no LLM) that a time was really agreed, from what the emails say.

The model says that a time was agreed, which start time, and which message
accepted it. This module decides whether to believe it. It reads only the
emails' text (with the drafter's date/time scanner, mentions.py) and their
Date headers, so an email can't talk it into an agreement.

A start time T counts as agreed only if all three checks pass:

  time_offered                an earlier email from the other side than the
                              acceptance offers T with its day and time
                              ("Tue, Nov 10, 2:00–2:30 PM EST", "Thursday at 4pm"),
                              or a window that contains it ("free Tuesday 2-5pm")
  acceptance_identifies_time  the acceptance either names T (fully or in part:
                              "Tuesday works", "2pm is great") and no other time,
                              without fitting two of the offered times; or names no
                              date or time at all ("Sounds good!") when the email it
                              answers offered exactly one time (not a window)
  nothing_changed_after       no later email mentions a different time or is
                              labeled reschedule, proposed_times or new_request

The rules are the same whichever side offered. Because the offer and the
acceptance come from opposite sides, every agreed time was either offered by
the user or accepted by the user, never only written by the other side.

Reading times (strict: when unsure, a mention doesn't count, and the thread goes
to review instead of being booked):
  - A time with a zone ("1pm PT") is read in that zone. A time without one is read
    in the user's zone if the user wrote it, or if the sender's Date header has the
    user's UTC offset. Otherwise it is ambiguous: it never offers or names a time,
    but in an acceptance or a later email it isn't held against a time it could mean
    in either zone (the user's, or the sender's offset).
  - In an offer, days are read from the email's own date: a bare weekday ("Tuesday")
    means one in the 7 days after the email, "the 17th" one in the next 31 days, and
    a date without a year ("Nov 17") one in the next 90 days. In an acceptance or a
    later email, a day only has to agree with the date the offer pinned ("Wednesday
    works" for "Wed, Nov 18"); "today" and "tomorrow" are read from the email's date.
  - The meeting's length comes from the offer: a range starting at T is the meeting
    ("2:00–2:30 PM") unless it's longer than the length the thread names (or longer
    than 60 minutes when the thread names none); then it's a window and the length
    is the one named in the thread, or the default.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from facts import MessageInfo
from mentions import ZONES, DaySpec, Mention, day_matches
from times import Interval, day_label, format_interval, meeting_minutes, to_utc

WEEKDAY_WINDOW_DAYS = 7  # "Tuesday" in an email means a Tuesday in the next 7 days
DAY_NUMBER_WINDOW_DAYS = 31  # "the 17th"
DATE_WINDOW_DAYS = 90  # "Nov 17" (no year)
MAX_MEETING_RANGE_MINUTES = 60  # a longer range is a window, unless the thread names a longer meeting
REOPENING_LABELS = {"reschedule", "proposed_times", "new_request"}


@dataclass
class Check:
    name: str
    passed: bool
    detail: str

    def as_dict(self) -> dict:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class Agreement:
    meeting: Interval | None  # the agreed meeting, when every check passed
    shown: Interval | None  # the time the model meant, for messages (even when a check failed)
    checks: list[Check]
    evidence: dict | None = None
    length_source: str = "default"  # "offered range", "email" or "default"

    @property
    def passed(self) -> bool:
        return self.meeting is not None


@dataclass
class Reading:
    """One possible meaning of a mention that has a day and a time: a start, and an end for ranges."""

    start: datetime  # UTC
    end: datetime | None = None


# --- Reading mentions -----------------------------------------------------------------


def _minutes(moment: datetime) -> int:
    return moment.hour * 60 + moment.minute


def _wall(day: date, minutes: int, zone: tzinfo) -> datetime:
    return to_utc(datetime.combine(day, time(minutes // 60 % 24, minutes % 60), tzinfo=zone))


def _clock_zone(mention: Mention, info: MessageInfo, user_tz: ZoneInfo) -> ZoneInfo | None:
    """The zone a mention's clock time is written in; None if it can't be told."""
    abbreviation = mention.time.zone if mention.time else None
    if not abbreviation:
        return info.zoneless_tz
    # The user's own zone's abbreviation (e.g. "EST" for New York) means the user's zone.
    when = info.sent_at or datetime.now(user_tz)
    if when.astimezone(user_tz).tzname() == abbreviation:
        return user_tz
    return ZoneInfo(ZONES[abbreviation])


def _possible_zones(mention: Mention, info: MessageInfo, user_tz: ZoneInfo) -> list[tzinfo]:
    """Every zone a mention could be written in, for judging acceptances and later emails.

    Usually one. A clock time without a zone from a sender on another UTC offset could be
    either the user's zone or the sender's offset ("4pm your time" from Seattle), so both
    are tried: such a time never names a meeting on its own (offers are read with
    _clock_zone, strictly), but it doesn't count against one that it could mean."""
    if mention.time is None:
        return [info.zoneless_tz or user_tz]  # a day alone: the user's zone if unsure
    zone = _clock_zone(mention, info, user_tz)
    if zone is not None:
        return [zone]
    return [user_tz] + ([timezone(info.sent_at.utcoffset())] if info.sent_at else [])


def candidate_dates(spec: DaySpec, info: MessageInfo, zone: tzinfo, today: date) -> list[date]:
    """The dates a day mention can mean, read from the email's date (see the module docstring).

    Without a readable email date, only explicit month-and-day dates ("Nov 17") count."""
    if info.sent_at is None:
        if spec.month is None or spec.day is None:
            return []
        ref, low = today, -60
    else:
        ref, low = info.sent_at.astimezone(zone).date(), 0
        if spec.relative is not None:
            return [ref + timedelta(days=spec.relative)]
    if spec.month is None and spec.day is None:
        high = WEEKDAY_WINDOW_DAYS
    elif spec.month is None:
        high = DAY_NUMBER_WINDOW_DAYS
    else:
        high = DATE_WINDOW_DAYS
    days = [ref + timedelta(days=n) for n in range(low, high + 1)]
    return [d for d in days if day_matches(spec, d, ref)]


def _day_fits(spec: DaySpec, day: date, info: MessageInfo, zone: tzinfo, today: date) -> bool:
    """Does a day mention in an acceptance or a later email fit a date an offer already pinned?

    The offer's own mention was read strictly (candidate_dates), so here a weekday or a
    date only has to agree with that date ("Wednesday works" for "Wed, Nov 18" written a
    week earlier). "today" and "tomorrow" are still read from the email's date."""
    if spec.relative is not None:
        return day in candidate_dates(spec, info, zone, today)
    return day_matches(spec, day, day)


def readings(mention: Mention, info: MessageInfo, user_tz: ZoneInfo, today: date) -> list[Reading]:
    """Every start (and end) a mention with both a day and a time can mean. Empty for partial
    mentions ("Tuesday", "2pm") and for clock times in an ambiguous zone."""
    if not (mention.day and mention.time):
        return []
    zone = _clock_zone(mention, info, user_tz)
    if zone is None:
        return []
    found = []
    for day in candidate_dates(mention.day, info, zone, today):
        for start in sorted(mention.time.starts):
            if mention.time.ends:
                found += [Reading(_wall(day, start, zone), _wall(day, end, zone))
                          for end in sorted(mention.time.ends) if end > start]
            else:
                found.append(Reading(_wall(day, start, zone)))
    return found


def refers_to(mention: Mention, meeting: Interval, info: MessageInfo, user_tz: ZoneInfo, today: date) -> bool:
    """Could this mention (full or partial) mean this meeting? A range must match both ends."""
    for zone in _possible_zones(mention, info, user_tz):
        start, end = meeting.start.astimezone(zone), meeting.end.astimezone(zone)
        if mention.day and not _day_fits(mention.day, start.date(), info, zone, today):
            continue
        if mention.time is None:
            return True
        if mention.time.ends is not None:
            if _minutes(start) in mention.time.starts and _minutes(end) in mention.time.ends:
                return True
        elif _minutes(start) in mention.time.starts:
            return True
    return False


def _is_meeting_range(reading: Reading, length: int, length_source: str) -> bool:
    """Is a range the meeting itself ("2:00–2:30 PM"), rather than a window ("free 2-5pm")?"""
    span = round((reading.end - reading.start).total_seconds() / 60)
    return span <= (length if length_source == "email" else MAX_MEETING_RANGE_MINUTES)


def _fits(mention: Mention, reading: Reading, length: int, length_source: str, info: MessageInfo,
          user_tz: ZoneInfo, today: date) -> bool:
    """Could this (acceptance) mention mean this offered time or a time in this offered window?"""
    window = reading.end is not None and not _is_meeting_range(reading, length, length_source)
    latest = reading.end - timedelta(minutes=length) if window else reading.start
    for zone in _possible_zones(mention, info, user_tz):
        local = reading.start.astimezone(zone)
        if mention.day and not _day_fits(mention.day, local.date(), info, zone, today):
            continue
        if mention.time is None or any(reading.start <= _wall(local.date(), start, zone) <= latest
                                       for start in mention.time.starts):
            return True
    return False


# --- The checks -----------------------------------------------------------------------


def _email(info: MessageInfo, tz: ZoneInfo) -> str:
    """'your email of Mon, Nov 9' or "Jordan Lee's email of Tue, Nov 10" (message number if no date)."""
    owner = "your" if info.from_user else f"{info.sender}'s"
    when = f"of {day_label(info.sent_at.astimezone(tz))}" if info.sent_at else f"(message {info.index + 1})"
    return f"{owner} email {when}"


def _cap(text: str) -> str:
    """Capitalize the first letter only (str.capitalize would lowercase names)."""
    return text[:1].upper() + text[1:]


def _ambiguous_zone_note(infos: list[MessageInfo], tz: ZoneInfo) -> str:
    """Explain clock times that were ignored because the sender's zone is unclear."""
    for info in infos:
        written = [m.text for m in info.mentions if m.time and not m.time.zone]
        if info.zoneless_tz is None and written and info.sent_at:
            theirs = info.sent_at.strftime("%z")
            mine = info.sent_at.astimezone(tz).strftime("%z")
            return (f" {info.sender} wrote “{written[0]}” without a time zone, and their email was sent from "
                    f"UTC{theirs[:3]}:{theirs[3:]}, not your UTC{mine[:3]}:{mine[3:]}, so Fixture can't tell "
                    "which time they meant.")
    return ""


def check_agreement(start: datetime, accepted_index: int, thread: list[dict], infos: list[MessageInfo],
                    tz: ZoneInfo, now: datetime, default_minutes: int) -> Agreement:
    """Run the three checks for the model's claim "start was agreed in message accepted_index"."""
    start = to_utc(start)
    today = now.astimezone(tz).date()
    acceptance = infos[accepted_index]
    # The meeting length named in the thread up to the acceptance (most recent first), or the default.
    length, length_source = meeting_minutes([m["body"] for m in reversed(thread[:accepted_index + 1])],
                                            default_minutes)
    shown = Interval(start, start + timedelta(minutes=length))

    # 1. The offer: the latest earlier email from the other side whose day-and-time mention covers start.
    offer, offer_mention, cover, exact = None, None, None, False
    for info in reversed(infos[:accepted_index]):
        if info.from_user == acceptance.from_user:
            continue
        for mention in info.mentions:
            for reading in readings(mention, info, tz, today):
                if reading.start == start:
                    offer, offer_mention, cover, exact = info, mention, reading, True
                    break
                if (reading.end is not None and not _is_meeting_range(reading, length, length_source)
                        and reading.start <= start and start + timedelta(minutes=length) <= reading.end):
                    offer, offer_mention, cover = info, mention, reading
            if exact:
                break
        if offer:
            break

    if offer is None:
        other = "you" if not acceptance.from_user else "them"
        same_side = [i for i in infos[:accepted_index + 1] if i.from_user == acceptance.from_user
                     and any(r.start == start for m in i.mentions for r in readings(m, i, tz, today))]
        if same_side and acceptance.from_user is False:
            detail = (f"{format_interval(shown, tz)} appears only in {acceptance.sender}'s emails; you never "
                      "offered or accepted it.")
        else:
            detail = (f"No email from {other} before {_email(acceptance, tz)} offers "
                      f"{format_interval(shown, tz)} with its day and time.")
        detail += _ambiguous_zone_note([i for i in infos if i.from_user != acceptance.from_user], tz)
        return Agreement(None, shown, [Check("time_offered", False, detail)], length_source=length_source)

    # The meeting: a range that is the meeting gives the end; otherwise the length.
    if exact and cover.end is not None and _is_meeting_range(cover, length, length_source):
        meeting, length_source = Interval(start, cover.end), "offered range"
    else:
        meeting = Interval(start, start + timedelta(minutes=length))
    label = format_interval(meeting, tz)
    window = not exact
    checks = [Check("time_offered", True,
                    f"{'You' if offer.from_user else offer.sender} offered {label} in {_email(offer, tz)}"
                    + (f" (inside the window “{offer_mention.text}”)." if window else "."))]

    # 2. The acceptance identifies the time.
    offered = [m for m in offer.mentions if readings(m, offer, tz, today)]
    written = acceptance.mentions
    who = "You" if acceptance.from_user else acceptance.sender
    how = None
    if written:
        stray = [m.text for m in written if not refers_to(m, meeting, acceptance, tz, today)]
        ambiguous = [m.text for m in written
                     if sum(any(_fits(m, r, length, length_source, acceptance, tz, today)
                                for r in readings(o, offer, tz, today)) for o in offered) > 1]
        if stray:
            detail = (f"{_cap(_email(acceptance, tz))} mentions "
                      + ", ".join(f"“{s}”" for s in stray) + f", which isn't {label}."
                      + _ambiguous_zone_note([acceptance], tz))
        elif ambiguous:
            detail = (f"In {_email(acceptance, tz)}, “{ambiguous[0]}” could mean more than one of the "
                      f"{len(offered)} times offered.")
        elif window and not any(m.time for m in written):
            detail = (f"{_cap(_email(acceptance, tz))} names the day but not a time inside the window "
                      f"“{offer_mention.text}”.")
        else:
            how = "named"
            detail = f"Named in {_email(acceptance, tz)}."
    else:
        replied_to = next((i for i in reversed(infos[:accepted_index]) if i.from_user != acceptance.from_user),
                          None)
        others = [m for m in offered if not any(r.start == start for r in readings(m, offer, tz, today))]
        if replied_to is not offer:
            detail = (f"{_cap(_email(acceptance, tz))} names no time, and it doesn't answer the email "
                      "that offered it.")
        elif window:
            detail = (f"{_cap(_email(acceptance, tz))} names no time, and the offer was a window "
                      f"(“{offer_mention.text}”), not one time.")
        elif others:
            detail = (f"{who} replied without naming a time, and {_email(offer, tz)} offered "
                      f"{len(offered)} times, so Fixture can't tell which one was accepted.")
        else:
            how = "only_time_offered"
            detail = f"{who} replied without naming a time, and {_email(offer, tz)} offered only this one."
    checks.append(Check("acceptance_identifies_time", how is not None, detail))

    # 3. Nothing later changed it.
    changed = None
    for info in infos[accepted_index + 1:]:
        if info.label in REOPENING_LABELS:
            changed = f"{_cap(_email(info, tz))} is labeled {info.label}."
            break
        stray = [m.text for m in info.mentions if not refers_to(m, meeting, info, tz, today)]
        if stray:
            changed = (f"{_cap(_email(info, tz))}, written after the acceptance, mentions "
                       + ", ".join(f"“{s}”" for s in stray) + f", which isn't {label}.")
            break
    later = len(infos) - accepted_index - 1
    checks.append(Check("nothing_changed_after", changed is None, changed or (
        f"The {later} later email{'s' if later != 1 else ''} mention no other time." if later
        else "The acceptance is the latest email.")))

    if not all(c.passed for c in checks):
        return Agreement(None, meeting, checks, length_source=length_source)
    evidence = {"offered_index": offer.index, "offered_by": "me" if offer.from_user else "them",
                "accepted_index": acceptance.index, "accepted_by": "me" if acceptance.from_user else "them",
                "acceptance": how}
    return Agreement(meeting, meeting, checks, evidence, length_source)
