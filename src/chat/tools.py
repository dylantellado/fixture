"""The chat's tools: plain Python that looks things up and computes times from the request.

Gemini only chooses which tool to call and with what arguments; every fact in a
tool result comes from here. Each tool returns a ToolResult:
    data     the JSON the model sees (dates and times already written out by code)
    sources  what the web app can show under the reply (kind, id, title, detail)

Tools per mode (README "Data contract" → "Chat"):
    demo     search_emails (the api's POST /search for the request's mailbox)
    account  search_emails (keyword scoring over the request's emails), list_events,
             find_free_times, scheduling_threads

find_free_times uses identical copies of the drafter's rules.py, tiers.py, slots.py
and rules/default_rules.json (test_rules_copies.py fails if they drift), so the chat,
the drafter and the tracker judge every time the same way. A busy event is never free.
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

from pydantic import ValidationError

import slots
import tiers
from api_client import SearchApi, UnknownMailbox
from rules import describe, rules_for
from schemas import ChatRequest, Source

MAX_RANGE_DAYS = 31        # list_events and find_free_times look at most this many days at once
MAX_EVENTS = 40            # events returned per call
MAX_WINDOWS = 20           # free windows returned per call
MAX_TEXT_CHARS = 1500      # email text per result (demo search)
MAX_SNIPPET_CHARS = 500    # email snippet per result (account search)

# What each thread stage means, in the words the dashboard uses.
STAGE_WORDS = {
    "waiting_on_me": "waiting on you", "waiting_on_them": "waiting on them", "stalled": "stalled",
    "time_agreed": "time agreed", "booked": "booked", "completed": "completed", "cancelled": "cancelled",
    "needs_review": "needs review", "not_scheduling": "not scheduling",
}

# Small words that would match almost every email in keyword search.
STOPWORDS = {
    "the", "and", "for", "with", "from", "about", "what", "when", "where", "who", "which", "that", "this",
    "have", "has", "had", "are", "was", "were", "you", "your", "my", "mine", "any", "did", "does", "do",
    "email", "emails", "mail", "message", "messages", "inbox", "me", "is", "it", "its", "of", "on", "in",
    "to", "a", "an", "at", "or", "be", "can", "there", "their", "they", "get", "got", "send", "sent",
}

DATE_ARG = {"type": "string", "description": "A date as YYYY-MM-DD, in the user's time zone."}

DECLARATIONS = {
    "search_emails": {
        "name": "search_emails",
        "description": "Search the user's emails. Returns the best matching emails with sender, date, subject "
                       "and text. Use it for anything the emails might say (who, what, when was agreed).",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "What to look for, in a few words."},
            "k": {"type": "integer", "minimum": 1, "maximum": 5, "description": "How many emails (1-5)."},
        }, "required": ["query"]},
    },
    "list_events": {
        "name": "list_events",
        "description": "List the events on the user's calendar from start_date to end_date (inclusive, "
                       "at most 31 days).",
        "parameters": {"type": "object", "properties": {"start_date": DATE_ARG, "end_date": DATE_ARG},
                       "required": ["start_date", "end_date"]},
    },
    "find_free_times": {
        "name": "find_free_times",
        "description": "Find when the user is free for a meeting between start_date and end_date (inclusive), "
                       "following their rules (hours, buffers, notice, how far ahead). Returns free windows "
                       "and a few suggested slots, computed in code.",
        "parameters": {"type": "object", "properties": {
            "start_date": DATE_ARG, "end_date": DATE_ARG,
            "minutes": {"type": "integer", "minimum": 10, "maximum": 240,
                        "description": "Meeting length in minutes (default: the user's usual length)."},
        }, "required": ["start_date", "end_date"]},
    },
    "scheduling_threads": {
        "name": "scheduling_threads",
        "description": "List the scheduling threads Fixture is following for the user: subject, who it's "
                       "with, where it stands, and the agreed time if there is one.",
        "parameters": {"type": "object", "properties": {
            "stage": {"type": "string", "enum": list(STAGE_WORDS),
                      "description": "Only threads at this stage (optional)."},
        }},
    },
}

TOOLS_BY_MODE = {
    "demo": ["search_emails"],
    "account": ["search_emails", "list_events", "find_free_times", "scheduling_threads"],
}


class ToolError(Exception):
    """Bad arguments from the model. The message goes back to the model, never to logs."""


@dataclass
class ToolResult:
    data: dict
    sources: list[Source] = field(default_factory=list)
    error: bool = False


# --- Formatting (code writes every date and time the model sees) -----------------------------


def day_label(moment: datetime) -> str:
    """'Thu, Dec 3'."""
    return f"{moment:%a}, {moment:%b} {moment.day}"


def when_label(start: datetime, end: datetime, tz: ZoneInfo) -> str:
    """'Thu, Dec 3, 2:00–3:00 PM EST' (the drafter's format)."""
    return slots.format_interval(slots.Interval(slots.to_utc(start), slots.to_utc(end)), tz)


def email_date(value: str, tz: ZoneInfo) -> datetime | None:
    """An email's date (ISO 8601 or a Date header) in the user's zone, or None if unreadable."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(tz)


def email_when(value: str, tz: ZoneInfo) -> str:
    """'Tue, Oct 13, 9:12 AM', or the raw value if it can't be read."""
    moment = email_date(value, tz)
    return f"{day_label(moment)}, {slots.clock(moment)}" if moment else value


def sender_name(sender: str) -> str:
    """'Jordan Lee <x@example.com>' -> 'Jordan Lee'."""
    name = sender.split("<")[0].strip().strip('"')
    return name or sender.strip("<> ")


# --- Arguments ---------------------------------------------------------------------------------


def date_arg(args: dict, name: str) -> date:
    try:
        return date.fromisoformat(str(args.get(name, "")).strip())
    except ValueError:
        raise ToolError(f"{name} must be a date as YYYY-MM-DD")


def date_range(args: dict, tz: ZoneInfo) -> tuple[date, date, datetime, datetime]:
    """(first day, last day, start, end): the local days as aware datetimes, end exclusive."""
    first, last = date_arg(args, "start_date"), date_arg(args, "end_date")
    if last < first:
        raise ToolError("end_date is before start_date")
    if (last - first).days >= MAX_RANGE_DAYS:
        raise ToolError(f"ask for at most {MAX_RANGE_DAYS} days at a time")
    start = datetime.combine(first, time(0), tzinfo=tz)
    end = datetime.combine(last + timedelta(days=1), time(0), tzinfo=tz)
    return first, last, start, end


def int_arg(args: dict, name: str, default: int, low: int, high: int) -> int:
    value = args.get(name)
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be a whole number")
    return max(low, min(high, number))


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 2 and w not in STOPWORDS}


# --- The tools ---------------------------------------------------------------------------------


class Toolbox:
    """The tools for one request. run(name, args) never raises for bad arguments: the error
    goes back to the model as the tool's result. ApiUnavailable (demo search) does raise."""

    def __init__(self, request: ChatRequest, search_api: SearchApi | None):
        self.request = request
        self.search_api = search_api
        self.tz = ZoneInfo(request.user.timezone)
        self.now = request.now.astimezone(self.tz)
        self.names = TOOLS_BY_MODE[request.mode]

    def declarations(self) -> list[dict]:
        return [DECLARATIONS[name] for name in self.names]

    def run(self, name: str, args: dict) -> ToolResult:
        if name not in self.names:
            return ToolResult({"error": f"no tool named {name!r} here; use one of {self.names}"}, error=True)
        try:
            return getattr(self, name)(args or {})
        except ToolError as error:
            return ToolResult({"error": str(error)}, error=True)

    # search_emails ---------------------------------------------------------------------------

    def search_emails(self, args: dict) -> ToolResult:
        query = str(args.get("query") or "").strip()[:300]
        if not query:
            raise ToolError("query can't be empty")
        k = int_arg(args, "k", 3, 1, 5)
        found = self._search_demo(query, k) if self.request.mode == "demo" else self._search_inbox(query, k)
        data = {"query": query, "count": len(found), "emails": [e["for_model"] for e in found]}
        if not found:
            data["note"] = "No emails matched."
        return ToolResult(data, [e["source"] for e in found])

    def _search_demo(self, query: str, k: int) -> list[dict]:
        try:
            results = self.search_api.search(self.request.mailbox, query, k)
        except UnknownMailbox:
            raise ToolError("this demo mailbox doesn't exist")
        found = []
        for result in results[:k]:
            meta = result.get("metadata") or {}
            sender, when = str(meta.get("sender", "")), email_when(str(meta.get("timestamp", "")), self.tz)
            subject = str(meta.get("subject", ""))
            found.append({
                "for_model": {"from": sender, "date": when, "subject": subject,
                              "text": str(result.get("text", ""))[:MAX_TEXT_CHARS]},
                "source": Source(kind="email", id=str(meta.get("message_id", "")) or None,
                                 thread_id=str(meta.get("thread_id", "")) or None, title=subject or "(no subject)",
                                 detail=f"From: {sender_name(sender)} · {when}"),
            })
        return found

    def _search_inbox(self, query: str, k: int) -> list[dict]:
        """Simple keyword scoring: a query word in the subject counts 2, in the sender or snippet 1.
        Ties go to the newer email (the inbox is sent newest first, so earlier in the list)."""
        query_words = words(query)
        scored = []
        for position, email in enumerate(self.request.emails or []):
            subject, other = words(email.subject), words(f"{email.from_} {email.snippet}")
            score = sum(2 * (w in subject) + (w in other) for w in query_words)
            if score:
                scored.append((-score, position, email))
        found = []
        for _, _, email in sorted(scored, key=lambda item: item[:2])[:k]:
            when = email_when(email.date, self.tz)
            found.append({
                "for_model": {"from": email.from_, "date": when, "subject": email.subject,
                              "text": email.snippet[:MAX_SNIPPET_CHARS], "label": email.label},
                "source": Source(kind="email", id=email.id, thread_id=email.thread_id or None,
                                 title=email.subject or "(no subject)",
                                 detail=f"From: {sender_name(email.from_)} · {when}"),
            })
        return found

    # list_events -----------------------------------------------------------------------------

    def list_events(self, args: dict) -> ToolResult:
        first, last, start, end = date_range(args, self.tz)
        events = sorted((e for e in self.request.schedule.events if e.start < end and e.end > start),
                        key=lambda e: e.start)
        shown = events[:MAX_EVENTS]
        items = [{"title": e.title or "(busy)", "when": when_label(e.start, e.end, self.tz)} for e in shown]
        data = {"from": day_label(start), "to": day_label(datetime.combine(last, time(0), tzinfo=self.tz)),
                "count": len(events), "events": items}
        if len(events) > len(shown):
            data["note"] = f"Only the first {len(shown)} events are listed."
        if not events:
            data["note"] = "No events in this range."
        sources = [Source(kind="event", title=i["title"], detail=i["when"]) for i in items]
        return ToolResult(data, sources)

    # find_free_times -------------------------------------------------------------------------

    def find_free_times(self, args: dict) -> ToolResult:
        first, last, start, end = date_range(args, self.tz)
        schedule = self.request.schedule
        try:
            rules = rules_for("", schedule.rules)
        except ValidationError:
            raise ToolError("the user's saved rules aren't valid, so free times can't be computed; "
                            "tell them to check Settings")
        minutes = int_arg(args, "minutes", rules.default_meeting_minutes, 10, 240)
        busy = [(e.start, e.end, "") for e in schedule.events]
        titled = [(e.start, e.end, e.title, "") for e in schedule.events]
        cal, _, _ = tiers.build_calendar(busy, titled, rules, self.now, self.tz, schedule.busy_until)

        # Free windows (any meeting of this length inside one is allowed), cut to the asked days.
        windows = []
        for window in slots.free_windows(cal, minutes):
            piece = slots.Interval(max(window.start, slots.to_utc(start)), min(window.end, slots.to_utc(end)))
            if piece.minutes >= minutes:
                windows.append(piece)
        in_range = [s for s in slots.free_slots(cal, minutes) if start <= s.start and s.end <= end]
        suggested = slots.pick_candidates(in_range, self.tz)

        shown = windows[:MAX_WINDOWS]
        earliest = cal.earliest.astimezone(self.tz)
        data = {
            "from": day_label(start), "to": day_label(datetime.combine(last, time(0), tzinfo=self.tz)),
            "meeting_minutes": minutes,
            "rules": describe(rules),
            "free_windows": [slots.format_interval(w, self.tz) for w in shown],
            "suggested_slots": [slots.format_interval(s, self.tz) for s in suggested],
            # The notice period: nothing earlier is offered.
            "earliest_allowed_start": f"{day_label(earliest)}, {slots.clock(earliest)}",
            "last_day_checked": day_label(cal.horizon_end.astimezone(self.tz)),
        }
        if not windows:
            data["note"] = "No free time in this range that follows the user's rules."
        elif len(windows) > len(shown):
            data["note"] = f"Only the first {len(shown)} free windows are listed."
        sources = [Source(kind="free_time", title=slots.format_interval(w, self.tz),
                          detail=f"Free for a {minutes}-minute meeting") for w in shown]
        return ToolResult(data, sources)

    # scheduling_threads ----------------------------------------------------------------------

    def scheduling_threads(self, args: dict) -> ToolResult:
        stage = args.get("stage") or None
        if stage is not None and stage not in STAGE_WORDS:
            raise ToolError(f"stage must be one of {list(STAGE_WORDS)}")
        threads = [t for t in self.request.schedule.threads if stage is None or t.stage == stage]
        items, sources = [], []
        for thread in threads[:MAX_EVENTS]:
            words_for_stage = STAGE_WORDS.get(thread.stage, thread.stage or "unknown")
            item = {"subject": thread.subject, "with": thread.with_, "stage": words_for_stage}
            detail = f"With {thread.with_ or 'unknown'} · {words_for_stage}"
            if thread.agreed_start and thread.agreed_end:
                item["agreed_time"] = when_label(thread.agreed_start, thread.agreed_end, self.tz)
                detail += f" · {item['agreed_time']}"
            items.append(item)
            sources.append(Source(kind="thread", id=thread.thread_id, thread_id=thread.thread_id,
                                  title=thread.subject or "(no subject)", detail=detail))
        data = {"count": len(threads), "threads": items}
        if not threads:
            data["note"] = "No scheduling threads" + (f" at stage {stage}." if stage else ".")
        return ToolResult(data, sources)
