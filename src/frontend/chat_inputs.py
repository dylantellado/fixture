"""Build the chat service's request (README.md, Data contract → Chat), and shape its answer for the browser.

Two modes:
  demo     anyone, no sign-in. One fake demo mailbox from the api's GET /users
           (the first, unless the browser picked one). The chat service searches
           it through the api itself, so schedule and emails are null.
  account  the signed-in user. Everything is read here, read-only, for this one
           request, as draft_inputs.py and track_inputs.py do for the drafter and
           the tracker:
             schedule.events     busy events with titles for the user's booking
                                 horizon (their rules, else the drafter's default),
                                 across the checked calendars, plus free/busy time
                                 no event explains (titled "(busy)")
             schedule.busy_until how far ahead the calendar was read
             schedule.rules      the user's saved rules, or {} for the defaults
             schedule.threads    the threads Fixture tracks (tracking_store), with
                                 the subject and the other person read live from Gmail
             emails              up to 50 recent inbox emails (headers and Gmail's
                                 snippet, no bodies), with the cached label if any

Calendar and Gmail are read at the same time, and what was read is kept in memory for
ACCOUNT_CACHE_SECONDS, so a follow-up question doesn't wait for Google again (never on disk;
forget() drops it, and signing out calls it). Nothing here is stored, and nothing is written to Google. Logs (in main.py) hold
the mode, counts, statuses and timing only: never message text, email text,
subjects, names, addresses or event titles.
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from googleapiclient.errors import HttpError

import api_client
import draft_inputs
import google_data
import thread_tracking
import track_inputs
from classification_cache import ClassificationCache
from tracking_store import TrackingStore

MAX_MESSAGES = 20  # the contract's limit: only the newest are sent
MAX_EMAILS = 50
# How long one user's calendar, inbox and threads are reused between questions (in memory only).
ACCOUNT_CACHE_SECONDS = 120
MAX_THREADS = 50
# The demo mailboxes are fictional students on US Eastern time (docs/data/corpus_notes.md).
DEMO_TIMEZONE = "America/New_York"
# Stages the chat can talk about; "not_scheduling" threads aren't scheduling threads.
SKIPPED_STAGES = {None, "not_scheduling"}


class NoMailboxes(Exception):
    """The api answered, but no demo mailbox is indexed yet."""


class UnknownMailbox(Exception):
    """The browser asked for a demo mailbox the api doesn't list."""


def now_in(timezone_name: str) -> str:
    """The current time in that IANA time zone (UTC if it's unknown), ISO 8601 with its offset."""
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    return datetime.now(zone).isoformat(timespec="seconds")


def recent_messages(messages: list[dict]) -> list[dict]:
    """The newest MAX_MESSAGES messages, as {"role", "content"} only."""
    return [{"role": m["role"], "content": m["content"]} for m in messages[-MAX_MESSAGES:]]


# --- Demo mode -------------------------------------------------------------------------------


def demo_payload(messages: list[dict], mailbox: str | None) -> dict:
    """The request for a demo mailbox (the first one if mailbox is None).

    Raises api_client.ApiUnavailable / ApiError (GET /users failed), NoMailboxes or UnknownMailbox.
    """
    users = api_client.list_users()
    if not users:
        raise NoMailboxes()
    chosen = next((u for u in users if u["user_id"] == mailbox), None) if mailbox else users[0]
    if chosen is None:
        raise UnknownMailbox()
    return {
        "mode": "demo",
        "messages": recent_messages(messages),
        "now": now_in(DEMO_TIMEZONE),
        # The api lists names, not addresses; this placeholder is fake, like the mailbox.
        "user": {"name": chosen.get("name") or chosen["user_id"], "email": f"{chosen['user_id']}@demo.example",
                 "timezone": DEMO_TIMEZONE},
        "mailbox": chosen["user_id"],
        "schedule": None,
        "emails": None,
    }


# --- Account mode ----------------------------------------------------------------------------


def schedule_events(calendar: dict) -> list[dict]:
    """Busy events as {"start", "end", "title"}, soonest first, including free/busy time no event explains."""
    blocks = track_inputs.busy_blocks(calendar)
    events = [{"start": b["start"], "end": b["end"], "title": b.get("title") or "(busy)"} for b in blocks]
    return sorted(events, key=lambda e: datetime.fromisoformat(e["start"]))


def inbox_emails(creds, cache: ClassificationCache, user_email: str,
                 timezone_name: str) -> tuple[list[dict], list[dict]]:
    """Up to MAX_EMAILS recent inbox emails in the contract's format, with the cached label when there is one.

    Returns (the emails for the chat service, google_data's dicts for the same emails).
    """
    return shape_emails(google_data.fetch_emails(creds, MAX_EMAILS), cache, user_email, timezone_name)


def shape_emails(emails: list[dict], cache: ClassificationCache, user_email: str,
                 timezone_name: str) -> tuple[list[dict], list[dict]]:
    """inbox_emails() for emails google_data already read."""
    labels = track_inputs.cached_labels(cache, user_email, [e["id"] for e in emails])
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    shaped = []
    for e in emails:
        sender = f"{e['sender']} <{e['address']}>" if e["address"] and e["sender"] != e["address"] else e["sender"]
        received = e.get("received", "")
        if received and zone:
            received = datetime.fromisoformat(received).astimezone(zone).isoformat()
        item = {"id": e["id"], "thread_id": e["thread_id"], "from": sender, "date": received,
                "subject": e["subject"], "snippet": e["snippet"]}
        if e["id"] in labels:
            item["label"] = labels[e["id"]]["label"]
        shaped.append(item)
    return shaped, emails


def tracked_threads(creds, tracking: TrackingStore, user_email: str, known: dict[str, dict]) -> list[dict]:
    """The threads Fixture tracks, in the contract's format.

    The store holds ids, stages and agreed times only; the subject and the other
    person come from the thread's newest message (known: format_email dicts by
    id, from the inbox; the rest are read from Gmail).
    """
    rows = []
    for row in tracking.threads(user_email, MAX_THREADS):
        stage = thread_tracking.shown_stage(row)
        if stage not in SKIPPED_STAGES:
            rows.append((row, stage))
    missing = list({r["last_message_id"] for r, _ in rows if r["last_message_id"]} - set(known))
    if missing:
        try:
            known = {**known, **google_data.fetch_email_headers(creds, missing)}
        except HttpError:
            pass  # the threads still go, without subjects
    threads = []
    for row, stage in rows:
        header = known.get(row["last_message_id"] or "", {})
        # The newest message may be the user's own; then the other person isn't known from it.
        other = header.get("sender", "") if header.get("address", "").lower() != user_email.lower() else ""
        threads.append({"thread_id": row["thread_id"], "subject": header.get("subject", ""), "with": other,
                        "stage": stage, "agreed_start": row["meeting_start"], "agreed_end": row["meeting_end"]})
    return threads


def account_payload(creds, cache: ClassificationCache, tracking: TrackingStore, user: dict, messages: list[dict],
                    user_rules: dict | None) -> dict:
    """The request for the signed-in user. user is {"name", "email"}; user_rules their saved rules (None: defaults).

    Read-only Google calls. Raises googleapiclient's HttpError.
    """
    calendar, emails, threads = account_context(creds, cache, tracking, user["email"], user_rules)
    timezone_name = calendar["timezone"]
    return {
        "mode": "account",
        "messages": recent_messages(messages),
        "now": now_in(timezone_name),
        "user": {"name": user.get("name") or "", "email": user["email"], "timezone": timezone_name},
        "mailbox": None,
        "schedule": {
            "events": schedule_events(calendar),
            "busy_until": calendar["busy_until"],
            "rules": user_rules or {},
            "threads": threads,
        },
        "emails": emails,
    }


_recent: dict[str, tuple[float, str, tuple]] = {}  # account -> (expires at, rules key, (calendar, emails, threads))
_recent_lock = threading.Lock()


def account_context(creds, cache: ClassificationCache, tracking: TrackingStore, user_email: str,
                    user_rules: dict | None) -> tuple[dict, list[dict], list[dict]]:
    """(calendar, emails, threads) for one user: reused for ACCOUNT_CACHE_SECONDS if their rules
    didn't change, else read again, Calendar and Gmail at the same time."""
    rules_key = json.dumps(user_rules or {}, sort_keys=True)
    with _recent_lock:
        hit = _recent.get(user_email)
    if hit and hit[0] > time.monotonic() and hit[1] == rules_key:
        return hit[2]
    with ThreadPoolExecutor(max_workers=2) as pool:
        calendar_job = pool.submit(google_data.fetch_calendar_context, creds, draft_inputs.busy_days(user_rules))
        emails_job = pool.submit(google_data.fetch_emails, creds, MAX_EMAILS)
        calendar, raw_emails = calendar_job.result(), emails_job.result()
    emails, raw_emails = shape_emails(raw_emails, cache, user_email, calendar["timezone"])
    threads = tracked_threads(creds, tracking, user_email, {e["id"]: e for e in raw_emails})
    context = (calendar, emails, threads)
    with _recent_lock:
        _recent[user_email] = (time.monotonic() + ACCOUNT_CACHE_SECONDS, rules_key, context)
    return context


def forget(user_email: str) -> None:
    """Drop what account_context() kept for this user (signing out)."""
    with _recent_lock:
        _recent.pop(user_email, None)


# --- The answer, for the browser ------------------------------------------------------------

GMAIL_THREAD_URL = "https://mail.google.com/mail/u/0/#all/{}"
SOURCE_KINDS = {"email", "event", "free_time", "thread"}


def shown_answer(answer: dict, mode: str) -> dict:
    """The chat service's answer with only the fields the page uses.

    In account mode, email and thread sources get a Gmail link (only for a plain
    Gmail thread id, so a link can't point anywhere else).
    """
    sources = []
    for s in answer.get("sources") or []:
        if not isinstance(s, dict):
            continue
        source = {"kind": s.get("kind") if s.get("kind") in SOURCE_KINDS else "email",
                  "title": str(s.get("title") or ""), "detail": str(s.get("detail") or "")}
        thread_id = str(s.get("thread_id") or "")
        if mode == "account" and source["kind"] in ("email", "thread") and thread_id and \
                thread_id.replace("-", "").replace("_", "").isalnum() and len(thread_id) <= 64:
            source["url"] = GMAIL_THREAD_URL.format(thread_id)
        sources.append(source)
    return {"reply": str(answer.get("reply") or ""), "sources": sources,
            "tools_used": [str(t) for t in answer.get("tools_used") or []],
            "grounded": bool(answer.get("grounded"))}
