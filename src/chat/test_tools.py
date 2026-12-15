"""Each tool (tools.py), straight from a request: no model involved."""

import pytest

from api_client import ApiUnavailable, UnknownMailbox
from conftest import FakeSearchApi, account_request, demo_request, every_day_8_to_8
from schemas import ChatRequest
from tools import TOOLS_BY_MODE, Toolbox, email_date, sender_name


def box(request: dict, api=None) -> Toolbox:
    return Toolbox(ChatRequest.model_validate(request), api or FakeSearchApi())


def test_each_mode_offers_only_its_tools():
    assert [d["name"] for d in box(demo_request()).declarations()] == ["search_emails"]
    assert [d["name"] for d in box(account_request()).declarations()] == TOOLS_BY_MODE["account"]


def test_a_tool_outside_the_mode_is_refused():
    result = box(demo_request()).run("find_free_times", {"start_date": "2026-12-03", "end_date": "2026-12-04"})
    assert result.error and "no tool named" in result.data["error"] and result.sources == []


# --- search_emails ------------------------------------------------------------------------------

def test_demo_search_goes_to_the_api_for_the_requests_mailbox_only():
    api = FakeSearchApi()
    result = box(demo_request(), api).run("search_emails", {"query": "Northbridge interview", "k": 9})
    assert api.calls == [{"user_id": "user_01", "query": "Northbridge interview", "k": 5}]  # k capped at 5
    email = result.data["emails"][0]
    assert email["date"] == "Tue, Oct 13, 3:05 PM" and "October 20 at 2:30 pm" in email["text"]
    source = result.sources[0]
    assert (source.kind, source.id, source.thread_id) == ("email", "msg-1", "t001")
    assert source.detail == "From: Jordan Lee · Tue, Oct 13, 3:05 PM"


def test_demo_search_with_an_unknown_mailbox_tells_the_model():
    result = box(demo_request(), FakeSearchApi(error=UnknownMailbox("x"))).run("search_emails", {"query": "x"})
    assert result.error and "mailbox" in result.data["error"]


def test_demo_search_with_the_api_down_raises():
    with pytest.raises(ApiUnavailable):
        box(demo_request(), FakeSearchApi(error=ApiUnavailable("down"))).run("search_emails", {"query": "x"})


def test_account_search_scores_keywords_over_the_sent_emails():
    result = box(account_request()).run("search_emails", {"query": "the TA role coffee"})
    assert [s.id for s in result.sources] == ["m2"]
    assert result.data["emails"][0]["date"] == "Mon, Nov 30, 6:00 PM"
    # Subject words count double: "northbridge" in the subject beats a snippet-only match.
    both = box(account_request()).run("search_emails", {"query": "northbridge week", "k": 3})
    assert [s.id for s in both.sources][0] == "m1"


def test_account_search_with_no_match_says_so():
    result = box(account_request()).run("search_emails", {"query": "zebra"})
    assert result.data["count"] == 0 and result.data["note"] and result.sources == []
    assert box(account_request(emails=None)).run("search_emails", {"query": "coffee"}).data["count"] == 0


def test_an_unreadable_email_date_is_shown_as_written():
    result = box(account_request()).run("search_emails", {"query": "library digest"})
    assert result.data["emails"][0]["date"] == "not a date"


@pytest.mark.parametrize("args", [{}, {"query": "  "}, {"query": "x", "k": "many"}])
def test_search_rejects_bad_arguments(args):
    assert box(account_request()).run("search_emails", args).error


# --- list_events --------------------------------------------------------------------------------

def test_list_events_returns_the_range_with_times_written_by_code():
    result = box(account_request()).run("list_events", {"start_date": "2026-12-03", "end_date": "2026-12-03"})
    assert result.data["events"] == [{"title": "CS 181 lecture", "when": "Thu, Dec 3, 2:00–3:15 PM EST"}]
    assert result.sources[0].kind == "event" and result.sources[0].detail == "Thu, Dec 3, 2:00–3:15 PM EST"
    empty = box(account_request()).run("list_events", {"start_date": "2026-12-10", "end_date": "2026-12-12"})
    assert empty.data["count"] == 0 and "No events" in empty.data["note"]


def test_list_events_lists_at_most_40():
    many = [{"start": f"2026-12-{d:02d}T{h:02d}:00:00-05:00", "end": f"2026-12-{d:02d}T{h:02d}:30:00-05:00",
             "title": "Lab"} for d in range(3, 10) for h in range(8, 16)]
    request = account_request()
    request["schedule"]["events"] = many
    result = box(request).run("list_events", {"start_date": "2026-12-03", "end_date": "2026-12-09"})
    assert result.data["count"] == 56 and len(result.data["events"]) == 40 and "first 40" in result.data["note"]


@pytest.mark.parametrize("args", [
    {"start_date": "Dec 3", "end_date": "2026-12-04"},
    {"start_date": "2026-12-05", "end_date": "2026-12-04"},
    {"start_date": "2026-12-01", "end_date": "2027-01-15"},
])
def test_list_events_rejects_bad_ranges(args):
    assert box(account_request()).run("list_events", args).error


# --- find_free_times ----------------------------------------------------------------------------

def test_free_times_follow_the_rules_and_never_include_a_busy_event():
    result = box(every_day_8_to_8(account_request())).run("find_free_times", {"start_date": "2026-12-03", "end_date": "2026-12-04"})
    data = result.data
    # Thu: 24 h notice -> nothing before 4 PM. Fri: soccer 4-6 PM with a 15-minute buffer.
    assert data["free_windows"] == ["Thu, Dec 3, 4:00–8:00 PM EST", "Fri, Dec 4, 8:00 AM–3:45 PM EST",
                                    "Fri, Dec 4, 6:15–8:00 PM EST"]
    assert data["meeting_minutes"] == 30 and data["earliest_allowed_start"] == "Thu, Dec 3, 4:00 PM"
    assert "Thu, Dec 3, 4:00–4:30 PM EST" in data["suggested_slots"]
    assert [s.kind for s in result.sources] == ["free_time"] * 3


def test_free_times_use_the_users_rules_and_length():
    request = account_request()
    weekdays_9_to_5 = {d: {"start": "09:00", "end": "17:00"} for d in ["mon", "tue", "wed", "thu", "fri"]}
    request["schedule"]["rules"] = {"weekly_hours": weekdays_9_to_5 | {"sat": None, "sun": None},
                                    "buffer_minutes": 0}
    result = box(request).run("find_free_times", {"start_date": "2026-12-04", "end_date": "2026-12-06",
                                                  "minutes": 60})
    assert result.data["free_windows"] == ["Fri, Dec 4, 9:00 AM–4:00 PM EST"]  # weekend off, no buffer
    assert result.data["meeting_minutes"] == 60


def test_free_times_with_no_room_say_so():
    request = account_request()
    request["schedule"]["events"].append({"start": "2026-12-03T00:00:00-05:00", "end": "2026-12-04T00:00:00-05:00",
                                          "title": "Conference"})
    result = box(request).run("find_free_times", {"start_date": "2026-12-03", "end_date": "2026-12-03"})
    assert result.data["free_windows"] == [] and "No free time" in result.data["note"]


def test_free_times_stop_at_the_end_of_the_known_calendar():
    result = box(account_request()).run("find_free_times", {"start_date": "2026-12-20", "end_date": "2026-12-22"})
    assert result.data["free_windows"] == [] and result.data["last_day_checked"] == "Wed, Dec 16"


def test_free_times_with_invalid_rules_tell_the_model():
    request = account_request()
    request["schedule"]["rules"] = {"buffer_minutes": 999}
    result = box(request).run("find_free_times", {"start_date": "2026-12-03", "end_date": "2026-12-04"})
    assert result.error and "Settings" in result.data["error"]


def test_many_free_windows_are_capped():
    result = box(every_day_8_to_8(account_request())).run("find_free_times", {"start_date": "2026-12-02", "end_date": "2026-12-31"})
    # Dec 3 .. Dec 16 (busy_until): 14 days, Fri split in two by soccer.
    assert len(result.data["free_windows"]) == 15 and result.data["free_windows"][-1] == "Wed, Dec 16, 8:00 AM–4:00 PM EST"
    result = box(account_request(now="2026-12-01T08:00:00-05:00", schedule={
        "events": [{"start": f"2026-12-{d:02d}T12:00:00-05:00", "end": f"2026-12-{d:02d}T13:00:00-05:00"}
                   for d in range(1, 31)], "busy_until": None, "rules": {"horizon_days": 30}, "threads": []})
    ).run("find_free_times", {"start_date": "2026-12-01", "end_date": "2026-12-31"})
    assert len(result.data["free_windows"]) == 20 and "first 20" in result.data["note"]


# --- scheduling_threads --------------------------------------------------------------------------

def test_threads_with_stage_words_and_agreed_times():
    result = box(account_request()).run("scheduling_threads", {})
    assert result.data["threads"][0] == {"subject": "Northbridge first-round interview", "with": "Jordan Lee",
                                         "stage": "time agreed", "agreed_time": "Mon, Dec 7, 11:00–11:30 AM EST"}
    assert result.sources[0].kind == "thread" and result.sources[0].thread_id == "t-north"
    waiting = box(account_request()).run("scheduling_threads", {"stage": "waiting_on_me"})
    assert [t["subject"] for t in waiting.data["threads"]] == ["Coffee chat?"]
    none = box(account_request()).run("scheduling_threads", {"stage": "booked"})
    assert none.data["count"] == 0 and "booked" in none.data["note"]


def test_threads_reject_an_unknown_stage():
    assert box(account_request()).run("scheduling_threads", {"stage": "lunch"}).error


# --- helpers ------------------------------------------------------------------------------------

def test_helpers():
    assert sender_name('"Jordan Lee" <j@example.com>') == "Jordan Lee"
    assert sender_name("<j@example.com>") == "j@example.com"
    assert email_date("", None) is None and email_date("2026-12-01T10:00:00", None) is None
