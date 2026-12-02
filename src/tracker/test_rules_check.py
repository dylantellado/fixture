"""booking_rules.UserRules: the full rules check (format v2) on an agreed meeting.

Hours and buffers by tier block; notice and how-far-ahead only warn; a busy time
or a Fixed event always blocks. The drafter's rules code is copied here unchanged,
so the tracker and the drafter judge every time the same way.
"""

from datetime import timedelta
from pathlib import Path

import pytest

import rules as rules_format
import slots
import tiers
from booking_rules import BusyTime, UserRules
from conftest import NOW, NY, dt
from times import interval

HERE = Path(__file__).resolve().parent
DRAFTER = HERE.parent / "drafter"
FRIDAY_2PM = interval(dt("2026-11-13T14:00:00-05:00"), dt("2026-11-13T14:30:00-05:00"))  # NOW is Wed 10 AM
WEEKDAYS_9_TO_5 = {d: ({"start": "09:00", "end": "17:00"} if d not in ("sat", "sun") else None)
                   for d in rules_format.WEEKDAYS}


@pytest.mark.parametrize("name", ["rules.py", "tiers.py", "slots.py", "rules/default_rules.json"])
def test_the_rules_code_is_the_drafters(name):
    """Copied from src/drafter unchanged; change both together (as with mentions.py)."""
    assert (HERE / name).read_text() == (DRAFTER / name).read_text()


def busy(start, end, title=""):
    return BusyTime(interval(dt(start), dt(end)), title)


def check(rules=None, meeting=FRIDAY_2PM, calendar=(), now=NOW):
    return UserRules().check(meeting, rules, tz=NY, now=dt(now), busy=list(calendar))


def test_a_time_inside_the_rules_passes_with_the_defaults():
    result = check()
    assert result.problems == [] and result.warnings == []
    assert result.detail.startswith("Follows your rules (v2.0)")
    assert check({"buffer_minutes": 0}).detail.startswith("Follows your rules (v2.0+")


def test_hours_and_days_off_block():
    assert check({"weekly_hours": WEEKDAYS_9_TO_5}).problems == []
    late = interval(dt("2026-11-13T17:00:00-05:00"), dt("2026-11-13T17:30:00-05:00"))
    assert check({"weekly_hours": WEEKDAYS_9_TO_5}, meeting=late).problems == [
        "it is outside your hours for that day"]
    no_fridays = {**WEEKDAYS_9_TO_5, "fri": None}
    assert check({"weekly_hours": no_fridays}).problems == ["it is on a day you don't take meetings"]


def test_the_buffer_depends_on_the_events_tier():
    before = [busy("2026-11-13T13:00:00-05:00", "2026-11-13T13:50:00-05:00", "Soccer Practice")]
    keywords = {"fixed": ["practice"], "protected": ["office hours"], "flexible": ["gym"], "default": "protected"}
    fixed = check({"event_tiers": keywords}, calendar=before)
    assert fixed.problems == ["it is within 15 minutes of a busy calendar event (a Fixed event)"]
    # The same time next to a Flexible event: no buffer, back to back is fine.
    gym = [busy("2026-11-13T13:00:00-05:00", "2026-11-13T14:00:00-05:00", "Gym")]
    assert check({"event_tiers": keywords}, calendar=gym).problems == []
    # No keyword matches: the default tier (Protected) keeps the buffer.
    untitled = [busy("2026-11-13T13:00:00-05:00", "2026-11-13T13:50:00-05:00")]
    assert check(calendar=untitled).problems == [
        "it is within 15 minutes of a busy calendar event (a Protected event)"]
    assert check({"buffer_minutes": 5}, calendar=untitled).problems == []


def test_a_busy_time_or_a_fixed_event_always_blocks():
    """No rule makes a busy time bookable: not a 0 buffer, not the Flexible tier, not the notice."""
    overlapping = [busy("2026-11-13T14:15:00-05:00", "2026-11-13T15:00:00-05:00", "Gym")]
    loose = {"buffer_minutes": 0, "min_notice_hours": 0,
             "event_tiers": {"fixed": [], "protected": [], "flexible": ["gym"], "default": "flexible"}}
    assert check(loose, calendar=overlapping).problems == [
        "it overlaps a busy calendar event (a Flexible event)"]
    exam = [busy("2026-11-13T13:00:00-05:00", "2026-11-13T14:10:00-05:00", "Final exam")]
    strict_exam = {"event_tiers": {"fixed": ["exam"], "protected": [], "flexible": [], "default": "flexible"}}
    result = check(strict_exam, calendar=exam)
    assert result.problems == ["it overlaps a busy calendar event (a Fixed event)"] and result.warnings == []


def test_notice_and_horizon_only_warn():
    tomorrow = interval(dt("2026-11-12T13:00:00-05:00"), dt("2026-11-12T13:30:00-05:00"))  # 27 hours away
    result = check({"min_notice_hours": 48}, meeting=tomorrow)
    assert result.problems == [] and result.warnings == [
        "Breaks your rules, but both sides already agreed to it: it starts less than 48 hours from now."]
    assert "you'll be asked to confirm" in result.detail

    in_three_weeks = interval(dt("2026-12-02T14:00:00-05:00"), dt("2026-12-02T14:30:00-05:00"))
    result = check(meeting=in_three_weeks)  # the default horizon is 14 days
    assert result.problems == [] and result.warnings == [
        "Breaks your rules, but both sides already agreed to it: it ends more than 14 days ahead "
        "(or after the known calendar)."]

    # A warning never hides a problem that blocks.
    both = check({"min_notice_hours": 48, "weekly_hours": WEEKDAYS_9_TO_5},
                 meeting=interval(dt("2026-11-12T08:00:00-05:00"), dt("2026-11-12T08:30:00-05:00")))
    assert both.problems == ["it is outside your hours for that day"] and len(both.warnings) == 1


def test_rules_that_arent_valid_block():
    result = check({"buffer_minutes": 999, "unknown_rule": 1})
    assert len(result.problems) == 1 and "buffer_minutes" in result.problems[0]
    assert "unknown_rule" in result.problems[0] and "Settings" in result.problems[0]


@pytest.mark.parametrize("start", ["2026-11-11T12:00:00-05:00", "2026-11-12T08:00:00-05:00",
                                   "2026-11-13T13:30:00-05:00", "2026-11-13T14:00:00-05:00",
                                   "2026-11-14T10:00:00-05:00", "2026-11-28T10:00:00-05:00"])
def test_problems_and_warnings_together_are_the_drafters_verdict(start):
    """Every problem slots.check_time finds is either blocking or a warning: nothing is dropped."""
    rules = {"weekly_hours": WEEKDAYS_9_TO_5, "min_notice_hours": 36,
             "event_tiers": {"fixed": ["exam"], "protected": [], "flexible": ["gym"], "default": "protected"}}
    calendar = [busy("2026-11-13T12:00:00-05:00", "2026-11-13T13:20:00-05:00", "Exam review"),
                busy("2026-11-13T15:00:00-05:00", "2026-11-13T16:00:00-05:00", "Gym")]
    meeting = interval(dt(start), dt(start) + timedelta(minutes=30))
    result = check(rules, meeting=meeting, calendar=calendar)

    effective = rules_format.rules_for("", rules)
    cal, _, _ = tiers.build_calendar([(b.interval.start, b.interval.end, "") for b in calendar],
                                     [(b.interval.start, b.interval.end, b.title, "") for b in calendar],
                                     effective, dt(NOW), NY)
    drafter_verdict = slots.check_time(meeting.start, meeting.end, cal)
    ours = [p.split(" (a ")[0] for p in result.problems] + [
        w.removeprefix("Breaks your rules, but both sides already agreed to it: ").removesuffix(".")
        for w in result.warnings]
    assert sorted(ours) == sorted(drafter_verdict)
