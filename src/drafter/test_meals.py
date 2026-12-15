"""Meal invitations (meals.py): which emails count, and that the meal window only narrows the user's hours."""

import re

import pytest

import logs
import meals
from conftest import FakeGemini, base_request, offer_answer, weekly
from rules import WEEKDAYS, rules_for
from test_main import post


@pytest.mark.parametrize("texts, meal", [
    (["Want to grab dinner next week?"], "dinner"),
    (["Lunch on Thursday?"], "lunch"),
    (["How about supper Friday"], "dinner"),
    (["Coffee or BREAKFAST before class?"], "breakfast"),
    (["Sounds good", "Let's do brunch sometime"], "brunch"),   # an earlier message still counts
    (["Dinner works!", "lunch?"], "dinner"),                    # the most recent mention wins
    (["Can we meet after lunch on Tuesday?"], None),            # a meeting placed around a meal
    (["Free before dinner?"], None),
    (["Call during lunch break"], None),
    (["Quick 30-minute call about the internship"], None),
    (["The luncheon"], None),
])
def test_detect_meal(texts, meal):
    assert meals.detect_meal(texts) == meal


def rules_with(hours):
    return rules_for("a@example.com", {"weekly_hours": {d: hours.get(d) for d in WEEKDAYS}}, None)


def test_the_meal_window_only_narrows_the_users_hours():
    rules = rules_with({"mon": {"start": "09:00", "end": "19:00"}, "sat": {"start": "12:00", "end": "23:00"},
                        "tue": {"start": "09:00", "end": "17:00"}})
    dinner = meals.meal_rules(rules, "dinner")
    assert dinner.weekly_hours.mon.model_dump() == {"start": "17:30", "end": "19:00"}
    assert dinner.weekly_hours.sat.model_dump() == {"start": "17:30", "end": "21:00"}
    assert dinner.weekly_hours.tue is None and dinner.weekly_hours.wed is None  # 9-5 has no dinner time
    assert dinner.version == rules.version and dinner.buffer_minutes == rules.buffer_minutes
    assert meals.meal_rules(rules_with({"tue": {"start": "09:00", "end": "17:00"}}), "dinner") is None


def offered_lines(prompt):
    return re.findall(r"^S\d+: (.*)$", prompt, re.MULTILINE)


def test_a_dinner_invitation_offers_dinner_times():
    gemini = FakeGemini(offer_answer("S1", labels=["Tue, Nov 10, 5:30–7:00 PM EST"]))
    request = base_request(rules={"weekly_hours": weekly()})  # 8:00-20:00 every day: room for dinner
    request["thread"][0]["body"] = "Would you like to get dinner next week?"
    body = post(request, gemini).json()
    lines = offered_lines(gemini.calls[0]["user"])
    assert lines and all(" PM " in line for line in lines)
    assert lines[0] == "Tue, Nov 10, 5:30–7:00 PM EST"
    assert body["meeting_minutes"] == 90 and body["status"] == "drafted"


def test_a_meal_outside_the_users_hours_keeps_their_hours_and_says_so():
    gemini = FakeGemini(offer_answer("S2", "S4", labels=["Wed, Nov 11, 10:00–10:30 AM EST",
                                                         "Thu, Nov 12, 10:00–10:30 AM EST"]))
    request = base_request()
    request["thread"][0]["body"] = "Dinner sometime?"
    request["rules"] = {"weekly_hours": {d: ({"start": "09:00", "end": "17:00"} if d in WEEKDAYS[:5] else None)
                                         for d in WEEKDAYS}}
    body = post(request, gemini).json()
    assert any("dinner invitation" in w for w in body["warnings"])
    assert body["meeting_minutes"] == 30


def test_the_meal_is_an_allowed_log_field():
    assert "meal" in logs.ALLOWED_FIELDS  # a word such as "dinner", never email text
