"""The rules format (version 2): defaults, a user's rules, versions, validation messages and tiers."""

import json

import pytest
from pydantic import ValidationError

import rules
from conftest import tiers, weekly
from rules import InMemoryRulesStore, rules_for


def test_defaults_match_the_spec():
    r = rules_for("anyone@example.com")
    assert r.version == "2.1"
    # Version 2.1: 9 AM-6 PM Monday to Friday, no meetings on weekends.
    assert all((r.weekly_hours.for_day(d).start, r.weekly_hours.for_day(d).end) == ("09:00", "18:00")
               for d in ("mon", "tue", "wed", "thu", "fri"))
    assert r.weekly_hours.sat is None and r.weekly_hours.sun is None
    assert (r.min_notice_hours, r.buffer_minutes, r.default_meeting_minutes, r.horizon_days) == (24, 15, 30, 14)
    assert r.event_tiers.model_dump() == tiers()  # no keywords: every event is Protected


def test_stored_then_request_overrides_apply_in_order():
    store = InMemoryRulesStore({"Sam@Example.edu": {"buffer_minutes": 30, "min_notice_hours": 48}})
    r = rules_for("sam@example.edu", {"buffer_minutes": 0}, store)
    assert r.buffer_minutes == 0  # the request wins
    assert r.min_notice_hours == 48  # the stored setting stays
    assert r.version.startswith("2.1+") and len(r.version) == len("2.1+") + 8
    assert rules_for("other@example.edu", None, store).version == "2.1"  # someone else: defaults


def test_same_rules_give_the_same_version_and_different_rules_a_different_one():
    a = rules_for("", {"buffer_minutes": 5, "horizon_days": 7})
    b = rules_for("", {"horizon_days": 7, "buffer_minutes": 5})
    assert a.version == b.version != rules_for("", {"buffer_minutes": 6, "horizon_days": 7}).version
    # Keyword order, case and spacing don't change the rules, so they don't change the version.
    c = rules_for("", {"event_tiers": tiers(fixed=["Soccer  Practice", "exam"])})
    d = rules_for("", {"event_tiers": tiers(fixed=["exam", "soccer practice", "EXAM"])})
    assert c.version == d.version
    assert rules_for("", {"event_tiers": tiers(protected=["exam"])}).version != c.version


def test_check_returns_the_canonical_rules_to_store_and_send_back():
    effective, canonical = rules.check({"event_tiers": {"fixed": [" Practice ", "practice"], "flexible": ["Gym"]},
                                        "buffer_minutes": 10})
    assert canonical == {"buffer_minutes": 10, "event_tiers": tiers(fixed=["practice"], flexible=["gym"])}
    again, _ = rules.check(canonical)
    assert again.version == effective.version == rules_for("", canonical).version
    assert effective.horizon_days == 14  # what the user didn't set comes from the defaults
    assert "version" not in canonical
    json.dumps(canonical)  # plain JSON, ready to store


def test_an_empty_rules_object_is_the_defaults():
    effective, canonical = rules.check({})
    assert canonical == {} and effective.version == "2.1"


def errors(user_rules: dict) -> list[dict]:
    with pytest.raises(ValidationError) as caught:
        rules.check(user_rules)
    return rules.friendly_errors(caught.value)


@pytest.mark.parametrize("user_rules, field, message", [
    ({"buffer_minutes": 500}, "buffer_minutes", "Buffer between meetings must be between 0 and 180 minutes."),
    ({"buffer_minutes": -5}, "buffer_minutes", "Buffer between meetings must be between 0 and 180 minutes."),
    ({"buffer_minutes": "abc"}, "buffer_minutes", "Buffer between meetings must be a whole number."),
    ({"buffer_minutes": 15.5}, "buffer_minutes", "Buffer between meetings must be a whole number."),
    ({"buffer_minutes": True}, "buffer_minutes", "Buffer between meetings must be a number."),
    ({"min_notice_hours": 400}, "min_notice_hours", "Minimum notice must be between 0 and 336 hours."),
    ({"min_notice_hours": float("nan")}, "min_notice_hours", "Minimum notice must be between 0 and 336 hours."),
    ({"horizon_days": 365}, "horizon_days", "How far ahead to book must be between 1 and 60 days."),
    ({"default_meeting_minutes": 5}, "default_meeting_minutes",
     "Default meeting length must be between 10 and 240 minutes."),
    ({"weekly_hours": weekly("18:00", "09:00")}, "weekly_hours.mon",
     "Monday: the start time must be before the end time."),
    ({"weekly_hours": weekly("8am", "20:00")}, "weekly_hours.mon",
     "Monday: use a 24-hour time such as 09:00 or 17:30."),
    ({"weekly_hours": weekly(days=())}, "weekly_hours", "Days and hours: allow meetings on at least one day."),
    ({"weekly_hours": {"mon": {"start": "09:00", "end": "17:00"}}}, "weekly_hours.tue",
     "Tuesday: give hours, or null for no meetings that day."),
    ({"weekly_hours": weekly() | {"funday": None}}, "weekly_hours.funday", '"funday" is not a rule Fixture knows.'),
    ({"event_tiers": tiers(fixed=["practice"], flexible=["Practice"])}, "event_tiers",
     'Event tiers: "practice" is in both Fixed and Flexible; keep it in one tier.'),
    ({"event_tiers": tiers(flexible=["x" * 41])}, "event_tiers.flexible",
     f'Flexible keywords: "{"x" * 20}..." is too long: keywords have at most 40 characters.'),
    ({"event_tiers": tiers(fixed=["!!!"])}, "event_tiers.fixed", 'Fixed keywords: "!!!" needs at least one letter or digit.'),
    ({"event_tiers": tiers(fixed=[f"k{i}" for i in range(31)])}, "event_tiers.fixed",
     "Fixed keywords: at most 30 keywords per tier."),
    ({"event_tiers": tiers(default="maybe")}, "event_tiers.default", "Default tier must be fixed, protected or flexible."),
    ({"event_tiers": {"fixed": [3]}}, "event_tiers.fixed", "Fixed keywords must be text."),
    ({"min_notice_hours": 24, "horizon_days": 1}, "rules",
     "Minimum notice must be shorter than how far ahead you book, or no time could ever be offered."),
    ({"default_meeting_minutes": 120, "weekly_hours": weekly("09:00", "10:00")}, "rules",
     "No day's hours are long enough for a 120-minute meeting."),
    ({"never_offer_busy": False}, "never_offer_busy", '"never_offer_busy" is not a rule Fixture knows.'),
    ({"working_hours": {"start": "09:00", "end": "17:00"}}, "working_hours",
     '"working_hours" is not a rule Fixture knows.'),  # the version 1 name
    ({"version": "9.9"}, "version", "version is set by Fixture; leave it out of your rules."),
])
def test_invalid_rules_get_clear_messages(user_rules, field, message):
    assert {"field": field, "message": message} in errors(user_rules)


def test_busy_events_are_not_a_setting():
    data = json.loads(rules.DEFAULT_RULES_PATH.read_text())
    assert any("never offered" in note for note in data["notes"])
    assert "never_offer_busy" not in data  # it's code, not a setting
    with pytest.raises(ValidationError):
        rules_for("", {"never_offer_busy": False})


def test_default_file_is_complete_and_valid():
    data = json.loads(rules.DEFAULT_RULES_PATH.read_text())
    data.pop("notes")
    assert set(data) == set(rules.Rules.model_fields)
    assert rules.Rules(**data).version == "2.1"


@pytest.mark.parametrize("title, tier", [
    ("Soccer practice", "fixed"),
    ("PRACTICE!", "fixed"),
    ("Practices", "protected"),  # whole words only: no keyword matched, so the default
    ("Gym w/ Alex", "flexible"),
    ("Practice, then gym", "fixed"),  # the strictest matching tier wins
    ("Office hours", "protected"),
    ("Lunch", "protected"),  # no keyword: the default
    ("", "protected"),  # no title (free/busy only): the default
    ("Study  block", "flexible"),  # spaces don't matter
])
def test_tier_for_titles(title, tier):
    event_tiers = rules_for("", {"event_tiers": tiers(fixed=["practice"], protected=["office hours"],
                                                      flexible=["gym", "study block"])}).event_tiers
    assert event_tiers.tier_for(title) == tier


def test_default_tier_can_be_flexible():
    event_tiers = rules_for("", {"event_tiers": tiers(fixed=["exam"], default="flexible")}).event_tiers
    assert event_tiers.tier_for("Lunch") == "flexible" and event_tiers.tier_for("Final exam") == "fixed"


def test_describe():
    assert rules.describe(rules_for("")) == (
        "Mon-Fri 9:00 AM-6:00 PM, 24 h notice, 15 min buffer around busy events, up to 14 days ahead")
    assert rules.describe(rules_for("", {"weekly_hours": weekly()})).startswith("8:00 AM-8:00 PM every day, ")
    custom = rules_for("", {"weekly_hours": weekly("09:00", "17:00", ("mon", "tue", "wed", "thu", "fri"))
                            | {"sat": {"start": "10:00", "end": "14:00"}},
                            "event_tiers": tiers(flexible=["gym"]), "min_notice_hours": 12})
    assert rules.describe(custom) == (
        "Mon-Fri 9:00 AM-5:00 PM, Sat 10:00 AM-2:00 PM, 12 h notice, "
        "15 min buffer around busy events (none around Flexible ones), up to 14 days ahead")
    two_days = rules_for("", {"weekly_hours": weekly("09:00", "24:00", ("tue", "thu"))})
    assert rules.describe(two_days).startswith("Tue 9:00 AM-12:00 AM, Thu 9:00 AM-12:00 AM,")
    assert ", no buffer, " in rules.describe(rules_for("", {"buffer_minutes": 0}))
