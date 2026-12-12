"""Tests for demo_limits.py: the public demo chat's rate limits and daily Gemini budget."""

import sqlite3
from datetime import datetime, timezone

import pytest

import demo_limits
from demo_limits import DemoLimiter, Limits

# Showcase day, 3 PM UTC: 9 hours to the next UTC midnight.
SHOWCASE = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc).timestamp()


class Clock:
    """A clock the test moves by hand."""

    def __init__(self, now=SHOWCASE):
        self.now = now

    def __call__(self):
        return self.now


def limiter(tmp_path, clock, **limits):
    return DemoLimiter(tmp_path / "fixture.db", Limits(**limits), clock=clock)


# --- Per visitor ---------------------------------------------------------------------------------


def test_ten_questions_a_minute_then_wait(tmp_path):
    clock = Clock()
    demo = limiter(tmp_path, clock)
    for _ in range(10):
        assert demo.admit("203.0.113.7") is None
        clock.now += 1
    refusal = demo.admit("203.0.113.7")  # the 11th, 10 s after the first
    assert refusal.code == "rate_minute" and refusal.retry_after == 50
    assert "10 questions a minute" in refusal.message
    clock.now = SHOWCASE + 60  # the first question is a minute old: one more is allowed
    assert demo.admit("203.0.113.7") is None
    assert demo.admit("203.0.113.7").code == "rate_minute"


def test_a_refused_question_is_not_counted(tmp_path):
    clock = Clock()
    demo = limiter(tmp_path, clock, per_minute=1)
    assert demo.admit("203.0.113.7") is None
    for _ in range(5):  # retrying while refused doesn't push the wait back
        clock.now += 10
        assert demo.admit("203.0.113.7").code == "rate_minute"
    clock.now = SHOWCASE + 60
    assert demo.admit("203.0.113.7") is None


def test_a_hundred_questions_a_day_then_come_back_tomorrow(tmp_path):
    clock = Clock()
    demo = limiter(tmp_path, clock, per_minute=1000)
    for _ in range(100):
        assert demo.admit("203.0.113.7") is None
    refusal = demo.admit("203.0.113.7")
    assert refusal.code == "rate_day" and "100 questions for today" in refusal.message
    assert refusal.retry_after == 9 * 3600  # until midnight UTC
    clock.now += 9 * 3600  # the next UTC day
    assert demo.admit("203.0.113.7") is None


def test_visitors_have_their_own_limits(tmp_path):
    demo = limiter(tmp_path, Clock(), per_minute=2)
    assert demo.admit("203.0.113.7") is None and demo.admit("203.0.113.7") is None
    assert demo.admit("203.0.113.7").code == "rate_minute"
    assert demo.admit("198.51.100.4") is None  # someone else isn't affected


def test_old_visitors_are_forgotten_when_there_are_many(tmp_path, monkeypatch):
    monkeypatch.setattr(demo_limits, "MAX_VISITORS", 3)
    clock = Clock()
    demo = limiter(tmp_path, clock)
    for n in range(4):
        demo.admit(f"203.0.113.{n}")
    clock.now += 61
    demo.admit("198.51.100.4")
    assert list(demo._recent) == ["198.51.100.4"]  # memory stays bounded


# --- The daily Gemini budget (everyone together) ----------------------------------------------------


def test_the_budget_counts_the_calls_each_answer_made(tmp_path):
    demo = limiter(tmp_path, Clock(), gemini_calls_per_day=10)
    for calls in (2, 3, 4):
        assert demo.admit("203.0.113.7") is None
        demo.charge(calls)
    assert demo.usage() == {"questions": 3, "gemini_calls": 9}
    assert demo.admit("198.51.100.4") is None  # 9 < 10: one more question may go
    demo.charge(2)
    refusal = demo.admit("192.0.2.1")  # 11 >= 10: nobody else today, whoever asks
    assert refusal.code == "demo_budget" and "come back tomorrow" in refusal.message
    assert refusal.retry_after == 9 * 3600


@pytest.mark.parametrize("reported", [None, "2", True, -1, 2.0])
def test_an_unknown_count_is_charged_a_safe_guess(tmp_path, reported):
    demo = limiter(tmp_path, Clock())
    demo.charge(reported)
    assert demo.usage()["gemini_calls"] == demo_limits.UNKNOWN_GEMINI_CALLS


def test_a_restart_keeps_the_budget_but_a_new_day_resets_it(tmp_path):
    clock = Clock()
    demo = limiter(tmp_path, clock, gemini_calls_per_day=5)
    demo.charge(5)
    restarted = limiter(tmp_path, clock, gemini_calls_per_day=5)  # same data/fixture.db
    assert restarted.admit("203.0.113.7").code == "demo_budget"
    clock.now += 9 * 3600
    assert restarted.admit("203.0.113.7") is None
    assert restarted.usage("2026-12-14") == {"questions": 1, "gemini_calls": 5}  # yesterday's row stays


def test_only_counts_are_stored(tmp_path):
    demo = limiter(tmp_path, Clock())
    demo.admit("203.0.113.7")
    demo.charge(2)
    db = sqlite3.connect(tmp_path / "fixture.db")
    columns = [row[1] for row in db.execute("PRAGMA table_info(demo_usage)")]
    assert columns == ["day", "questions", "gemini_calls"]  # never an address or a question
    assert db.execute("SELECT * FROM demo_usage").fetchall() == [("2026-12-14", 1, 2)]


# --- Settings and the visitor's address -------------------------------------------------------------


def test_limits_from_the_environment():
    assert Limits.from_env({}) == Limits(per_minute=10, per_day=100, gemini_calls_per_day=2000,
                                         forwarded_client_index=0)
    env = {"DEMO_CHAT_PER_MINUTE": "5", "DEMO_CHAT_PER_DAY": " 50 ", "DEMO_GEMINI_CALLS_PER_DAY": "300",
           "FORWARDED_CLIENT_INDEX": "2"}
    assert Limits.from_env(env) == Limits(5, 50, 300, 2)


@pytest.mark.parametrize("value", ["ten", "-1", "1.5"])
def test_a_bad_limit_stops_the_app_at_startup(value):
    with pytest.raises(ValueError, match="DEMO_CHAT_PER_MINUTE must be a whole number"):
        Limits.from_env({"DEMO_CHAT_PER_MINUTE": value})


@pytest.mark.parametrize("header, index, expected", [
    ("", 0, "10.0.0.9"),                                          # locally: the connection's address
    ("203.0.113.7, 34.120.1.1", 0, "10.0.0.9"),                   # the header is ignored unless trusted
    ("203.0.113.7, 34.120.1.1", 2, "203.0.113.7"),                # GKE: Google's "<client>, <lb>"
    ("1.2.3.4, 203.0.113.7, 34.120.1.1", 2, "203.0.113.7"),       # a made-up first entry is skipped
    ("6.6.6.6,7.7.7.7, 203.0.113.7,34.120.1.1", 2, "203.0.113.7"),
    ("34.120.1.1", 2, "10.0.0.9"),                                # too short: not from the load balancer
])
def test_the_visitor_is_the_address_googles_load_balancer_saw(header, index, expected):
    assert demo_limits.visitor_address({"x-forwarded-for": header}, "10.0.0.9", index) == expected


def test_no_address_at_all():
    assert demo_limits.visitor_address({}, None, 0) == "unknown"
