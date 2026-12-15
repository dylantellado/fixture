"""Tests for thread_tracking.py: following scheduling threads, and adding an agreed meeting
to the calendar only after the user approves it.

A fake Gmail (threads), Calendar (busy events, and the events Fixture creates), classifier
and tracker stand in for Google and the other services; every email is made up.
calendar_writer.py runs for real against the fake Calendar. Covered:
  - the background check finds and tracks scheduling threads, never writes to Google,
    and tracks a thread again only when something can have changed;
  - what the tracker is sent: the thread, cached labels, the user's rules, and busy
    events with titles, ids, attendees and Fixture's marker;
  - no event without approval: the review, the fingerprint, the permission, rule
    warnings confirmed, and a last check that the time is still agreed;
  - no invites: the event is created without guests and with sendUpdates="none";
  - no double booking: a second approval, two at once, or an event already on the calendar;
  - no email text, subjects, addresses or times in the logs or the database.
"""

import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httplib2
import pytest
from cryptography.fernet import Fernet
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError

import auto_drafts
import calendar_writer
import classifier_client
import google_data
import thread_tracking
import tracker_client
from activity_store import ActivityStore
from classification_cache import ClassificationCache
from credential_store import CredentialStore
from tracking_store import TrackingStore
from user_settings import UserSettings

USER = "sam.rivera@example.com"
JORDAN = "Jordan Lee <jordan@example.com>"
START, END = "2026-11-12T15:30:00-05:00", "2026-11-12T16:00:00-05:00"
LABEL = "Thu, Nov 12, 3:30–4:00 PM EST"
RULES = {"version": "2.0", "buffer_minutes": 30}


def http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


def message(message_id, body="Could we meet next week?", sender=JORDAN, sent=False, subject="Coffee chat"):
    name, address = sender.split(" <")
    to = "Sam Rivera <sam.rivera@example.com>" if not sent else JORDAN
    return {"id": message_id, "from": sender, "sender_name": name, "address": address.rstrip(">").lower(),
            "to": to.split("<")[1].rstrip(">"), "date": "Tue, 10 Nov 2026 09:00:00 -0500", "subject": subject,
            "body": body, "sent": sent, "received_ms": 0,
            "reply_headers": {"message_id": f"<{message_id}@example.com>", "references": "", "reply_to": "",
                              "to": to, "cc": "Kim <kim@example.com>"}}


def event_body(thread_id, start=START, end=END, location="Zoom"):
    """The tracker's events.insert body (src/tracker/booking.py build_event)."""
    return {"summary": "Sam / Jordan", "start": {"dateTime": start, "timeZone": "America/New_York"},
            "end": {"dateTime": end, "timeZone": "America/New_York"}, "location": location,
            "attendees": [{"email": "jordan@example.com", "displayName": "Jordan Lee"}],
            "extendedProperties": {"private": {"fixtureThreadId": thread_id}}}


def answer(stage, **fields):
    """A tracker answer (src/tracker/schemas.py TrackResponse)."""
    return {"status": "ok", "stage": stage, "waiting_on": "nobody", "next_step": "none",
            "summary": "Jordan Lee agreed to Thursday at 3:30.", "reasons": [], "warnings": [],
            "rules_warnings": [], "checks": [], "meeting_time": None, "event": None, "decided_by": "code",
            "model": "m", "rules_check": "rules_v2", "rules_version": "2.0", "latency_ms": 5, **fields}


def agreed(thread_id, rules_warnings=(), **event):
    return answer("time_agreed", next_step="create_event",
                  meeting_time={"start": event.get("start", START), "end": event.get("end", END), "label": LABEL},
                  event=event_body(thread_id, **event), rules_warnings=list(rules_warnings),
                  checks=[{"name": "no_clash", "passed": True, "detail": "Nothing else at 3:30."}])


class FakeCalendar:
    """events().list and events().insert for calendar_writer.py. Inserted events stay on the calendar."""

    def __init__(self):
        self.events_on_calendar, self.inserted = [], []
        self.lock = threading.Lock()

    def events(self):
        return self

    def list(self, **kwargs):
        marker = kwargs["privateExtendedProperty"].split("=", 1)[1]
        with self.lock:
            items = [{"id": e["id"], "status": "confirmed"} for e in self.events_on_calendar
                     if calendar_writer.thread_marker(e) == marker]
        return SimpleNamespace(execute=lambda: {"items": items})

    def insert(self, **kwargs):
        def run():
            with self.lock:
                self.inserted.append(kwargs)
                created = {**kwargs["body"], "id": f"ev{len(self.inserted)}"}
                self.events_on_calendar.append(created)
            return {"id": created["id"], "htmlLink": f"https://calendar.google.com/event?eid={created['id']}"}
        return SimpleNamespace(execute=run)


class World:
    """USER's fake Gmail threads, Calendar and tracker."""

    def __init__(self):
        self.threads: dict[str, list[dict]] = {}
        self.calendar = FakeCalendar()
        self.busy_events = [{"start": "2026-11-12T10:00:00-05:00", "end": "2026-11-12T11:00:00-05:00",
                             "title": "Thesis seminar", "event_id": "seminar", "attendees": ["prof@example.com"],
                             "fixture_thread_id": "", "calendar": "0"}]
        self.payloads: list[dict] = []
        self.respond = lambda payload: answer("waiting_on_them", waiting_on="them")
        self.delay = 0.0

    # google_data
    def fetch_thread(self, creds, thread_id):
        if thread_id not in self.threads:
            raise http_error(404)
        return [dict(m) for m in self.threads[thread_id]]

    def fetch_thread_message_ids(self, creds, thread_id):
        return [m["id"] for m in self.fetch_thread(creds, thread_id)]

    def fetch_calendar_context(self, creds, days):
        booked = [{"start": e["start"]["dateTime"], "end": e["end"]["dateTime"], "title": e["summary"],
                   "event_id": e["id"], "attendees": [], "calendar": "0",
                   "fixture_thread_id": calendar_writer.thread_marker(e)} for e in self.calendar.events_on_calendar]
        events = self.busy_events + booked
        return {"busy": [{"start": e["start"], "end": e["end"], "calendar": "0"} for e in events], "events": events,
                "busy_from": "", "busy_until": "2027-01-11T00:00:00+00:00", "timezone": "America/New_York",
                "calendars": 1, "unreadable": []}

    # the tracker: a thread whose event is on the calendar is booked, as the real tracker says
    def track(self, payload):
        self.payloads.append(payload)
        time.sleep(self.delay)
        if any(b.get("fixture_thread_id") == payload["thread_id"] for b in payload["busy"]):
            return answer("booked")
        return self.respond(payload)


@pytest.fixture
def stores(tmp_path):
    db = tmp_path / "fixture.db"
    return auto_drafts.Stores(credentials=CredentialStore(db, Fernet.generate_key()), settings=UserSettings(db),
                              activity=ActivityStore(db), labels=ClassificationCache(db), tracking=TrackingStore(db))


def login(*scopes):
    return Credentials(token="fake-token", refresh_token="fake-refresh", client_id="c", client_secret="s",
                       token_uri="https://oauth2.googleapis.com/token", scopes=list(scopes),
                       expiry=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1))


CAN_BOOK = login(calendar_writer.EVENTS_SCOPE)
READ_ONLY = login()


@pytest.fixture
def world(stores, monkeypatch):
    stores.credentials.save(USER, CAN_BOOK, name="Sam Rivera")
    w = World()
    monkeypatch.setattr(google_data, "fetch_thread", w.fetch_thread)
    monkeypatch.setattr(google_data, "fetch_thread_message_ids", w.fetch_thread_message_ids)
    monkeypatch.setattr(google_data, "fetch_calendar_context", w.fetch_calendar_context)
    monkeypatch.setattr(tracker_client, "track", w.track)
    monkeypatch.setattr(classifier_client, "health", lambda: {"status": "ok", "model": "m", "rules_version": "1.5"})
    monkeypatch.setattr(calendar_writer, "build", lambda *args, **kwargs: w.calendar)
    thread_tracking._held.clear()
    return w


def handled(stores, message_id, thread_id, status="drafted", label="new_request"):
    """The auto-drafter saw this email (and the classifier labeled it)."""
    stores.activity.claim(USER, message_id, thread_id)
    stores.activity.finish(USER, message_id, status, status, "reason")
    if label:
        stores.labels.save(USER, message_id, {"label": label, "needs_response": True, "reason": "r", "model": "m",
                                              "rules_version": "1.5"})


def tracked(stores, world, thread_id="t1", respond=None):
    """A thread Fixture tracks: Jordan asked, Sam offered, Jordan accepted."""
    world.threads[thread_id] = [message(f"{thread_id}-1"), message(f"{thread_id}-2", "How about Thu 3:30?",
                                                                    sender="Sam Rivera <sam.rivera@example.com>",
                                                                    sent=True),
                                message(f"{thread_id}-3", "Thursday at 3:30 works!")]
    world.respond = respond or (lambda payload: agreed(payload["thread_id"]))
    assert thread_tracking.track_one(stores, CAN_BOOK, USER, thread_id) is not None


# --- The background check ----------------------------------------------------------------------


def test_scheduling_threads_are_tracked_and_nothing_is_written_to_google(stores, world, monkeypatch):
    world.threads = {"t1": [message("m1")], "t2": [message("m2")], "t3": [message("m3")]}
    handled(stores, "m1", "t1")                                  # a scheduling email
    handled(stores, "m2", "t2", status="skipped", label="none")  # not scheduling
    handled(stores, "m3", "t3", status="sent", label=None)       # the user sent Fixture's draft
    world.respond = lambda payload: agreed(payload["thread_id"])
    monkeypatch.setattr(calendar_writer, "create_event", lambda *a: pytest.fail("the background check booked"))

    assert auto_drafts.track_user(stores, USER) == {"tracked": 2, "failed": 0}
    assert sorted(p["thread_id"] for p in world.payloads) == ["t1", "t3"]
    assert stores.tracking.get(USER, "t1")["stage"] == "time_agreed"
    assert stores.tracking.get(USER, "t2") is None
    assert world.calendar.inserted == []  # a time_agreed thread waits for the user


def test_a_thread_is_tracked_again_only_when_something_can_have_changed(stores, world):
    world.threads = {"t1": [message("m1")]}
    handled(stores, "m1", "t1")
    auto_drafts.track_user(stores, USER)
    assert auto_drafts.track_user(stores, USER) == {"tracked": 0, "failed": 0}  # nothing new
    world.threads["t1"].append(message("m2", "Any update?"))
    assert auto_drafts.track_user(stores, USER) == {"tracked": 1, "failed": 0}  # a new message
    assert stores.tracking.get(USER, "t1")["last_message_id"] == "m2"
    assert len(world.payloads) == 2


@pytest.mark.parametrize("row, ids, due", [
    (None, ["m1"], True),                                                                       # new
    ({"last_message_id": "m1", "error_type": None, "attempts": 0, "stage": "stalled", "tracked_at": "x"}, ["m1"],
     False),
    ({"last_message_id": "m1", "error_type": None, "attempts": 0, "stage": "stalled", "tracked_at": "x"},
     ["m1", "m2"], True),                                                                       # a new message
    ({"last_message_id": "m1", "error_type": "tracker_down", "attempts": 2, "stage": None, "tracked_at": None},
     ["m1"], True),                                                                             # retry
    ({"last_message_id": "m1", "error_type": "tracker_down", "attempts": 3, "stage": None, "tracked_at": None},
     ["m1"], False),                                                                            # gave up
    ({"last_message_id": "m1", "error_type": None, "attempts": 0, "stage": "waiting_on_them",
      "tracked_at": "2026-11-10T00:00:00+00:00"}, ["m1"], True),                                # may be stalled now
    ({"last_message_id": "m1", "error_type": None, "attempts": 0, "stage": "waiting_on_them",
      "tracked_at": "2026-11-10T11:00:00+00:00"}, ["m1"], False),                               # checked recently
])
def test_is_due(row, ids, due):
    assert thread_tracking.is_due(row, ids, datetime(2026, 11, 10, 13, tzinfo=timezone.utc)) is due


def test_at_most_max_track_per_check(stores, world, monkeypatch):
    monkeypatch.setattr(thread_tracking, "MAX_TRACK_PER_CHECK", 2)
    for n in range(4):
        world.threads[f"t{n}"] = [message(f"m{n}")]
        handled(stores, f"m{n}", f"t{n}")
    assert auto_drafts.track_user(stores, USER) == {"tracked": 2, "failed": 0}
    assert auto_drafts.track_user(stores, USER) == {"tracked": 2, "failed": 0}
    assert len(world.payloads) == 4


def test_a_tracker_that_is_down_is_retried_then_left_until_a_new_message(stores, world, monkeypatch):
    world.threads = {"t1": [message("m1")]}
    handled(stores, "m1", "t1")

    def down(payload):
        raise tracker_client.TrackerUnavailable("down")

    monkeypatch.setattr(tracker_client, "track", down)
    for _ in range(thread_tracking.MAX_ATTEMPTS):
        assert auto_drafts.track_user(stores, USER) == {"tracked": 0, "failed": 1}
    assert auto_drafts.track_user(stores, USER) == {"tracked": 0, "failed": 0}
    row = stores.tracking.get(USER, "t1")
    assert row["error_type"] == "tracker_down" and row["attempts"] == thread_tracking.MAX_ATTEMPTS
    assert thread_tracking.why(row).startswith("The tracker service couldn't be reached")


def test_the_tracker_gets_the_thread_labels_rules_and_busy_event_details(stores, world):
    stores.settings.save_rules(USER, RULES, "2.0+abc")
    stores.labels.save(USER, "t1-3", {"label": "acceptance", "needs_response": False, "reason": "r", "model": "m",
                                      "rules_version": "1.5"})
    tracked(stores, world)
    payload = world.payloads[-1]
    assert payload["rules"] == RULES
    assert payload["user"] == {"name": "Sam Rivera", "email": USER, "timezone": "America/New_York"}
    assert [m["from_user"] for m in payload["thread"]] == [False, True, False]
    assert payload["thread"][2]["label"] == "acceptance" and payload["thread"][2]["needs_response"] is False
    assert payload["thread"][0]["label"] is None  # no cached label: the tracker reads it itself
    assert payload["thread"][0]["cc"] == "Kim <kim@example.com>"  # raw headers: who is in the thread
    assert payload["busy"] == [{"start": "2026-11-12T10:00:00-05:00", "end": "2026-11-12T11:00:00-05:00",
                                "title": "Thesis seminar", "event_id": "seminar", "attendees": ["prof@example.com"],
                                "fixture_thread_id": ""}]  # its free/busy block is covered by the event
    assert payload["busy_until"] and payload["now"]


def test_without_saved_rules_the_tracker_uses_the_defaults(stores, world):
    tracked(stores, world)
    assert "rules" not in world.payloads[-1]


# --- No event without approval -----------------------------------------------------------------


def test_review_shows_the_event_as_it_would_be_added(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    assert shown["stage"] == "time_agreed" and shown["can_book"] is True
    assert shown["event"]["when"] == LABEL and shown["event"]["not_invited"] == ["Jordan Lee"]
    assert "With: Jordan Lee <jordan@example.com>" in shown["event"]["description"]  # saved as is
    assert shown["event"]["with"] == ["Jordan Lee"]  # what the panel shows, said once
    assert all("Added by Fixture" not in line for line in shown["event"]["details"])
    assert shown["fingerprint"] == thread_tracking.fingerprint(event_body("t1"))
    assert world.calendar.inserted == []  # reviewing never writes


def test_approving_adds_one_private_event(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    done = thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], confirmed=False)
    assert done == {"status": "created", "html_link": "https://calendar.google.com/event?eid=ev1", "when": LABEL}
    [call] = world.calendar.inserted
    assert call["sendUpdates"] == "none" and call["calendarId"] == "primary"
    assert "attendees" not in call["body"]  # no one is invited
    assert call["body"]["start"]["dateTime"] == START
    assert calendar_writer.thread_marker(call["body"]) == "t1"
    row = stores.tracking.get(USER, "t1")
    assert row["stage"] == "booked" and row["event_id"] == "ev1" and row["booking"] == "created"


def test_approving_without_a_review_adds_nothing(stores, world):
    tracked(stores, world)
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", thread_tracking.fingerprint(event_body("t1")), False)
    assert raised.value.code == "review_again"
    assert world.calendar.inserted == []


def test_approving_another_event_than_the_one_reviewed_adds_nothing(stores, world):
    tracked(stores, world)
    thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", "0" * 64, False)
    assert raised.value.code == "review_again"
    assert world.calendar.inserted == []


def test_an_expired_review_adds_nothing(stores, world, monkeypatch):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    monkeypatch.setattr(thread_tracking, "_now", lambda: datetime.now(timezone.utc) + timedelta(minutes=16))
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    assert raised.value.code == "review_again"
    assert world.calendar.inserted == []


def test_without_the_calendar_permission_nothing_is_added(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, READ_ONLY, USER, "t1")
    assert shown["can_book"] is False and shown["event"]  # shown, with "Allow calendar events"
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, READ_ONLY, USER, "t1", shown["fingerprint"], False)
    assert (raised.value.code, raised.value.status) == ("no_permission", 403)
    assert world.calendar.inserted == []


def test_a_time_that_breaks_notice_or_horizon_needs_confirming(stores, world):
    warning = "Breaks your rules, but both sides already agreed to it: less than 24 hours' notice."
    tracked(stores, world, respond=lambda payload: agreed(payload["thread_id"], rules_warnings=[warning]))
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    assert shown["rules_warnings"] == [warning]
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], confirmed=False)
    assert raised.value.code == "confirm_rules" and world.calendar.inserted == []
    thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], confirmed=True)
    assert len(world.calendar.inserted) == 1


def test_a_warning_that_appears_at_the_last_check_needs_confirming(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    world.respond = lambda payload: agreed(payload["thread_id"], rules_warnings=["Breaks your rules: notice."])
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], confirmed=False)
    assert raised.value.code == "confirm_rules" and world.calendar.inserted == []
    assert stores.tracking.get(USER, "t1")["booking"] is None  # the claim is given back


@pytest.mark.parametrize("now_says", [
    lambda thread_id: agreed(thread_id, start="2026-11-12T16:00:00-05:00", end="2026-11-12T16:30:00-05:00"),
    lambda thread_id: answer("needs_review", reasons=["A later email asked to move it."],
                             checks=[{"name": "nothing_changed_after", "passed": False, "detail": "moved"}]),
    lambda thread_id: answer("needs_review", checks=[{"name": "user_rules", "passed": False,
                                                      "detail": "It's 10 minutes after a Fixed event."}]),
])
def test_a_thread_or_calendar_that_changed_since_the_review_adds_nothing(stores, world, now_says):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    world.respond = lambda payload: now_says(payload["thread_id"])
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], confirmed=True)
    assert raised.value.code == "changed"
    assert world.calendar.inserted == []
    row = stores.tracking.get(USER, "t1")
    assert row["booking"] is None and row["event_id"] is None


def test_a_tracker_that_is_down_at_the_last_check_adds_nothing(stores, world, monkeypatch):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")

    def down(payload):
        raise tracker_client.TrackerUnavailable("down")

    monkeypatch.setattr(tracker_client, "track", down)
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    assert raised.value.code == "tracker_unavailable" and world.calendar.inserted == []
    assert stores.tracking.get(USER, "t1")["booking"] is None


def test_a_google_error_while_adding_gives_the_claim_back(stores, world, monkeypatch):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")

    def refused(*args, **kwargs):
        raise http_error(403)

    monkeypatch.setattr(calendar_writer, "create_event", refused)
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    assert raised.value.code == "no_permission"
    assert stores.tracking.get(USER, "t1")["booking"] is None


# --- One event per thread ----------------------------------------------------------------------


def test_approving_twice_adds_one_event(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    assert raised.value.code == "review_again"  # the hold is gone once the event is added
    again = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    assert again["stage"] == "booked" and again["event"] is None and again["already_added"] is True
    assert len(world.calendar.inserted) == 1


def test_approvals_at_once_add_one_event(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    world.delay = 0.2  # both approvals are inside the last /track at the same time
    outcomes = []

    def approve():
        try:
            outcomes.append(thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)["status"])
        except thread_tracking.TrackingError as error:
            outcomes.append(error.code)

    runs = [threading.Thread(target=approve) for _ in range(3)]
    for run in runs:
        run.start()
    for run in runs:
        run.join()
    assert sorted(outcomes) == ["created", "in_progress", "in_progress"]
    assert len(world.calendar.inserted) == 1


def test_an_event_already_on_the_calendar_is_never_added_again(stores, world, monkeypatch):
    """Fixture's database lost track (or the claim went stale), but the calendar has the event."""
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    world.calendar.events_on_calendar.append({**event_body("t1"), "id": "earlier"})
    world.respond = lambda payload: agreed(payload["thread_id"])
    # The fake tracker would see the marker and say "booked"; make it miss it, to test the last guard.
    monkeypatch.setattr(world, "track", lambda payload: agreed(payload["thread_id"]))
    monkeypatch.setattr(tracker_client, "track", world.track)
    with pytest.raises(thread_tracking.TrackingError) as raised:
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    assert raised.value.code == "already_added"
    assert world.calendar.inserted == []
    row = stores.tracking.get(USER, "t1")
    assert row["stage"] == "booked" and row["event_id"] == "earlier"


def test_a_booked_thread_is_never_booked_by_the_background_check(stores, world):
    tracked(stores, world)
    shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
    thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    world.threads["t1"].append(message("t1-4", "See you then!"))
    auto_drafts.track_user(stores, USER)
    assert stores.tracking.get(USER, "t1")["stage"] == "booked"
    assert len(world.calendar.inserted) == 1


# --- The dashboard's words ----------------------------------------------------------------------


def test_a_passed_meeting_shows_as_completed():
    row = {"stage": "booked", "meeting_end": "2026-11-12T16:00:00-05:00"}
    assert thread_tracking.shown_stage(row, datetime(2026, 11, 13, tzinfo=timezone.utc)) == "completed"
    assert thread_tracking.shown_stage(row, datetime(2026, 11, 11, tzinfo=timezone.utc)) == "booked"


def test_why_uses_fixtures_words_never_the_trackers():
    row = {"error_type": None, "failed_checks": "user_rules", "stage": "needs_review", "event_id": None,
           "rules_warnings": 0}
    assert thread_tracking.why(row) == thread_tracking.CHECK_REASONS["user_rules"]
    assert "confirm" in thread_tracking.why({**row, "failed_checks": None, "stage": "time_agreed",
                                             "rules_warnings": 1})


# --- Privacy ---------------------------------------------------------------------------------


def test_no_email_text_subject_address_or_time_is_logged_or_stored(stores, world, caplog, tmp_path):
    marker = "SECRET-" + uuid.uuid4().hex
    world.threads["t1"] = [message("t1-1", f"{marker} could we meet?", sender=f"{marker} <{marker.lower()}@ex.com>",
                                   subject=marker)]
    handled(stores, "t1-1", "t1")

    def respond(payload):
        result = agreed(payload["thread_id"])
        result["summary"] = f"{marker} agreed"
        result["reasons"] = [f"{marker} said yes"]
        result["event"]["summary"] = marker
        result["event"]["attendees"] = [{"email": f"{marker.lower()}@ex.com", "displayName": marker}]
        return result

    world.respond = respond
    with caplog.at_level(logging.DEBUG):
        auto_drafts.track_user(stores, USER)
        shown = thread_tracking.review(stores, CAN_BOOK, USER, "t1")
        thread_tracking.approve(stores, CAN_BOOK, USER, "t1", shown["fingerprint"], False)
    assert "tracked account=" in caplog.text and "status=created" in caplog.text
    for secret in (marker, marker.lower(), USER, "15:30", "3:30", LABEL):
        assert secret not in caplog.text
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        rows = str(db.execute("SELECT * FROM tracked_threads").fetchall())
    assert marker not in rows and marker.lower() not in rows and USER not in rows
