"""Tests for activity_store.py: one row per email, claimed once, so nothing is drafted twice."""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest

import activity_store
from activity_store import ActivityStore

USER = "sam.rivera@example.com"


@pytest.fixture
def activity(tmp_path):
    return ActivityStore(tmp_path / "fixture.db")


def test_an_email_is_claimed_once(activity):
    assert activity.claim(USER, "m1", "t1") is True
    assert activity.claim(USER, "m1", "t1") is False  # being handled
    activity.finish(USER, "m1", "drafted", "drafted", "Drafted.", gmail_draft_id="d1", rules_version="2.0")
    assert activity.claim(USER, "m1", "t1") is False  # handled
    assert activity.claim("other@example.com", "m1", "t1") is True  # another account's email
    row = activity.get(USER, "m1")
    assert row["status"] == "drafted" and row["gmail_draft_id"] == "d1" and row["rules_version"] == "2.0"


def test_only_one_of_many_parallel_claims_wins(activity):
    wins, start = [], threading.Barrier(8)

    def claim():
        start.wait()
        wins.append(activity.claim(USER, "m1", "t1"))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wins.count(True) == 1


def test_retries_stop_after_max_attempts(activity):
    activity.claim(USER, "m1", "t1")
    for attempt in range(1, activity_store.MAX_ATTEMPTS):
        assert activity.retry_later(USER, "m1", "drafter_down", "Down.") == "retry"
        assert "m1" not in activity.handled(USER, ["m1"])  # waiting to be retried
        assert activity.claim(USER, "m1", "t1") is True
    assert activity.retry_later(USER, "m1", "drafter_down", "Down.") == "needs_attention"
    row = activity.get(USER, "m1")
    assert row["attempts"] == activity_store.MAX_ATTEMPTS and "tried 3 times" in row["reason"]
    assert activity.claim(USER, "m1", "t1") is False


def test_interrupted_work_needs_attention_and_is_never_retried(activity, tmp_path):
    activity.claim(USER, "m1", "t1")
    assert activity.interrupted(USER) == 0  # still recent
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        db.execute("UPDATE auto_drafts SET updated_at = ?", (old,))
    assert activity.interrupted(USER) == 1
    assert activity.get(USER, "m1")["status"] == "needs_attention"
    assert activity.claim(USER, "m1", "t1") is False


def test_recent_shows_outcomes_not_work_in_progress(activity):
    for message_id, status in [("m1", "drafted"), ("m2", "skipped"), ("m3", "needs_attention")]:
        activity.claim(USER, message_id, "t")
        activity.finish(USER, message_id, status, status, "x")
    activity.claim(USER, "m4", "t")  # working
    assert {r["message_id"] for r in activity.recent(USER)} == {"m1", "m2", "m3"}
    assert activity.counts_since(USER, datetime.now(timezone.utc) - timedelta(days=1)) == {
        "drafted": 1, "skipped": 1, "needs_attention": 1, "working": 1}


def test_dismiss_only_applies_to_needs_attention(activity):
    activity.claim(USER, "m1", "t1")
    activity.finish(USER, "m1", "drafted", "drafted", "x")
    assert activity.dismiss(USER, "m1") is False
    activity.claim(USER, "m2", "t2")
    activity.finish(USER, "m2", "needs_attention", "no_free_time", "x")
    assert activity.dismiss(USER, "m2") is True and activity.get(USER, "m2")["status"] == "dismissed"


def test_rows_hold_no_address_and_only_known_fields(activity, tmp_path):
    activity.claim(USER, "m1", "t1")
    activity.finish(USER, "m1", "drafted", "drafted", "Drafted.", draft_text="SECRET", gmail_draft_id="d1")
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        rows = str(db.execute("SELECT * FROM auto_drafts").fetchall())
    assert USER not in rows and "SECRET" not in rows
