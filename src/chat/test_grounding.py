"""The grounding check (grounding.py): a reply may only name dates and times that a tool
result, the user's messages or "now" already name. This is the chat's trust rule."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

import grounding
from grounding import build_facts, check, find_mentions, resolve

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 2, 16, 0, tzinfo=NY)  # Wed, Dec 2, 2026, 4:00 PM
TOOL = ["Thu, Dec 3, 2:00–3:15 PM EST", "Fri, Dec 4, 8:00 AM–3:45 PM EST", "Mon, Dec 7, 11:00–11:30 AM EST"]


def facts(*texts):
    return build_facts(list(texts) or TOOL, NOW)


def kinds(text):
    return [(m.kind, sorted(m.values)) for m in find_mentions(text)]


# --- Reading mentions -----------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Dec 3", [("date", [(12, 3)])]),
    ("December 3rd, 2026", [("date", [(12, 3)])]),
    ("the 3rd of December", [("date", [(12, 3)])]),
    ("on 12/3", [("date", [(12, 3)])]),
    ("2026-12-03", [("date", [(12, 3)])]),
    ("2026-12-03T14:30:00-05:00", [("date", [(12, 3)]), ("time", [870])]),
    ("at 2:30 PM", [("time", [870])]),
    ("at 2pm", [("time", [840])]),
    ("at 9 a.m.", [("time", [540])]),
    ("at noon", [("time", [720])]),
    ("at midnight", [("time", [0])]),
    ("at 14:30", [("time", [870])]),
    ("at 2:30", [("time", [150, 870])]),  # no AM/PM: either
    ("Thursday", [("weekday", [3])]),
    ("thursdays", [("weekday", [3])]),
    ("Thu", [("weekday", [3])]),
])
def test_finds_each_kind_of_mention(text, expected):
    assert kinds(text) == expected


def test_a_range_gives_both_ends_with_the_shared_meridiem():
    assert kinds("2:00–3:15 PM") == [("time", [840]), ("time", [915])]
    assert kinds("2-3pm") == [("time", [840]), ("time", [900])]
    assert kinds("from 10 to 11 am") == [("time", [600]), ("time", [660])]
    assert kinds("11–1 PM") == [("time", [660]), ("time", [780])]  # the start is before noon
    assert kinds("8:00 AM–3:45 PM") == [("time", [480]), ("time", [945])]


def test_a_full_label_reads_as_weekday_date_and_times():
    assert kinds("Thu, Dec 3, 2:00–3:15 PM EST") == [
        ("weekday", [3]), ("date", [(12, 3)]), ("time", [840]), ("time", [915])]


@pytest.mark.parametrize("text", [
    "30 minutes", "a 45-min call", "24 h notice", "the sun is out", "I am free", "you may 5x it", "CS 181",
    "room 12", "50/50", "it's 2026", "in 3 days",
])
def test_things_that_arent_dates_or_times(text):
    assert find_mentions(text) == []


def test_impossible_dates_and_times_are_ignored():
    assert find_mentions("Feb 30") == [] and find_mentions("13/45") == [] and find_mentions("13 pm") == []
    assert find_mentions("2026-02-30") == []


def test_resolve_picks_the_year_nearest_now():
    today = date(2026, 12, 2)
    assert resolve(1, 5, None, today) == date(2027, 1, 5)
    assert resolve(11, 30, None, today) == date(2026, 11, 30)
    assert resolve(3, 1, 2025, today) == date(2025, 3, 1)
    assert resolve(2, 29, 2026, today) is None
    assert resolve(2, 29, None, date(2028, 1, 10)) == date(2028, 2, 29)


# --- Checking a reply ---------------------------------------------------------------------

def test_a_reply_copying_tool_times_passes():
    assert check("You have CS 181 on Thu, Dec 3, 2:00–3:15 PM EST.", facts(), NOW) == []
    assert check("Your interview is Monday, December 7th at 11:00 AM.", facts(), NOW) == []
    # Rewritten forms of the same facts pass too.
    assert check("Thursday from 2 to 3:15 pm, and Friday 8 AM-3:45 PM.", facts(), NOW) == []


def test_a_reply_without_dates_or_times_passes():
    assert check("You have no scheduling threads waiting on you.", facts(), NOW) == []


@pytest.mark.parametrize("reply, bad", [
    ("You're free at 5:00 PM on Thu, Dec 3.", "5:00 PM"),       # invented time
    ("Your interview is Dec 8.", "Dec 8"),                       # invented date
    ("It's on 12/9.", "12/9"),                                   # invented numeric date
    ("Meet on Saturday?", "Saturday"),                           # no source names a Saturday
    ("CS 181 runs 2:00–3:30 PM.", "3:30 PM"),                    # one end of a range invented
    ("It's at 14:45.", "14:45"),
])
def test_an_invented_date_or_time_fails(reply, bad):
    problems = check(reply, facts(), NOW)
    assert len(problems) == 1 and bad in problems[0]


def test_every_problem_is_listed():
    problems = check("Try Dec 10 at 6:00 PM or Dec 11 at 7:00 PM.", facts(), NOW)
    assert len(problems) == 4


def test_a_weekday_must_match_the_date_it_names():
    problems = check("Your interview is Fri, Dec 7 at 11:00 AM.", facts(), NOW)  # Dec 7 is a Monday
    assert problems == ['"Fri Dec 7": Dec 7 is a Monday']
    assert check("Mon, Dec 7 at 11:00 AM", facts(), NOW) == []
    # Only a weekday right before the date is checked against it.
    assert check("On Monday you're busy, then Dec 3 is open.", facts(), NOW) == []
    assert check("Thursday the 3rd of December", facts(), NOW) == []


def test_a_bare_clock_time_passes_if_either_reading_is_known():
    assert check("at 2:00", facts(), NOW) == []          # 2 PM is known
    assert check("at 5:00", facts(), NOW) != []          # neither 5 AM nor 5 PM is


def test_an_ambiguous_source_time_grounds_both_readings():
    known = facts("Let's do Tuesday, October 20 at 2:30 Eastern.")
    assert check("Tuesday, Oct 20 at 2:30 PM", known, NOW) == []


def test_the_users_own_words_and_now_count_as_sources():
    known = facts(*TOOL, "Can I move it to Dec 9 at 10am?")
    assert check("Dec 9 at 10:00 AM isn't in your free times.", known, NOW) == []
    # Today's date, weekday and the current time come from the request's now.
    assert check("Today is Wednesday, Dec 2; it's 4:00 PM now.", facts(), NOW) == []


def test_weekdays_come_from_the_known_dates():
    known = facts("2026-12-05T10:00:00-05:00")  # a Saturday
    assert check("Saturday at 10:00 AM", known, NOW) == []
    assert check("Sunday", known, NOW) != []


def test_strings_in_walks_any_tool_result():
    data = {"a": "x", "b": [{"c": "y"}, 3, None, ["z"]], "d": 4}
    assert grounding.strings_in(data) == ["x", "y", "z"]
