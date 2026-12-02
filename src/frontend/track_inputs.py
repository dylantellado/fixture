"""Gather what the tracker needs for one thread, as draft_inputs.py does for the drafter.

request_track() reads, all read-only:
  1. the Gmail thread, built like the drafter's (quoted replies and signatures
     stripped, the user's own messages marked), with the raw To and Cc headers
     (so the tracker knows who is in the thread) and each message's cached
     classifier label, when the dashboard or the auto-drafter already made one;
  2. Calendar for the next TRACK_DAYS days across the checked calendars, sent as
     busy blocks (busy_blocks): every busy event with its title (for tiers),
     event id, attendees and Fixture's marker, so the tracker can tell that a
     meeting is already booked; plus any free/busy time no event explains
     (calendars shared as free/busy only), without details;
  3. the user's saved rules (format v2), the same JSON the drafter gets.
Then it calls the tracker. Nothing here is stored or logged: no email text, no
calendar data. The caller keeps only what thread_tracking.py stores (ids, stage).
"""

from datetime import datetime, timezone

import classifier_client
import cleaning
import google_data
import tracker_client
from classification_cache import ClassificationCache

# How far ahead to read the calendar. The rules' longest horizon (horizon_days is 1-60), so an
# agreed time past the user's own horizon is still checked for clashes (it only gets a warning).
TRACK_DAYS = 60
MAX_MESSAGES = 100  # the tracker's limit (the newest are kept)
MAX_BODY_CHARS = 20_000
MAX_HEADER_CHARS = 5000


def cached_labels(cache: ClassificationCache, user_email: str, message_ids: list[str]) -> dict[str, dict]:
    """{message id: cached label row} made with the classifier's current rules (none if it's down)."""
    try:
        version = classifier_client.health()["rules_version"]
    except classifier_client.ClassifierUnavailable:
        return {}
    return cache.load_many(user_email, message_ids, version)


def thread_messages(thread: list[dict], labels: dict[str, dict], user_email: str) -> list[dict]:
    """The thread in the tracker's format (oldest first), with cleaned bodies and cached labels."""
    messages = []
    for m in thread[-MAX_MESSAGES:]:
        headers = m.get("reply_headers", {})
        label = labels.get(m["id"])
        body = cleaning.clean_body(m["body"], m["sender_name"]) or m["body"].strip()
        messages.append({
            "id": m["id"],
            "from": m["from"],
            "to": (headers.get("to") or m["to"])[:MAX_HEADER_CHARS],
            "cc": (headers.get("cc") or "")[:MAX_HEADER_CHARS],
            "date": m["date"],
            "subject": m["subject"],
            "body": body[:MAX_BODY_CHARS],
            "from_user": m["sent"] or m["address"] == user_email.lower(),
            "label": label["label"] if label else None,
            "needs_response": bool(label["needs_response"]) if label else None,
        })
    return messages


def _parse(moment: str) -> datetime:
    return datetime.fromisoformat(moment)


def _uncovered(start: datetime, end: datetime, cuts: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    """The parts of [start, end) that none of the cuts cover."""
    pieces = [(start, end)]
    for cut_start, cut_end in cuts:
        next_pieces = []
        for piece_start, piece_end in pieces:
            if piece_end <= cut_start or cut_end <= piece_start:  # no overlap: keep it whole
                next_pieces.append((piece_start, piece_end))
                continue
            if piece_start < cut_start:
                next_pieces.append((piece_start, cut_start))
            if cut_end < piece_end:
                next_pieces.append((cut_end, piece_end))
        pieces = next_pieces
    return pieces


def busy_blocks(calendar: dict) -> list[dict]:
    """The tracker's busy list: every busy event with its details, plus free/busy time no event explains.

    Free/busy blocks aren't sent where an event of the same calendar covers them: a
    bare block at the meeting's time would otherwise look like a second, unknown event.
    """
    events = calendar.get("events", [])
    blocks = [{"start": e["start"], "end": e["end"], "title": e.get("title", ""), "event_id": e.get("event_id", ""),
               "attendees": e.get("attendees", []), "fixture_thread_id": e.get("fixture_thread_id", "")}
              for e in events]
    for block in calendar.get("busy", []):
        start, end = _parse(block["start"]), _parse(block["end"])
        cuts = [(_parse(e["start"]), _parse(e["end"])) for e in events if e.get("calendar") == block.get("calendar")]
        # Each piece is written in the block's own offset (a cut can end at an event's local time).
        blocks += [{"start": s.astimezone(start.tzinfo).isoformat(), "end": e.astimezone(start.tzinfo).isoformat()}
                   for s, e in _uncovered(start, end, cuts)]
    return blocks


def request_track(creds, cache: ClassificationCache, user: dict, thread_id: str, user_rules: dict | None = None,
                  thread: list[dict] | None = None) -> dict:
    """Gather the inputs for tracking thread_id and call the tracker. Returns its answer.

    user is {"name", "email"}; user_rules the user's saved rules (None: the defaults).
    Raises HttpError (Gmail or Calendar), LookupError (an empty thread) or TrackerUnavailable.
    """
    thread = thread if thread is not None else google_data.fetch_thread(creds, thread_id)
    if not thread:
        raise LookupError("empty thread")
    labels = cached_labels(cache, user["email"], [m["id"] for m in thread])
    calendar = google_data.fetch_calendar_context(creds, TRACK_DAYS)
    payload = {
        "thread_id": thread_id,
        "thread": thread_messages(thread, labels, user["email"]),
        "user": {"name": user.get("name") or "", "email": user["email"], "timezone": calendar["timezone"]},
        "busy": busy_blocks(calendar),
        "busy_until": calendar["busy_until"],
        "now": datetime.now(timezone.utc).isoformat(),
    }
    if user_rules:
        payload["rules"] = user_rules
    return tracker_client.track(payload)
