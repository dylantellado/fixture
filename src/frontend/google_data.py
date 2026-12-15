"""Fetch Calendar and Gmail data (read-only) and format it for display.

The fetch_* functions call Google. The format_* helpers are plain
functions with no network calls, so they are easy to test. Nothing here
writes to Google: Gmail drafts are created only in gmail_writer.py.
"""

import base64
import html
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Words and phrases that suggest an email is about scheduling a meeting.
# Matching is case-insensitive and on whole words. Edit this list to tune the detector.
SCHEDULING_KEYWORDS = [
    "availability",
    "available",
    "schedule",
    "reschedule",
    "meeting",
    "meet",
    "coffee chat",
    "call",
    "interview",
    "invitation",
    "calendar invite",
    "time to connect",
    "catch up",
    "time slot",
    "free to",
    "zoom",
]


def fetch_profile(creds: Credentials) -> dict:
    """Return the signed-in user's name, email, and picture URL."""
    info = build("oauth2", "v2", credentials=creds).userinfo().get().execute()
    return {
        "name": info.get("name") or info.get("email", ""),
        "email": info.get("email", ""),
        "picture": info.get("picture"),
    }


# Google's endpoint for revoking an app's access (OAuth 2.0 token revocation).
REVOKE_URL = "https://oauth2.googleapis.com/revoke"


def revoke_access(creds: Credentials) -> bool:
    """Remove Fixture's access to this Google account ("Delete my data"). True if Google confirmed.

    Revoking the refresh token (or the access token, if there's none) revokes the whole grant,
    as if the user removed Fixture at myaccount.google.com/connections. Never raises: deleting
    the user's data goes ahead either way, and the page then tells them where to remove access.
    """
    token = creds.refresh_token or creds.token
    if not token:
        return False
    try:
        response = requests.post(REVOKE_URL, data={"token": token}, timeout=10,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    except requests.RequestException:
        return False
    return response.status_code == 200


def fetch_events(creds: Credentials, limit: int = 10) -> dict:
    """Return the next upcoming events across every calendar the user has checked.

    "Checked" means ticked in Google Calendar's sidebar (My calendars and
    Other calendars); the API reports that as selected=True.

    Returns {"items": [...], "calendars": [...], "skipped": [...], "timezone": ...}, where
    calendars are the ones shown, skipped are names we couldn't read, and timezone is the
    primary calendar's time zone (an IANA name, or None if Google didn't say).
    """
    service = build("calendar", "v3", credentials=creds)
    listed = service.calendarList().list().execute().get("items", [])
    calendars = [c for c in listed if c.get("selected")]
    primary_zone = next((c.get("timeZone") for c in listed if c.get("primary")), None)

    now = datetime.now(timezone.utc).isoformat()

    def read(cal: dict) -> list[dict] | None:
        """One calendar's next events, or None if it can't be read. Runs in its own thread with its
        own client (Google's HTTP client isn't thread-safe)."""
        try:
            return (
                build("calendar", "v3", credentials=creds).events()
                .list(
                    calendarId=cal["id"],
                    timeMin=now,
                    maxResults=limit,
                    singleEvents=True,  # expand recurring events into individual ones
                    orderBy="startTime",
                )
                .execute()
                .get("items", [])
            )
        except HttpError:
            return None

    # Free/busy-only calendars share busy times but no event details, so they aren't read.
    readable = [c for c in calendars if c.get("accessRole") != "freeBusyReader"]
    with ThreadPoolExecutor(max_workers=5) as pool:  # all calendars at once, not one after another
        results = dict(zip((c["id"] for c in readable), pool.map(read, readable)))

    events, shown, skipped = [], [], []
    for cal in calendars:  # the user's calendar order, as before
        info = {
            "name": "Primary" if cal.get("primary") else cal.get("summaryOverride") or cal.get("summary", ""),
            "color": cal.get("backgroundColor", "#888888"),
        }
        found = results.get(cal["id"])
        if found is None:
            skipped.append(info["name"])
            continue
        shown.append(info)
        events += [(e, info) for e in found]

    # Merge all calendars by start time, dropping events that appear on more than one.
    events.sort(key=lambda pair: event_start(pair[0]))
    seen, items = set(), []
    for event, info in events:
        key = (event.get("iCalUID", event.get("id")), event_start(event))
        if key in seen:
            continue
        seen.add(key)
        items.append(format_event(event, info))
        if len(items) == limit:
            break

    return {"items": items, "calendars": shown, "skipped": skipped, "timezone": primary_zone}


def fetch_emails(creds: Credentials, limit: int = 20) -> list[dict]:
    """Return the most recent inbox messages (headers and Gmail's short snippet, no bodies)."""
    service = build("gmail", "v1", credentials=creds)
    listing = (
        service.users().messages().list(userId="me", labelIds=["INBOX"], maxResults=limit).execute()
    )

    # Read the emails in parallel ("metadata": headers and snippet only, never the body).
    ids = [item["id"] for item in listing.get("messages", [])]
    found = fetch_email_headers(creds, ids, missing_ok=False)
    # Newest first by when Gmail received each one: Gmail's list order isn't strictly by time.
    # (sorted() is stable, so emails received at the same moment keep Gmail's order.)
    return sorted((found[i] for i in ids), key=lambda m: m["received_ms"], reverse=True)


def fetch_thread(creds: Credentials, thread_id: str) -> list[dict]:
    """Return every message in a Gmail thread, oldest first, with its plain-text body.

    Read-only (gmail.readonly). Drafts are skipped. Used only to send the thread
    to the classifier and the drafter; the text is never logged or saved.

    Builds its own Gmail client, because the web app calls this from several
    threads at once and a client must not be shared between threads.
    """
    return fetch_thread_and_drafts(creds, thread_id)[0]


def fetch_thread_and_drafts(creds: Credentials, thread_id: str) -> tuple[list[dict], list[str]]:
    """The thread's messages (as fetch_thread returns them) and the Gmail message ids of any drafts in it.

    The auto-drafter uses the second list to never add a draft to a thread that
    already has one (the user's or Fixture's).
    """
    service = build("gmail", "v1", credentials=creds)
    thread = service.users().threads().get(userId="me", id=thread_id, format="full").execute()
    messages = thread.get("messages", [])
    drafts = [m.get("id", "") for m in messages if "DRAFT" in m.get("labelIds", [])]
    return [format_thread_message(m) for m in messages if "DRAFT" not in m.get("labelIds", [])], drafts


def fetch_thread_message_ids(creds: Credentials, thread_id: str) -> list[str]:
    """The ids of a thread's messages (not drafts), oldest first. Cheap: no headers or bodies.

    The tracker step uses it to see whether a tracked thread got a new message.
    """
    service = build("gmail", "v1", credentials=creds)
    thread = service.users().threads().get(userId="me", id=thread_id, format="minimal").execute()
    return [m.get("id", "") for m in thread.get("messages", []) if "DRAFT" not in m.get("labelIds", [])]


def fetch_inbox_since(creds: Credentials, after: datetime, limit: int = 50) -> list[dict]:
    """Inbox messages received after `after`, newest first: [{"id", "thread_id"}] (ids only)."""
    service = build("gmail", "v1", credentials=creds)
    listing = service.users().messages().list(
        userId="me", labelIds=["INBOX"], q=f"after:{int(after.timestamp())}", maxResults=limit).execute()
    return [{"id": m["id"], "thread_id": m["threadId"]} for m in listing.get("messages", [])]


def fetch_email_headers(creds: Credentials, message_ids: list[str], missing_ok: bool = True) -> dict[str, dict]:
    """format_email() for each id (headers and snippet, no body), read in parallel. Missing ids are left
    out; with missing_ok=False a Gmail error is raised instead (as the dashboard's inbox expects)."""

    def read(message_id: str) -> dict | None:
        service = build("gmail", "v1", credentials=creds)  # one client per thread
        try:
            message = service.users().messages().get(userId="me", id=message_id, format="metadata",
                                                     metadataHeaders=["From", "To", "Subject"]).execute()
        except HttpError:
            if not missing_ok:
                raise
            return None
        return format_email(message)

    with ThreadPoolExecutor(max_workers=10) as pool:  # the dashboard's 20 emails in about two rounds
        found = list(pool.map(read, message_ids))
    return {m["id"]: m for m in found if m}


def replied_to(creds: Credentials, messages: list[dict]) -> set[str]:
    """The ids of the given messages that the user has already answered: their thread holds a message
    the user sent after them. messages are dicts with "id" and "thread_id".

    Reads each thread once with format="minimal" (ids, labels and dates only, never text), in parallel.
    A thread Gmail can't read counts as not replied, so nothing is hidden by mistake.
    """
    by_thread: dict[str, list[str]] = {}
    for m in messages:
        by_thread.setdefault(m["thread_id"], []).append(m["id"])

    def read(thread_id: str) -> set[str]:
        service = build("gmail", "v1", credentials=creds)  # one client per thread
        try:
            thread = service.users().threads().get(userId="me", id=thread_id, format="minimal").execute()
        except HttpError:
            return set()
        received = {m.get("id"): int(m.get("internalDate", 0)) for m in thread.get("messages", [])
                    if "DRAFT" not in m.get("labelIds", [])}
        sent = [int(m.get("internalDate", 0)) for m in thread.get("messages", [])
                if "SENT" in m.get("labelIds", []) and "DRAFT" not in m.get("labelIds", [])]
        return {i for i in by_thread[thread_id] if i in received and any(t > received[i] for t in sent)}

    if not by_thread:
        return set()
    with ThreadPoolExecutor(max_workers=10) as pool:
        return set().union(*pool.map(read, list(by_thread)))


def fetch_calendar_context(creds: Credentials, days: int = 14) -> dict:
    """Busy times and events for the next `days` days, and the user's time zone, for drafting a
    reply (draft_inputs.py) and for tracking a thread (track_inputs.py).

    Read-only (calendar.readonly), across every calendar the user has checked
    (the same ones the dashboard shows, plus free/busy-only ones):
      busy    Calendar's free/busy query: start and end only. The authority on
              what's busy; every block is blocked whatever its tier.
      events  the same calendars' busy events: title (for tiers), event id,
              attendee and organizer addresses, and Fixture's private marker
              (extendedProperties.private.fixtureThreadId) so the tracker can
              tell that a meeting is already booked. No places or descriptions.
              The drafter gets the titles only (draft_inputs.drafter_event).
              Calendars shared as free/busy only have none; their busy times
              get the default tier.
    Each item carries a calendar label ("0", "1", ...: its position in the list,
    never the calendar id, which is often an email address).

    Returns {"busy": [{"start", "end", "calendar"}], "events": [{"start", "end",
    "title", "calendar", "event_id", "attendees", "fixture_thread_id"}],
    "busy_from", "busy_until", "timezone", "calendars": number read,
    "unreadable": [names]}.
    Times are ISO strings with offsets. Nothing here is logged or saved.
    """
    service = build("calendar", "v3", credentials=creds)
    calendars = [c for c in service.calendarList().list().execute().get("items", []) if c.get("selected")]
    timezone_name = service.calendars().get(calendarId="primary").execute().get("timeZone") or "UTC"
    labels = {c["id"]: str(i) for i, c in enumerate(calendars)}

    start = datetime.now(timezone.utc).replace(microsecond=0)
    end = start + timedelta(days=days)
    busy, unreadable, readable = [], [], []
    # One query covers at most 50 calendars.
    for first in range(0, len(calendars), 50):
        group = calendars[first:first + 50]
        result = service.freebusy().query(body={
            "timeMin": start.isoformat(), "timeMax": end.isoformat(),
            "items": [{"id": c["id"]} for c in group],
        }).execute()
        for cal in group:
            info = result.get("calendars", {}).get(cal["id"], {})
            if info.get("errors"):
                unreadable.append("Primary" if cal.get("primary") else cal.get("summaryOverride") or cal.get("summary", ""))
                continue
            readable.append(cal)
            busy += [{"start": b["start"], "end": b["end"], "calendar": labels[cal["id"]]} for b in info.get("busy", [])]

    events = []
    for cal in readable:
        if cal.get("accessRole") == "freeBusyReader":
            continue  # no titles to read; its busy times get the default tier
        try:
            events += [{**e, "calendar": labels[cal["id"]]}
                       for e in fetch_busy_events(service, cal["id"], start, end, timezone_name)]
        except HttpError:
            pass  # its busy times still count (from free/busy); they just get the default tier
    # The drafter takes up to MAX_EVENTS; past that, the soonest are kept (later busy times still
    # count, from free/busy, with the default tier).
    events = sorted(events, key=lambda e: e["start"])[:MAX_EVENTS]
    return {"busy": busy, "events": events, "busy_from": start.isoformat(),
            "busy_until": end.isoformat(), "timezone": timezone_name, "calendars": len(readable),
            "unreadable": unreadable}


MAX_EVENT_PAGES = 10  # up to 2,500 events per calendar
MAX_EVENTS = 5000  # in all: the drafter's limit (src/drafter/schemas.py)
MAX_TITLE_CHARS = 200
MAX_ATTENDEES = 200  # the tracker's limit per event
MAX_EVENT_ID_CHARS = 200
# The private extended property Fixture puts on the events it creates (calendar_writer.py):
# the Gmail thread id. Private properties are visible only on the user's own copy of the event.
FIXTURE_MARKER = "fixtureThreadId"


def fetch_busy_events(service, calendar_id: str, start: datetime, end: datetime, timezone_name: str) -> list[dict]:
    """One calendar's events that make the user busy, between start and end (busy_event's dicts)."""
    found, page_token = [], None
    for _ in range(MAX_EVENT_PAGES):
        result = service.events().list(
            calendarId=calendar_id, timeMin=start.isoformat(), timeMax=end.isoformat(), singleEvents=True,
            maxResults=250, pageToken=page_token,
            fields="items(id,summary,start,end,status,transparency,eventType,"
                   "attendees(email,self,responseStatus),organizer(email),extendedProperties(private)),"
                   "nextPageToken").execute()
        found += [e for e in (busy_event(item, timezone_name) for item in result.get("items", [])) if e]
        page_token = result.get("nextPageToken")
        if not page_token:
            break
    return found


def busy_event(event: dict, timezone_name: str) -> dict | None:
    """{"start", "end", "title", "event_id", "attendees", "fixture_thread_id"} for an event that
    makes the user busy, else None. attendees are lowercase addresses (attendees and organizer);
    fixture_thread_id is the private marker Fixture puts on events it creates ("" if none).

    Skipped, as Calendar's free/busy does: cancelled events, events marked
    "free" (transparent), events the user declined, and working-location
    markers. All-day events run from local midnight to midnight.
    """
    if event.get("status") == "cancelled" or event.get("transparency") == "transparent":
        return None
    if event.get("eventType") == "workingLocation":
        return None
    if any(a.get("self") and a.get("responseStatus") == "declined" for a in event.get("attendees", [])):
        return None
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc

    def moment(when: dict) -> str | None:
        if "dateTime" in when:
            return when["dateTime"]
        if "date" in when:
            return datetime.combine(date.fromisoformat(when["date"]), time(0), tzinfo=zone).isoformat()
        return None

    start, end = moment(event.get("start", {})), moment(event.get("end", {}))
    if not start or not end:
        return None
    people = [a.get("email", "") for a in event.get("attendees", [])] + [event.get("organizer", {}).get("email", "")]
    attendees = sorted({p.strip().lower() for p in people if "@" in p})[:MAX_ATTENDEES]
    marker = event.get("extendedProperties", {}).get("private", {}).get(FIXTURE_MARKER, "")
    return {"start": start, "end": end, "title": (event.get("summary") or "")[:MAX_TITLE_CHARS],
            "event_id": (event.get("id") or "")[:MAX_EVENT_ID_CHARS], "attendees": attendees,
            "fixture_thread_id": marker[:MAX_EVENT_ID_CHARS]}


# A plain email address, safe to put inside a Gmail search query.
SEARCHABLE_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def fetch_past_messages(creds: Credentials, address: str, exclude_thread_id: str, max_threads: int = 10,
                        per_thread: int = 5) -> list[dict]:
    """Recent messages exchanged with `address` in the user's other threads (read-only).

    Searches Gmail for the latest `max_threads` threads from or to that address,
    skips the current thread, and keeps the last `per_thread` messages of each
    that the address sent or received. Each message is a format_thread_message()
    dict plus "thread_id", newest thread first. Threads that can't be read are skipped.
    """
    if not SEARCHABLE_ADDRESS.fullmatch(address or ""):
        return []
    service = build("gmail", "v1", credentials=creds)
    listing = service.users().threads().list(
        userId="me", q=f'from:"{address}" OR to:"{address}"', maxResults=max_threads + 1).execute()
    thread_ids = [t["id"] for t in listing.get("threads", []) if t["id"] != exclude_thread_id][:max_threads]

    def read(thread_id: str) -> list[dict]:
        try:
            return fetch_thread(creds, thread_id)  # builds its own client: safe in parallel
        except HttpError:
            return []

    with ThreadPoolExecutor(max_workers=5) as pool:
        threads = list(pool.map(read, thread_ids))
    wanted = address.lower()
    messages = []
    for thread_id, thread in zip(thread_ids, threads):
        exchanged = [m for m in thread if m["address"] == wanted or wanted in m["to"].lower()]
        messages += [{**m, "thread_id": thread_id} for m in exchanged[-per_thread:]]
    return messages


def event_start(event: dict) -> datetime:
    """Start time of an event as a timezone-aware datetime, for sorting.

    All-day events count as starting at local midnight.
    """
    start = event.get("start", {})
    if "dateTime" in start:
        return datetime.fromisoformat(start["dateTime"])
    return datetime.fromisoformat(start["date"]).astimezone()


def format_event(event: dict, calendar: dict | None = None) -> dict:
    """Turn a Calendar API event into the fields the dashboard shows.

    calendar is {"name", "color"} for the calendar the event came from.
    """
    start = event.get("start", {})
    end = event.get("end", {})
    attendees = [a["email"] for a in event.get("attendees", []) if "email" in a]

    # All-day events only have "date"; timed events have "dateTime".
    if "dateTime" in start:
        start_dt = datetime.fromisoformat(start["dateTime"])
        end_dt = datetime.fromisoformat(end["dateTime"])
        day = format_day(start_dt.date())
        time = f"{format_time(start_dt)} – {format_time(end_dt)}"
    else:
        day = format_day(date.fromisoformat(start["date"]))
        time = "All day"

    return {
        "title": event.get("summary") or "(no title)",
        "day": day,
        "time": time,
        "attendees": attendees,
        "calendar": calendar,
    }


def format_email(message: dict) -> dict:
    """Turn a Gmail API message (metadata format) into the fields the dashboard shows."""
    headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
    name, address = parseaddr(headers.get("from", ""))
    to_name, to_address = (getaddresses([headers.get("to", "")]) or [("", "")])[0]  # the first recipient

    # internalDate is when Gmail received the message, in milliseconds since 1970. "date" here is
    # in the server's zone (UTC on GKE); the dashboard redoes it in the user's zone (localize_dates).
    received_ms = int(message.get("internalDate", 0) or 0)
    received = datetime.fromtimestamp(received_ms / 1000).astimezone()

    subject = headers.get("subject") or "(no subject)"
    # Gmail's snippet is a short plain-text preview, with HTML entities like &#39;.
    snippet = html.unescape(message.get("snippet", ""))

    return {
        "id": message.get("id", ""),
        "thread_id": message.get("threadId", ""),
        "sender": name or address or "(unknown sender)",
        "address": address,
        "subject": subject,
        "date": format_day(received.date()),
        "received": received.isoformat(),  # the full date and time (ISO 8601), e.g. for the chat service
        "received_ms": received_ms,
        "sent": "SENT" in message.get("labelIds", []),  # the user sent it
        "to": to_name or to_address,  # who it was to, for an email the user sent
        "unread": "UNREAD" in message.get("labelIds", []),
        "snippet": snippet,
        "scheduling_match": find_scheduling_keyword(f"{subject} {snippet}"),
    }


def localize_dates(emails: list[dict], zone_name: str | None, now: datetime | None = None) -> None:
    """Redo each email's "date" in the user's time zone (their calendar's): the time for today's
    emails ("7:42 PM"), "Yesterday", else the day ("Fri, Oct 9"), with the year if it isn't this
    one ("Dec 14, 2025"). Emails without received_ms keep theirs.

    format_email can't do this: it doesn't know the user's zone, and the server runs in UTC, so an
    email from this evening in New York would show as tomorrow.
    """
    try:
        zone = ZoneInfo(zone_name) if zone_name else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    if zone is None:
        return
    today = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    for email in emails:
        if not email.get("received_ms"):
            continue
        received = datetime.fromtimestamp(email["received_ms"] / 1000, timezone.utc).astimezone(zone)
        day = received.date()
        if day == today:
            email["date"] = format_time(received)
        elif day == today - timedelta(days=1):
            email["date"] = "Yesterday"
        elif day.year == today.year:
            email["date"] = format_day(day)
        else:
            email["date"] = f"{day:%b} {day.day}, {day.year}"  # an older year: "Dec 14, 2025"


def find_scheduling_keyword(text: str) -> str | None:
    """Return the first scheduling keyword found in text, or None.

    Returning the matched word (not just True/False) lets the dashboard
    show why an email was tagged.
    """
    for keyword in SCHEDULING_KEYWORDS:
        if re.search(rf"\b{re.escape(keyword)}\b", text, re.IGNORECASE):
            return keyword
    return None


def format_thread_message(message: dict) -> dict:
    """Turn a Gmail API message (full format) into what the classifier needs.

    The reply_* fields are the headers a reply needs (gmail_writer.py); like the
    rest, they are never logged or saved.
    """
    headers = {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}
    name, address = parseaddr(headers.get("from", ""))
    recipients = getaddresses([headers.get("to", ""), headers.get("cc", "")])
    return {
        "id": message.get("id", ""),
        "from": headers.get("from", ""),
        "sender_name": name,
        "address": address.lower(),
        "to": ", ".join(addr for _, addr in recipients if addr),
        "date": headers.get("date", ""),
        "subject": headers.get("subject", ""),
        "body": message_text(message.get("payload", {})) or html.unescape(message.get("snippet", "")),
        "sent": "SENT" in message.get("labelIds", []),
        "received_ms": int(message.get("internalDate", 0) or 0),
        "reply_headers": {
            "message_id": headers.get("message-id", ""),
            "references": headers.get("references", ""),
            "reply_to": headers.get("reply-to", ""),
            "to": headers.get("to", ""),
            "cc": headers.get("cc", ""),
        },
    }


def message_text(payload: dict) -> str:
    """The plain-text body of a Gmail message payload.

    Uses the first text/plain part; if there is none, the first text/html part
    converted to text. Attachments are skipped.
    """
    plain = _find_part(payload, "text/plain")
    if plain is not None:
        return _decode(plain)
    rich = _find_part(payload, "text/html")
    return html_to_text(_decode(rich)) if rich is not None else ""


def _find_part(part: dict, mime_type: str) -> dict | None:
    """Depth-first search of a MIME tree for a non-attachment part of this type."""
    if part.get("mimeType") == mime_type and not part.get("filename") and part.get("body", {}).get("data"):
        return part
    for child in part.get("parts", []):
        found = _find_part(child, mime_type)
        if found is not None:
            return found
    return None


def _decode(part: dict) -> str:
    """Gmail sends part bodies as URL-safe base64. Use the part's charset if it names one."""
    data = part["body"]["data"]
    raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    headers = {h["name"].lower(): h["value"] for h in part.get("headers", [])}
    charset = re.search(r'charset="?([\w-]+)', headers.get("content-type", ""), re.IGNORECASE)
    try:
        return raw.decode(charset.group(1) if charset else "utf-8", errors="replace")
    except LookupError:  # an unknown charset name
        return raw.decode("utf-8", errors="replace")


class _TextExtractor(HTMLParser):
    """Collects the visible text of an HTML email, with line breaks at block tags."""

    BLOCK_TAGS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "blockquote", "table"}
    SKIP_TAGS = {"script", "style", "head", "title"}

    def __init__(self):
        super().__init__()
        self.parts, self.skipping = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self.skipping += 1
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS:
            self.skipping = max(0, self.skipping - 1)
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skipping:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    """Visible text of an HTML email (entities decoded, scripts and styles dropped)."""
    parser = _TextExtractor()
    parser.feed(markup)
    parser.close()
    text = "".join(parser.parts)
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def format_day(d: date) -> str:
    """Example: 'Fri, Oct 9'."""
    return f"{d:%a}, {d:%b} {d.day}"


def format_time(dt: datetime) -> str:
    """Example: '9:30 PM'."""
    return f"{dt.hour % 12 or 12}:{dt:%M} {dt:%p}"
