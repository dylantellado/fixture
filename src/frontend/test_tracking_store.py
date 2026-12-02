"""Tests for tracking_store.py (where each thread stands) and track_inputs.busy_blocks
(what the tracker is told about the calendar). Every value is made up."""

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import track_inputs
from tracking_store import TrackingStore

USER = "sam.rivera@example.com"


@pytest.fixture
def store(tmp_path):
    return TrackingStore(tmp_path / "fixture.db")


def agreed_result():
    return {"status": "ok", "stage": "time_agreed", "waiting_on": "nobody", "next_step": "create_event",
            "summary": "Jordan agreed", "reasons": ["quoted email text"], "rules_version": "2.0+abc",
            "meeting_time": {"start": "2026-11-12T15:30:00-05:00", "end": "2026-11-12T16:00:00-05:00",
                             "label": "Thu, Nov 12, 3:30–4:00 PM EST"},
            "checks": [{"name": "no_clash", "passed": True, "detail": "x"},
                       {"name": "user_rules", "passed": False, "detail": "the email says..."}],
            "rules_warnings": ["notice"], "event": {"summary": "Sam / Jordan"}}


def test_a_result_keeps_ids_stage_and_check_names_only(store, tmp_path):
    store.save_result(USER, "t1", ["m1", "m2"], agreed_result())
    row = store.get(USER, "t1")
    assert (row["stage"], row["last_message_id"], row["message_count"]) == ("time_agreed", "m2", 2)
    assert row["failed_checks"] == "user_rules" and row["rules_warnings"] == 1
    assert row["meeting_label"] == "Thu, Nov 12, 3:30–4:00 PM EST" and row["rules_version"] == "2.0+abc"
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        stored = str(db.execute("SELECT * FROM tracked_threads").fetchall())
    for text in ("Jordan agreed", "quoted email text", "the email says", "Sam / Jordan", USER):
        assert text not in stored
    assert store.threads("other@example.com") == []  # each account sees its own threads


def test_an_error_keeps_the_stage_and_counts_attempts(store):
    store.save_result(USER, "t1", ["m1"], agreed_result())
    store.save_error(USER, "t1", "tracker_down", ["m1", "m2"])
    store.save_error(USER, "t1", "tracker_down")
    row = store.get(USER, "t1")
    assert (row["stage"], row["error_type"], row["attempts"], row["last_message_id"]) == \
        ("time_agreed", "tracker_down", 2, "m2")
    store.save_result(USER, "t1", ["m1", "m2"], agreed_result())
    assert store.get(USER, "t1")["attempts"] == 0 and store.get(USER, "t1")["error_type"] is None


def test_one_booking_claim_at_a_time_and_none_after_booking(store, tmp_path):
    store.save_result(USER, "t1", ["m1"], agreed_result())
    assert store.claim_booking(USER, "t1") is True
    assert store.claim_booking(USER, "t1") is False  # another request is creating it
    store.release_booking(USER, "t1")
    assert store.claim_booking(USER, "t1") is True
    store.booked(USER, "t1", "ev1")
    assert store.claim_booking(USER, "t1") is False  # booked: never again
    store.release_booking(USER, "t1")  # does nothing once created
    row = store.get(USER, "t1")
    assert (row["stage"], row["event_id"], row["booking"]) == ("booked", "ev1", "created")
    assert store.claim_booking(USER, "unknown-thread") is False


def test_a_claim_left_by_a_crash_goes_stale(store, tmp_path):
    store.save_result(USER, "t1", ["m1"], agreed_result())
    assert store.claim_booking(USER, "t1") is True
    long_ago = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(timespec="seconds")
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        db.execute("UPDATE tracked_threads SET booking_at = ?", (long_ago,))
    assert store.claim_booking(USER, "t1") is True


# --- track_inputs.busy_blocks ----------------------------------------------------------------


def test_busy_blocks_send_events_with_details_and_unexplained_busy_time_without():
    calendar = {
        "events": [{"start": "2026-11-12T10:00:00-05:00", "end": "2026-11-12T11:00:00-05:00", "title": "Seminar",
                    "event_id": "ev1", "attendees": ["prof@example.com"], "fixture_thread_id": "", "calendar": "0"}],
        "busy": [
            # Calendar 0: 9:30-11:30 is busy; the event explains 10-11, so 9:30-10 and 11-11:30 are sent bare.
            {"start": "2026-11-12T14:30:00+00:00", "end": "2026-11-12T16:30:00+00:00", "calendar": "0"},
            # Calendar 1 is shared as free/busy only: its block is sent whole, even over the event's time.
            {"start": "2026-11-12T15:00:00+00:00", "end": "2026-11-12T16:00:00+00:00", "calendar": "1"},
        ],
    }
    assert track_inputs.busy_blocks(calendar) == [
        {"start": "2026-11-12T10:00:00-05:00", "end": "2026-11-12T11:00:00-05:00", "title": "Seminar",
         "event_id": "ev1", "attendees": ["prof@example.com"], "fixture_thread_id": ""},
        {"start": "2026-11-12T14:30:00+00:00", "end": "2026-11-12T15:00:00+00:00"},
        {"start": "2026-11-12T16:00:00+00:00", "end": "2026-11-12T16:30:00+00:00"},
        {"start": "2026-11-12T15:00:00+00:00", "end": "2026-11-12T16:00:00+00:00"},
    ]


def test_uncovered_pieces():
    t = lambda hour: datetime(2026, 11, 12, hour, tzinfo=timezone.utc)  # noqa: E731
    assert track_inputs._uncovered(t(9), t(17), [(t(10), t(11)), (t(12), t(13))]) == \
        [(t(9), t(10)), (t(11), t(12)), (t(13), t(17))]
    assert track_inputs._uncovered(t(9), t(10), [(t(8), t(11))]) == []
    assert track_inputs._uncovered(t(9), t(10), [(t(11), t(12))]) == [(t(9), t(10))]
