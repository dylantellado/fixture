"""booking.py: calendar checks (booked only with event details; the user's rules on every
agreed time), details kept only if the thread has them, and an event body with nothing
internal in it."""

import json
from datetime import datetime
from pathlib import Path

import pytest

import facts
from booking import build_event, calendar_checks, compose_title, event_details, safe_title
from booking_rules import (RULES_FORMAT_VERSION, RulesResult, UserRules, default_meeting_minutes,
                           rules_version)
from conftest import NOW, NY, default_thread, dt
from reader import ModelAnswer
from schemas import BusyBlock
from times import interval

MEETING = interval(dt("2026-11-13T14:00:00-05:00"), dt("2026-11-13T14:30:00-05:00"))
PEOPLE = facts.participants(default_thread(), "sam.rivera@example.edu")
HERE = Path(__file__).parent
DAY = {"start": "09:00", "end": "17:00"}
# A user's stored rules in the drafter's canonical form (rules format v2), as the web app sends them.
RULES_V2 = {"buffer_minutes": 10, "default_meeting_minutes": 45,
            "event_tiers": {"fixed": ["exam"], "protected": [], "flexible": [], "default": "protected"},
            "weekly_hours": {"mon": DAY, "tue": DAY, "wed": DAY, "thu": DAY, "fri": None, "sat": None, "sun": None}}


def block(start, end, **details) -> BusyBlock:
    return BusyBlock(start=start, end=end, **details)


def run(busy=(), busy_until="2026-11-25T10:00:00-05:00", meeting=MEETING, rules_check=None, rules=None, now=NOW):
    return calendar_checks(meeting, busy=list(busy), busy_until=dt(busy_until) if busy_until else None,
                           thread_id="thread-1", people=PEOPLE, now=dt(now), tz=NY,
                           rules_check=rules_check or UserRules(), rules=rules)


def passed(result) -> dict:
    return {c.name: c.passed for c in result.checks}


def detail(result, name) -> str:
    return next(c.detail for c in result.checks if c.name == name)


def test_a_free_time_is_ready():
    result = run([block("2026-11-13T11:00:00-05:00", "2026-11-13T13:00:00-05:00")])
    assert result.outcome == "ready" and all(passed(result).values()) and result.rules_warnings == []
    assert [c.name for c in result.checks] == ["in_the_future", "not_on_calendar_yet", "no_clash",
                                               "no_other_event_for_thread", "calendar_checked_that_far",
                                               "user_rules"]
    assert detail(result, "user_rules").startswith("Follows your rules (v2.1)")


def test_back_to_back_follows_the_buffer_and_the_events_tier():
    touching = [block("2026-11-13T12:00:00-05:00", "2026-11-13T14:00:00-05:00", title="Gym")]
    # The default buffer (15 min) applies around Protected events, the default tier.
    result = run(touching)
    assert result.outcome == "needs_review" and passed(result)["no_clash"] is True
    assert detail(result, "user_rules") == ("Breaks your rules: it is within 15 minutes of a busy calendar "
                                            "event (a Protected event)")
    # A Flexible event gets no buffer, so back to back is fine; so is a buffer of 0.
    flexible = {"event_tiers": {"fixed": [], "protected": [], "flexible": ["gym"], "default": "protected"}}
    assert run(touching, rules=flexible).outcome == "ready"
    assert run(touching, rules={"buffer_minutes": 0}).outcome == "ready"


def test_fixtures_own_event_means_booked():
    result = run([block("2026-11-13T14:00:00-05:00", "2026-11-13T14:30:00-05:00", fixture_thread_id="thread-1")])
    assert result.outcome == "booked" and "the event Fixture created" in detail(result, "not_on_calendar_yet")


def test_an_invite_with_someone_from_the_thread_means_booked():
    result = run([block("2026-11-13T14:00:00-05:00", "2026-11-13T14:45:00-05:00", event_id="abc",
                        attendees=["Jordan.Lee@northbridge.example.com", "sam.rivera@example.edu"])])
    assert result.outcome == "booked" and "an event with Jordan Lee" in detail(result, "not_on_calendar_yet")
    assert any("2:00–2:45 PM EST" in w for w in result.warnings)


def test_the_same_time_without_details_is_not_enough():
    result = run([block("2026-11-13T14:00:00-05:00", "2026-11-13T14:30:00-05:00")])
    assert result.outcome == "needs_review" and passed(result)["no_clash"] is False
    assert "no event details were sent" in detail(result, "no_clash")


def test_another_event_is_a_clash():
    result = run([block("2026-11-13T14:15:00-05:00", "2026-11-13T15:00:00-05:00", event_id="x",
                        attendees=["someone@example.org"])])
    assert result.outcome == "needs_review" and "It overlaps Fri, Nov 13, 2:15–3:00 PM EST" in detail(
        result, "no_clash")


def test_fixtures_event_at_another_time_needs_review():
    result = run([block("2026-11-16T11:00:00-05:00", "2026-11-16T11:30:00-05:00", fixture_thread_id="thread-1")])
    assert result.outcome == "needs_review" and passed(result)["no_other_event_for_thread"] is False


def test_past_meetings_and_unknown_calendar_ranges():
    assert run(now="2026-11-13T15:00:00-05:00").outcome == "completed"
    result = run(busy_until="2026-11-12T10:00:00-05:00")
    assert result.outcome == "needs_review" and "only sent up to Thu, Nov 12" in detail(
        result, "calendar_checked_that_far")
    assert run(busy_until=None).outcome == "ready"
    assert any("busy_until" in w for w in run(busy_until=None).warnings)


def test_the_rules_check_gets_the_requests_rules():
    class NoFridays:  # a stand-in for the full check: rules format v2, "fri": null means no meetings
        name = "no_fridays"
        seen = None

        def check(self, meeting, rules, *, tz, now, busy):
            NoFridays.seen = rules
            friday = meeting.start.astimezone(tz).weekday() == 4
            closed = "fri" in rules.get("weekly_hours", {}) and rules["weekly_hours"]["fri"] is None
            return RulesResult(["no meetings on Fridays"] if friday and closed else [], "Fine.")

    result = run(rules_check=NoFridays(), rules=RULES_V2)
    assert NoFridays.seen == RULES_V2
    assert result.outcome == "needs_review" and detail(result, "user_rules") == "Breaks your rules: no meetings on Fridays"
    assert run(rules_check=NoFridays(), rules={"buffer_minutes": 10}).outcome == "ready"


def test_rules_version_and_length_follow_the_drafters_format():
    """The version is the drafter's: the same format version as its defaults file, and the same
    hash for the same stored rules ("2.1+fc2bfd6c" is what src/drafter/rules.py gives RULES_V2)."""
    drafter = json.loads((HERE.parent / "drafter" / "rules" / "default_rules.json").read_text())
    assert drafter["version"] == RULES_FORMAT_VERSION
    assert rules_version(RULES_V2) == "2.1+fc2bfd6c"
    assert rules_version({}) == "2.1" and rules_version(None) is None
    assert default_meeting_minutes(RULES_V2) == 45 and default_meeting_minutes(None) == 30
    assert default_meeting_minutes({"default_meeting_minutes": 240}) == 240
    assert default_meeting_minutes({"default_meeting_minutes": 241}) == 30
    assert default_meeting_minutes({"default_meeting_minutes": True}) == 30


def answer(**changes) -> ModelAnswer:
    fields = {"state": "agreed", "waiting_on": "nobody", "reason": "", "start": datetime.fromisoformat(
        "2026-11-13T14:00:00-05:00"), "accepted_index": 2, "attendee_ids": ["P1"],
        "title": "Sam Rivera / Jordan Lee: Northbridge analyst call", "location": None,
        "video_link": "https://zoom.us/j/5551234567", "phone": None}
    return ModelAnswer(**(fields | changes))


def test_details_are_kept_only_if_the_thread_has_them():
    thread = default_thread("Friday at 2 works. Zoom: https://zoom.us/j/5551234567 or call 617-555-0142. "
                            "Or meet at Lamont Library, 2nd floor café.")
    kept = event_details(answer(location="Lamont Library, 2nd floor café", phone="(617) 555-0142"), PEOPLE,
                         thread, "Sam Rivera")
    assert (kept.location, kept.video_link, kept.phone) == ("Lamont Library, 2nd floor café",
                                                            "https://zoom.us/j/5551234567", "(617) 555-0142")
    assert [p.email for p in kept.attendees] == ["jordan.lee@northbridge.example.com"] and not kept.warnings

    made_up = event_details(answer(location="Room 101", video_link="https://zoom.us/j/999", phone="212-555-0000",
                                   attendee_ids=["P1", "P9"]), PEOPLE, thread, "Sam Rivera")
    assert (made_up.location, made_up.video_link, made_up.phone) == (None, None, None)
    assert len(made_up.warnings) == 4 and [p.id for p in made_up.attendees] == ["P1"]


def test_titles_with_contact_details_or_times_are_replaced():
    assert safe_title("Coffee chat: Sam / Jordan") == "Coffee chat: Sam / Jordan"
    for bad in ["Call Fri 2pm", "Call jordan.lee@northbridge.example.com", "Call https://evil.example.com",
                "", "x" * 101, "<b>Call</b>"]:
        assert safe_title(bad) is None
    details = event_details(answer(title="Call on Nov 13 at 2pm"), PEOPLE, default_thread(), "Sam Rivera")
    assert details.title == "Meeting with Jordan Lee"


def person(pid, name, email=""):
    return facts.Participant(pid, name, email or f"{pid.lower()}@example.com")


@pytest.mark.parametrize("purpose, people, title", [
    ("Coffee chat", [person("P1", "Alex Kim")], "Coffee chat with Alex Kim"),
    # The review that started this: the model put the user's name in; the title is the user's own.
    ("Dylan Tellado and Alex: Project check-in", [person("P1", "Alex")], "Project check-in with Alex"),
    ("Sam Rivera / Jordan Lee: Northbridge analyst call", [person("P1", "Jordan Lee")],
     "Northbridge analyst call with Jordan Lee"),
    ("Coffee with Alex", [person("P1", "Alex Kim")], "Coffee with Alex"),  # already says who
    ("Sync: Q4 plans", [person("P1", "Alex Kim")], "Sync: Q4 plans with Alex Kim"),  # a colon, but no names before it
    (None, [person("P1", "Alex Kim"), person("P2", "Bo Li"), person("P3", "Cy Ng")],
     "Meeting with Alex Kim, Bo Li and 1 other"),
    (None, [person("P1", "", "jordan@example.com")], "Meeting with jordan"),
    (None, [], "Meeting"),
])
def test_titles_say_what_and_who_without_the_user(purpose, people, title):
    assert compose_title(purpose, people, "Dylan Tellado") == title


def test_a_named_service_is_kept_as_the_location():
    thread = default_thread("Friday at 2 works. 30 minutes on Zoom?")
    details = event_details(answer(location="Zoom", video_link=None), PEOPLE, thread, "Sam Rivera")
    assert details.location == "Zoom" and not details.warnings
    assert event_details(answer(location="Google Meet", video_link=None), PEOPLE, thread, "Sam Rivera").location is None


def test_the_event_body_holds_nothing_internal():
    details = event_details(answer(), PEOPLE, default_thread(), "Sam Rivera")
    event = build_event(MEETING, NY, details, "thread-1")
    assert event == {
        "summary": "Northbridge analyst call with Jordan Lee",
        "start": {"dateTime": "2026-11-13T14:00:00-05:00", "timeZone": "America/New_York"},
        "end": {"dateTime": "2026-11-13T14:30:00-05:00", "timeZone": "America/New_York"},
        "attendees": [{"email": "jordan.lee@northbridge.example.com", "displayName": "Jordan Lee"}],
        "location": "https://zoom.us/j/5551234567",
        "extendedProperties": {"private": {"fixtureThreadId": "thread-1"}},
    }
    thread = default_thread("Friday at 2 works, see you in Room 310. Backup: https://zoom.us/j/5551234567")
    with_room = event_details(answer(location="Room 310"), PEOPLE, thread, "Sam Rivera")
    event = build_event(MEETING, NY, with_room, "thread-1")
    assert event["location"] == "Room 310" and event["description"] == "Video link: https://zoom.us/j/5551234567"
