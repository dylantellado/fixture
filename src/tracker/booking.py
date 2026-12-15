"""From a checked agreement to a calendar event, in code (no LLM).

calendar_checks()  checks the agreed meeting against the user's calendar and rules:
  in_the_future              the meeting hasn't started (else stage "completed")
  not_on_calendar_yet        no busy block that overlaps it is this meeting, judged by
                             the event's fixtureThreadId or an attendee who is in the
                             thread (else stage "booked"). A block at exactly the same
                             time without those details is NOT taken as this meeting.
  no_clash                   it overlaps no other busy block
  no_other_event_for_thread  no event Fixture created for this thread sits at another
                             time (it may need moving)
  calendar_checked_that_far  it ends before busy_until (the end of the busy times sent)
  user_rules                 booking_rules.UserRules on the request's rules: hours, buffers by
                             tier (blocks); notice and horizon only warn (rules_warnings)
An event is returned only if every check passes.

event_details()    keeps only what the thread supports: attendees are participants
                   from the email headers (chosen by id), and a location, video link
                   or phone number is kept only if it appears in the thread (a location
                   can be a place or a named service such as "Zoom"). Anything else is
                   dropped with a warning; nothing is made up. The title is built in
                   code: the model's purpose ("Project check-in", replaced by "Meeting"
                   if it has contact details, dates or times) plus "with" and the
                   attendees' header names; never the user's own name.
build_event()      a Google Calendar events.insert body. Attendees see the title,
                   location and description, so the description holds only the video
                   link or phone number; nothing internal (no labels, reasons, notes).
"""

import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

import mentions
from agreement import Check
from booking_rules import BookingRules, BusyTime
from facts import Participant
from times import Interval, format_interval, interval, iso_local

MAX_TITLE_CHARS = 100
MAX_LOCATION_CHARS = 200

# Contact details: the same patterns as src/drafter/checker.py.
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
URL = re.compile(r"\bhttps?://[^\s<>()\"']+|\bwww\.[^\s<>()\"']+"
                 r"|\b(?:[a-z0-9-]+\.)+(?:com|org|edu|net|io|us|co|ai|app|me|gov)(?:/[^\s<>()\"']*)?",
                 re.IGNORECASE)
PHONE = re.compile(r"(?<![\w-])\+?\d[\d ().-]{5,}\d(?![\w-])")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# --- Calendar -------------------------------------------------------------------------


@dataclass
class CalendarResult:
    checks: list[Check]
    outcome: str  # "ready", "completed", "booked" or "needs_review"
    warnings: list[str] = field(default_factory=list)
    rules_warnings: list[str] = field(default_factory=list)  # rules broken that the user may accept


def _is_this_meeting(block, thread_id: str, people: set[str]) -> bool:
    if block.fixture_thread_id and block.fixture_thread_id == thread_id:
        return True
    return bool({a.strip().lower() for a in block.attendees} & people)


def _has_details(block) -> bool:
    return bool(block.event_id or block.fixture_thread_id or block.attendees)


def calendar_checks(meeting: Interval, *, busy: list, busy_until: datetime | None, thread_id: str,
                    people: list[Participant], now: datetime, tz: ZoneInfo, rules_check: BookingRules,
                    rules: dict | None) -> CalendarResult:
    """The checks above. busy is the request's BusyBlock list (start, end and optional details)."""
    label = format_interval(meeting, tz)
    emails = {p.email for p in people}
    names = {p.email: p.display for p in people}
    checks, warnings = [], []

    future = meeting.start > now
    checks.append(Check("in_the_future", future, f"{label} is still ahead." if future
                        else f"{label} has already started or passed."))

    overlapping = [b for b in busy if interval(b.start, b.end).overlaps(meeting)]
    this = [b for b in overlapping if _is_this_meeting(b, thread_id, emails)]
    other = [b for b in overlapping if not _is_this_meeting(b, thread_id, emails)]

    if this:
        block = this[0]
        if block.fixture_thread_id == thread_id:
            how = "the event Fixture created for this thread"
        else:
            who = next(names[a.strip().lower()] for a in block.attendees if a.strip().lower() in emails)
            how = f"an event with {who}"
        checks.append(Check("not_on_calendar_yet", False, f"Your calendar already has it: {how}."))
        shown = interval(block.start, block.end)
        if shown != meeting:
            warnings.append(f"The calendar event is {format_interval(shown, tz)}; the emails agreed {label}.")
    else:
        checks.append(Check("not_on_calendar_yet", True, "No event on your calendar is this meeting yet."))

    if not other:
        detail = "It overlaps nothing else on your calendar."
    elif len(other) == 1 and interval(other[0].start, other[0].end) == meeting and not _has_details(other[0]):
        detail = (f"Your calendar has something at exactly {label}, but no event details were sent, so Fixture "
                  "can't tell whether it's this meeting. Check your calendar.")
    else:
        detail = "It overlaps " + "; ".join(format_interval(interval(b.start, b.end), tz) for b in other) + \
            " on your calendar."
    checks.append(Check("no_clash", not other, detail))
    if this and other:
        warnings.append("This meeting also overlaps another busy time on your calendar.")

    elsewhere = [b for b in busy if b.fixture_thread_id == thread_id and b.end > now
                 and not interval(b.start, b.end).overlaps(meeting)]
    checks.append(Check("no_other_event_for_thread", not elsewhere,
                        "Your calendar already has the event Fixture created for this thread at "
                        f"{format_interval(interval(elsewhere[0].start, elsewhere[0].end), tz)}; it may need moving."
                        if elsewhere else "No other event for this thread is on your calendar."))

    if busy_until is None:
        checks.append(Check("calendar_checked_that_far", True,
                            "The request didn't say how far ahead your busy times go."))
        warnings.append("Busy times were sent without busy_until, so Fixture assumes they cover this meeting.")
    else:
        covered = meeting.end <= busy_until
        checks.append(Check("calendar_checked_that_far", covered,
                            "Your busy times cover it." if covered else
                            f"Your busy times were only sent up to {busy_until.astimezone(tz):%a, %b} "
                            f"{busy_until.astimezone(tz).day}, so Fixture can't check {label}."))

    # The rules see every busy time except this meeting's own event (which isn't a conflict).
    ours = {id(b) for b in this}
    result = rules_check.check(meeting, rules, tz=tz, now=now,
                               busy=[BusyTime(interval(b.start, b.end), b.title) for b in busy if id(b) not in ours])
    checks.append(Check("user_rules", not result.problems,
                        "Breaks your rules: " + "; ".join(result.problems) if result.problems else result.detail))

    passed = {c.name: c.passed for c in checks}
    if not passed["in_the_future"]:
        outcome = "completed"
    elif not passed["not_on_calendar_yet"]:
        outcome = "booked"
    elif all(passed.values()):
        outcome = "ready"
    else:
        outcome = "needs_review"
    return CalendarResult(checks, outcome, warnings, result.warnings)


# --- Event details --------------------------------------------------------------------


def _normalize(text: str) -> str:
    return " ".join(text.split()).casefold()


def _link_key(link: str) -> str:
    link = link.strip().rstrip(".,;:!?)").lower()
    return re.sub(r"^https?://(www\.)?|^www\.", "", link).rstrip("/")


def _phone_key(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    return digits[-10:] if 7 <= len(digits) <= 15 and not ISO_DATE.match(text.strip()) else None


def thread_text(thread: list[dict]) -> str:
    return "\n".join(f"{m['subject']}\n{m['body']}" for m in thread)


def safe_title(title: str) -> str | None:
    """The title if it's short, on one line, and has no contact details, dates or times; else None."""
    title = " ".join((title or "").split())
    if not title or len(title) > MAX_TITLE_CHARS or any(c in title for c in "<>{}"):
        return None
    if EMAIL.search(title) or URL.search(title) or PHONE.search(title) or mentions.find_mentions(title):
        return None
    return title


def _names(attendees: list[Participant]) -> list[str]:
    return [p.name or p.email.split("@")[0] for p in attendees]


def _who(names: list[str]) -> str:
    """'Alex Kim', 'Alex Kim and Sam Lee', 'Alex Kim, Sam Lee and 2 others'."""
    if len(names) <= 2:
        return " and ".join(names)
    rest = len(names) - 2
    return f"{names[0]}, {names[1]} and {rest} other{'s' if rest > 1 else ''}"


def _mentions(text: str, name: str) -> bool:
    """Does text name this person (their full name or first name, as a whole word)?"""
    words = [name] + ([name.split()[0]] if " " in name else [])
    return any(re.search(rf"(?<!\w){re.escape(w)}(?!\w)", text, re.IGNORECASE) for w in words if len(w) > 1)


def compose_title(purpose: str | None, attendees: list[Participant], user_name: str) -> str:
    """The event's title on the user's own calendar: what it's for, then who it's with, e.g.
    'Project check-in with Alex Kim'. The names come from the email headers, never the model,
    and the user's own name is never in it (it's their calendar).

    purpose is the model's short title (already safe_title-checked, or None). If it starts with
    names anyway ("Sam Rivera / Jordan Lee: Analyst call"), the part before the colon is dropped.
    """
    names = _names(attendees)
    if purpose and ":" in purpose:
        before, after = purpose.split(":", 1)
        if after.strip() and any(_mentions(before, n) for n in names + ([user_name] if user_name else [])):
            purpose = after.strip()
    missing = [n for n in names if not (purpose and _mentions(purpose, n))]
    if purpose and missing:
        title = f"{purpose} with {_who(missing)}"
    elif purpose:
        title = purpose
    else:
        title = f"Meeting with {_who(names)}" if names else "Meeting"
    return title[:MAX_TITLE_CHARS]


@dataclass
class EventDetails:
    title: str
    attendees: list[Participant]
    location: str | None
    video_link: str | None
    phone: str | None
    warnings: list[str] = field(default_factory=list)


def event_details(answer, people: list[Participant], thread: list[dict], user_name: str) -> EventDetails:
    """The model's attendees, title, location, link and phone, kept only if the thread supports them."""
    warnings = []
    by_id = {p.id: p for p in people}
    attendees, unknown = [], []
    for pid in answer.attendee_ids:
        if pid in by_id and by_id[pid] not in attendees:
            attendees.append(by_id[pid])
        elif pid not in by_id:
            unknown.append(pid)
    if unknown:
        warnings.append("Left out attendees that aren't in the thread's headers.")
    if not attendees:
        warnings.append("No attendees: the event will be on your calendar only.")

    text = thread_text(thread)
    location = " ".join((answer.location or "").split()) or None
    if location and (len(location) > MAX_LOCATION_CHARS or _normalize(location) not in _normalize(text)):
        warnings.append("Left out a location that isn't written in the thread.")
        location = None

    video_link = None
    if answer.video_link:
        found = {_link_key(u): u.rstrip(".,;:!?)") for u in URL.findall(EMAIL.sub(" ", text))}
        video_link = found.get(_link_key(answer.video_link))
        if video_link is None:
            warnings.append("Left out a video link that isn't in the thread.")

    phone = None
    if answer.phone:
        known = {_phone_key(p) for p in PHONE.findall(EMAIL.sub(" ", text))} - {None}
        key = _phone_key(answer.phone)
        if key and key in known:
            phone = " ".join(answer.phone.split())
        else:
            warnings.append("Left out a phone number that isn't in the thread.")

    purpose = safe_title(answer.title)
    if purpose is None:
        warnings.append("Used a plain title: the suggested one was empty, too long, or had contact details, "
                        "dates or times in it.")
    title = compose_title(purpose, attendees, user_name)
    return EventDetails(title, attendees, location, video_link, phone, warnings)


def build_event(meeting: Interval, tz: ZoneInfo, details: EventDetails, thread_id: str) -> dict:
    """A Google Calendar events.insert body. Only what attendees should see, plus a private marker."""
    event = {
        "summary": details.title,
        "start": {"dateTime": iso_local(meeting.start, tz), "timeZone": tz.key},
        "end": {"dateTime": iso_local(meeting.end, tz), "timeZone": tz.key},
    }
    if details.attendees:
        event["attendees"] = [{"email": p.email} | ({"displayName": p.name} if p.name else {})
                              for p in details.attendees]
    if details.location or details.video_link:
        event["location"] = details.location or details.video_link
    description = []
    if details.video_link and details.location:
        description.append(f"Video link: {details.video_link}")
    if details.phone:
        description.append(f"Phone: {details.phone}")
    if description:
        event["description"] = "\n".join(description)
    # Private extended properties are visible only on the user's own copy of the event.
    event["extendedProperties"] = {"private": {"fixtureThreadId": thread_id}}
    return event
