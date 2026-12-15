"""Follow the user's scheduling threads with the tracker (src/tracker), and add an agreed
meeting to their calendar only after they approve it.

In the background (auto_drafts.track_user, on every check of the background watcher),
track_threads() for one user:
  1. Finds threads to look at:
       - new: threads the auto-drafter handled whose email has a scheduling label (not
         "none"), and threads where the user sent Fixture's draft;
       - tracked: threads already followed that are still open (OPEN_STAGES), and any
         tracked thread the auto-drafter has seen a new email in.
  2. Tracks a thread (one /track call: maybe one Gemini call) when it's new, a message
     arrived since it was last tracked, the last try failed (up to MAX_ATTEMPTS), or
     REFRESH_HOURS passed for a stage that time alone can change (waiting on them ->
     stalled; an agreed time whose calendar may have changed). At most
     MAX_TRACK_PER_CHECK calls per user per check.
  3. Saves the stage in tracking_store (ids, stage, failed check names, the agreed time).
     Nothing is written to Google here: a "time agreed" thread waits for the user.

On the dashboard (main.py's /api/tracking/... endpoints):
  review()   tracks the thread again with fresh Gmail and Calendar data and returns what
             the dashboard shows. A ready event is held in memory (never on disk) for
             HOLD_MINUTES, under a fingerprint of its time, place and guests.
  approve()  adds the held event to the user's primary calendar, only if: the login has
             the calendar permission; the user approved the fingerprint they reviewed;
             they confirmed any rule warnings (notice, how far ahead); the thread has no
             Fixture event yet and nobody else is creating one (a database claim); and a
             last /track, with fresh data, still says the same time is agreed and allowed.
             calendar_writer.create_event() then adds it with no guests and
             sendUpdates="none", and refuses if the thread's event already exists.

Logs hold an account hash prefix, Gmail thread ids, stages and error types; never email
text, subjects, addresses, titles or times.
"""

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from googleapiclient.errors import HttpError

import calendar_writer
import google_data
import track_inputs
import tracker_client
from labels import LABELS
from classification_cache import account_key

log = logging.getLogger("fixture.tracking")

MAX_TRACK_PER_CHECK = 5  # /track calls per user per check (each may be a Gemini call)
MAX_OPEN_LOOKED_AT = 25  # open threads checked for new messages per check (a cheap Gmail call each)
MAX_ATTEMPTS = 3  # failures in a row before waiting for a new message
REFRESH_HOURS = 12
LOOKBACK = timedelta(days=7)  # auto-drafter activity looked at for new threads
HOLD_MINUTES = 15  # how long a reviewed event can be approved

SCHEDULING_LABELS = set(LABELS) - {"none"}
# Stages that can still change: looked at on every check. completed, cancelled and
# not_scheduling are looked at again only when the auto-drafter sees a new email in them.
OPEN_STAGES = {"waiting_on_me", "waiting_on_them", "stalled", "time_agreed", "needs_review", "booked"}
# Stages that time alone can change, so they're tracked again every REFRESH_HOURS.
REFRESH_STAGES = {"waiting_on_them", "time_agreed"}

# Shown on the dashboard. "completed" is also shown for a booked or agreed meeting whose time has passed.
STAGE_NAMES = {"waiting_on_me": "Waiting on you", "waiting_on_them": "Waiting on them", "stalled": "Stalled",
               "time_agreed": "Time agreed", "booked": "Booked", "needs_review": "Needs review",
               "completed": "Meeting passed", "cancelled": "Cancelled", "not_scheduling": "Not scheduling"}
# Why a thread needs review, by failed check name (Fixture's words; the tracker's details can quote emails).
CHECK_REASONS = {
    "time_offered": "Fixture couldn't find where this time was offered.",
    "acceptance_identifies_time": "The reply doesn't clearly pick one time.",
    "nothing_changed_after": "A later email changed or questioned the time.",
    "no_clash": "The agreed time overlaps something on your calendar.",
    "no_other_event_for_thread": "Fixture already added this meeting at another time; it may need moving.",
    "calendar_checked_that_far": "It's further ahead than Fixture reads your calendar.",
    "user_rules": "The agreed time breaks your rules (your hours or a buffer).",
}
ERROR_REASONS = {
    "tracker_down": "The tracker service couldn't be reached; Fixture will try again.",
    "google_error": "Couldn't read your Gmail or Calendar; Fixture will try again.",
    "tracker_error": "The tracker couldn't read this thread; Fixture will try again.",
    "thread_gone": "The thread is no longer in Gmail.",
}


def account_tag(email: str) -> str:
    """For logs: the first 8 characters of the account hash, never the address."""
    return account_key(email)[:8]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _user(stores, email: str) -> dict:
    profile = stores.credentials.load_profile(email) or {}
    # load_profile falls back to the address when Google gave no name; never use it as a name.
    return {"name": profile.get("name") if profile.get("name") != email else "", "email": email}


def _rules(stores, email: str) -> dict | None:
    return (stores.settings.rules(email) or {}).get("rules")


# --- Background tracking -------------------------------------------------------------------------


def threads_to_look_at(stores, email: str) -> list[str]:
    """Thread ids to look at this check: new ones first, then tracked ones, most recently changed first."""
    tracked = {row["thread_id"]: row for row in stores.tracking.threads(email, 500)}
    rows = stores.activity.updated_since(email, _now() - LOOKBACK)
    labels = track_inputs.cached_labels(stores.labels, email, [r["message_id"] for r in rows])
    new, touched = [], []
    for row in rows:
        thread_id = row["thread_id"]
        known = tracked.get(thread_id)
        if known is not None:
            if not known["tracked_at"] or row["updated_at"] > known["tracked_at"]:
                touched.append(thread_id)  # the auto-drafter saw something new in it
            continue
        label = labels.get(row["message_id"])
        if row["status"] == "sent" or (label and label["label"] in SCHEDULING_LABELS):
            new.append(thread_id)
    still_open = [t for t, row in tracked.items() if row["stage"] in OPEN_STAGES or row["stage"] is None]
    ordered = []
    for thread_id in new + touched + still_open[:MAX_OPEN_LOOKED_AT]:
        if thread_id not in ordered:
            ordered.append(thread_id)
    return ordered


def is_due(row: dict | None, message_ids: list[str], now: datetime) -> bool:
    """Should this thread be tracked again now? row is its tracking_store row (None if new)."""
    if row is None:
        return True
    if message_ids and message_ids[-1] != row["last_message_id"]:
        return True  # a new message
    if row["error_type"]:
        return row["attempts"] < MAX_ATTEMPTS
    if row["stage"] is None:
        return True
    if row["stage"] in REFRESH_STAGES and row["tracked_at"]:
        return now - datetime.fromisoformat(row["tracked_at"]) >= timedelta(hours=REFRESH_HOURS)
    return False


def track_one(stores, creds, email: str, thread_id: str, thread: list[dict] | None = None) -> dict | None:
    """Track one thread and save the result. Returns the tracker's answer, or None if it failed."""
    try:
        thread = thread if thread is not None else google_data.fetch_thread(creds, thread_id)
        result = track_inputs.request_track(creds, stores.labels, _user(stores, email), thread_id,
                                            _rules(stores, email), thread=thread)
    except tracker_client.TrackerUnavailable:
        error = "tracker_down"
    except HttpError as e:
        error = "thread_gone" if e.resp.status == 404 else "google_error"
    except LookupError:
        error = "thread_gone"
    else:
        ids = [m["id"] for m in thread]
        if result.get("status") == "ok" and result.get("stage"):
            stores.tracking.save_result(email, thread_id, ids, result)
            log.info("tracked account=%s thread_id=%s stage=%s next_step=%s decided_by=%s", account_tag(email),
                     thread_id, result["stage"], result.get("next_step"), result.get("decided_by"))
            return result
        stores.tracking.save_error(email, thread_id, "tracker_error", ids)
        log.info("track failed account=%s thread_id=%s error=%s", account_tag(email), thread_id,
                 result.get("error_type"))
        return None
    stores.tracking.save_error(email, thread_id, error, [m["id"] for m in thread] if thread else None)
    log.info("track failed account=%s thread_id=%s error=%s", account_tag(email), thread_id, error)
    return None


def track_threads(stores, creds, email: str) -> dict:
    """One background pass for one user. Never writes to Google. Returns {"tracked", "failed"} counts."""
    started = time.perf_counter()
    counts = {"tracked": 0, "failed": 0}
    now = _now()
    for thread_id in threads_to_look_at(stores, email):
        if counts["tracked"] + counts["failed"] >= MAX_TRACK_PER_CHECK:
            break  # the rest wait for the next check
        row = stores.tracking.get(email, thread_id)
        try:
            message_ids = google_data.fetch_thread_message_ids(creds, thread_id)
        except HttpError as e:
            if e.resp.status == 404 and (row is None or row["error_type"] != "thread_gone"):
                stores.tracking.save_error(email, thread_id, "thread_gone")
            continue
        if not message_ids or not is_due(row, message_ids, now):
            continue
        result = track_one(stores, creds, email, thread_id)
        counts["tracked" if result else "failed"] += 1
    if any(counts.values()):
        log.info("tracking check account=%s counts=%s ms=%d", account_tag(email), counts,
                 (time.perf_counter() - started) * 1000)
    return counts


# --- The dashboard -------------------------------------------------------------------------------


def shown_stage(row: dict, now: datetime | None = None) -> str | None:
    """The stage to show: a booked or agreed meeting whose time has passed shows as completed."""
    stage = row["stage"]
    if stage in ("booked", "time_agreed") and row["meeting_end"]:
        if datetime.fromisoformat(row["meeting_end"]) <= (now or _now()):
            return "completed"
    return stage


def why(row: dict) -> str:
    """One line in Fixture's own words (never email text) for a thread that needs a look."""
    if row["error_type"]:
        return ERROR_REASONS.get(row["error_type"], "Fixture couldn't track this thread just now.")
    failed = [name for name in (row["failed_checks"] or "").split(",") if name]
    reasons = [CHECK_REASONS[name] for name in failed if name in CHECK_REASONS]
    if row["stage"] == "needs_review":
        return reasons[0] if reasons else "Fixture can't tell where this thread stands. Open Details to see why."
    if row["stage"] == "time_agreed" and row["event_id"]:
        return "Fixture already added an event for this thread and won't add another; check your calendar."
    if row["stage"] == "time_agreed" and row["rules_warnings"]:
        return "It breaks your notice or how-far-ahead rule; you'll be asked to confirm."
    return ""


# --- Review and approval -------------------------------------------------------------------------

_held: dict[tuple[str, str], dict] = {}  # (account, thread id) -> the reviewed event, in memory only
_held_lock = threading.Lock()


def fingerprint(event: dict) -> str:
    """sha256 of what matters in an event: its time, place, description, guests and thread marker.

    The title is left out (the model writes it, so it can differ between two reads of the
    same thread); the event created is always the one the user reviewed, title included.
    """
    material = {"start": event.get("start"), "end": event.get("end"), "location": event.get("location"),
                "description": event.get("description"),
                "guests": sorted(a.get("email", "") for a in event.get("attendees", [])),
                "marker": calendar_writer.thread_marker(event)}
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


def _hold(email: str, thread_id: str, event: dict, rules_warnings: list[str]) -> str:
    value = fingerprint(event)
    with _held_lock:
        _held[(account_key(email), thread_id)] = {
            "event": event, "fingerprint": value, "rules_warnings": list(rules_warnings),
            "expires": _now() + timedelta(minutes=HOLD_MINUTES)}
    return value


def _held_event(email: str, thread_id: str) -> dict | None:
    with _held_lock:
        held = _held.get((account_key(email), thread_id))
        if held and held["expires"] <= _now():
            _held.pop((account_key(email), thread_id), None)
            return None
        return held


def _drop(email: str, thread_id: str) -> None:
    with _held_lock:
        _held.pop((account_key(email), thread_id), None)


def event_preview(event: dict, result: dict) -> dict:
    """What the user approves: exactly what goes on the calendar (calendar_writer.private_event).

    description is the event's whole description, as it will be saved; details is the part that
    came from the thread (a video link or phone number), and with is who the meeting is with,
    so the panel can show them without repeating Fixture's "no one was invited" line.
    """
    body = calendar_writer.private_event(event)
    return {"title": body.get("summary", ""), "when": (result.get("meeting_time") or {}).get("label", ""),
            "location": body.get("location", ""), "description": body.get("description", ""),
            "details": [line for line in (event.get("description") or "").splitlines() if line.strip()],
            "with": [a.get("displayName") or a.get("email", "") for a in event.get("attendees", [])],
            "not_invited": [a.get("displayName") or a.get("email", "") for a in event.get("attendees", [])]}


class TrackingError(Exception):
    """A review or approval that couldn't go ahead. code is a short name; status the HTTP status."""

    def __init__(self, code: str, status: int):
        super().__init__(code)
        self.code, self.status = code, status


def _shown(result: dict, row: dict | None, creds) -> dict:
    """The tracker's answer as the dashboard shows it (summary and reasons can name people and times;
    they go to the user's own browser only, never to a log or the database)."""
    return {"status": result.get("status"), "stage": result.get("stage"),
            "stage_name": STAGE_NAMES.get(result.get("stage"), result.get("stage") or ""),
            "next_step": result.get("next_step"), "summary": result.get("summary", ""),
            "reasons": result.get("reasons", []), "warnings": result.get("warnings", []),
            "rules_warnings": result.get("rules_warnings", []), "checks": result.get("checks", []),
            "meeting_time": result.get("meeting_time"), "rules_version": result.get("rules_version"),
            "error": result.get("error"), "can_book": calendar_writer.can_book(creds),
            "already_added": bool(row and row["event_id"]), "event": None, "fingerprint": None}


def review(stores, creds, email: str, thread_id: str) -> dict:
    """Track the thread again with fresh data and return what the dashboard shows.

    Holds a ready event (stage time_agreed, no Fixture event yet) for approve().
    Raises TrackingError.
    """
    row = stores.tracking.get(email, thread_id)
    if row is None:
        raise TrackingError("not_tracked", 404)
    result = track_one(stores, creds, email, thread_id)
    if result is None:
        row = stores.tracking.get(email, thread_id)
        raise TrackingError(row["error_type"] or "tracker_error", 503 if row["error_type"] == "tracker_down" else 502)
    row = stores.tracking.get(email, thread_id)
    shown = _shown(result, row, creds)
    if result["stage"] == "time_agreed" and result.get("event") and not row["event_id"]:
        shown["event"] = event_preview(result["event"], result)
        shown["fingerprint"] = _hold(email, thread_id, result["event"], result.get("rules_warnings", []))
    else:
        _drop(email, thread_id)
    return shown


def approve(stores, creds, email: str, thread_id: str, approved_fingerprint: str, confirmed: bool) -> dict:
    """Add the reviewed event to the user's calendar. Returns {"status": "created", ...}.

    Every condition in the module docstring is checked first; raises TrackingError (nothing
    written) if one fails. After "changed", the dashboard reviews the thread again to show
    what the tracker says now.
    """
    if not calendar_writer.can_book(creds):
        raise TrackingError("no_permission", 403)
    held = _held_event(email, thread_id)
    if held is None or held["fingerprint"] != approved_fingerprint:
        raise TrackingError("review_again", 409)
    if held["rules_warnings"] and not confirmed:
        raise TrackingError("confirm_rules", 400)
    row = stores.tracking.get(email, thread_id)
    if row is None:
        raise TrackingError("not_tracked", 404)
    if row["event_id"]:
        raise TrackingError("already_added", 409)
    if not stores.tracking.claim_booking(email, thread_id):
        raise TrackingError("in_progress", 409)
    created = None
    try:
        # One last look with fresh Gmail and Calendar data: the thread or the calendar may have changed.
        fresh = track_one(stores, creds, email, thread_id)
        if fresh is None:
            raise TrackingError("tracker_unavailable", 503)
        still_agreed = (fresh["stage"] == "time_agreed" and fresh.get("event")
                        and fingerprint(fresh["event"]) == held["fingerprint"])
        if not still_agreed:
            _drop(email, thread_id)
            raise TrackingError("changed", 409)
        if fresh.get("rules_warnings") and not confirmed:
            raise TrackingError("confirm_rules", 400)
        created = calendar_writer.create_event(creds, held["event"], thread_id)
    except calendar_writer.AlreadyBooked as e:
        stores.tracking.booked(email, thread_id, e.event_id)
        _drop(email, thread_id)
        log.info("booking account=%s thread_id=%s status=already_on_calendar", account_tag(email), thread_id)
        raise TrackingError("already_added", 409)
    except HttpError as e:
        log.warning("booking failed account=%s thread_id=%s google_status=%s", account_tag(email), thread_id,
                    e.resp.status)
        raise TrackingError("no_permission" if e.resp.status == 403 else "google_error",
                            403 if e.resp.status == 403 else 502)
    finally:
        if created is None:
            stores.tracking.release_booking(email, thread_id)
    stores.tracking.booked(email, thread_id, created["event_id"])
    _drop(email, thread_id)
    log.info("booking account=%s thread_id=%s status=created rules_confirmed=%s", account_tag(email), thread_id,
             bool(held["rules_warnings"]) and confirmed)
    return {"status": "created", "html_link": created["html_link"],
            "when": (fresh.get("meeting_time") or {}).get("label", "")}
