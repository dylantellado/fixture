"""Event tiers: what Fixed, Protected and Flexible do to the times offered, enforced in code
(slots.check_time and the checker), and the move suggestions when nothing is free."""

from zoneinfo import ZoneInfo

import checker
import slots
import tiers
from checker import DraftAnswer
from conftest import NOW, NY, dt, interval, weekly
from conftest import tiers as tier_rules
from rules import rules_for

# Thursday Nov 12, 2-3 PM New York: one event, with free time around it.
EVENT = ("2026-11-12T14:00:00-05:00", "2026-11-12T15:00:00-05:00")
RIGHT_AFTER = ("2026-11-12T15:00:00-05:00", "2026-11-12T15:30:00-05:00")  # back to back
RIGHT_BEFORE = ("2026-11-12T13:30:00-05:00", "2026-11-12T14:00:00-05:00")
OVERLAPPING = ("2026-11-12T14:30:00-05:00", "2026-11-12T15:00:00-05:00")
KEYWORDS = tier_rules(fixed=["practice"], protected=["office hours"], flexible=["gym", "study block"])


def build(busy=(), events=(), **rule_overrides):
    """A calendar from free/busy blocks (start, end[, calendar]) and events (start, end, title[, calendar])."""
    rules = rules_for("", {"event_tiers": KEYWORDS, **rule_overrides})
    busy = [(dt(b[0]), dt(b[1]), b[2] if len(b) > 2 else "0") for b in busy]
    events = [(dt(e[0]), dt(e[1]), e[2], e[3] if len(e) > 3 else "0") for e in events]
    return tiers.build_calendar(busy, events, rules, dt(NOW), ZoneInfo(NY))


def problems(cal, when):
    return slots.check_time(dt(when[0]), dt(when[1]), cal)


def calendar_with(title):
    """Free/busy shows the event, and its title gives the tier (the usual case)."""
    cal, _, _ = build(busy=[EVENT], events=[(*EVENT, title)])
    return cal


def test_every_tier_is_blocked():
    for title in ("Soccer practice", "Office hours", "Gym", "Dentist"):
        assert problems(calendar_with(title), OVERLAPPING) == ["it overlaps a busy calendar event"], title


def test_fixed_and_protected_events_get_the_buffer():
    for title in ("Soccer practice", "Office hours", "Dentist"):  # Dentist matches nothing: the default, Protected
        cal = calendar_with(title)
        assert problems(cal, RIGHT_AFTER) == ["it is within 15 minutes of a busy calendar event"], title
        assert problems(cal, RIGHT_BEFORE) == ["it is within 15 minutes of a busy calendar event"], title


def test_flexible_events_get_no_buffer():
    cal = calendar_with("Gym")
    assert problems(cal, RIGHT_AFTER) == [] and problems(cal, RIGHT_BEFORE) == []


def test_free_busy_without_titles_gets_the_default_tier():
    # A calendar shared as free/busy only: no events, so the default tier (Protected) applies.
    cal, _, _ = build(busy=[(*EVENT, "1")])
    assert problems(cal, RIGHT_AFTER) == ["it is within 15 minutes of a busy calendar event"]
    # With Flexible as the default, no buffer, but the time itself is still never offered.
    cal, _, _ = build(busy=[(*EVENT, "1")], event_tiers=tier_rules(default="flexible"))
    assert problems(cal, RIGHT_AFTER) == []
    assert problems(cal, OVERLAPPING) == ["it overlaps a busy calendar event"]


def test_an_event_explains_only_its_own_calendars_busy_time():
    # Gym is on calendar 0; calendar 1 is busy at the same time with something unknown: it keeps the buffer.
    cal, _, _ = build(busy=[EVENT, (*EVENT, "1")], events=[(*EVENT, "Gym", "0")])
    assert problems(cal, RIGHT_AFTER) == ["it is within 15 minutes of a busy calendar event"]


def test_busy_time_beyond_a_flexible_event_keeps_the_buffer():
    # Free/busy says 2-4 PM, but the only event is Gym 2-3: the unexplained 3-4 PM is Protected.
    cal, _, _ = build(busy=[("2026-11-12T14:00:00-05:00", "2026-11-12T16:00:00-05:00")], events=[(*EVENT, "Gym")])
    assert problems(cal, ("2026-11-12T16:00:00-05:00", "2026-11-12T16:30:00-05:00")) == [
        "it is within 15 minutes of a busy calendar event"]
    assert problems(cal, RIGHT_BEFORE) == []  # before Gym: no buffer


def test_an_event_missing_from_free_busy_is_still_blocked():
    cal, _, _ = build(events=[(*EVENT, "Gym")])
    assert problems(cal, OVERLAPPING) == ["it overlaps a busy calendar event"]


def test_strictest_tier_wins_for_an_event_matching_two():
    cal = calendar_with("Practice then gym")
    assert problems(cal, RIGHT_AFTER) == ["it is within 15 minutes of a busy calendar event"]


def test_without_tiers_the_drafter_behaves_as_before():
    cal, _, _ = tiers.build_calendar([(dt(EVENT[0]), dt(EVENT[1]), "")], [], rules_for(""), dt(NOW), ZoneInfo(NY))
    assert problems(cal, RIGHT_AFTER) == ["it is within 15 minutes of a busy calendar event"]
    assert problems(cal, ("2026-11-12T15:15:00-05:00", "2026-11-12T15:45:00-05:00")) == []


def test_free_slots_follow_the_tiers():
    flexible = slots.free_slots(calendar_with("Gym"), 30)
    fixed = slots.free_slots(calendar_with("Soccer practice"), 30)
    after = dt(RIGHT_AFTER[0])
    assert any(s.start == after for s in flexible) and not any(s.start == after for s in fixed)
    for cal in (calendar_with("Gym"), calendar_with("Soccer practice")):
        assert not any(s.overlaps(interval(*EVENT)) for s in slots.free_slots(cal, 30))


# --- The checker enforces every rule, whatever the model says ------------------------------

def offer(*times) -> DraftAnswer:
    return DraftAnswer(action="offer_times", draft_text="Hi", offered=[interval(*t) for t in times])


def offered_check(cal, *times):
    return next(c for c in checker.run_checks(offer(*times), cal, "") if c.name == "offered_times_allowed")


def test_checker_refuses_the_buffer_of_a_fixed_event_and_allows_back_to_back_flexible():
    fixed = offered_check(calendar_with("Soccer practice"), RIGHT_AFTER)
    assert not fixed.passed and "within 15 minutes of a busy calendar event" in fixed.detail
    assert offered_check(calendar_with("Gym"), RIGHT_AFTER).passed


def test_checker_refuses_a_flexible_events_own_time():
    check = offered_check(calendar_with("Gym"), OVERLAPPING)
    assert not check.passed and "overlaps a busy calendar event" in check.detail


def test_checker_enforces_each_days_hours():
    hours = weekly("09:00", "17:00", ("mon", "tue", "wed", "thu", "fri")) | {"sat": {"start": "10:00", "end": "12:00"}}
    cal, _, _ = build(weekly_hours=hours)
    assert offered_check(cal, ("2026-11-13T09:00:00-05:00", "2026-11-13T09:30:00-05:00")).passed  # Fri 9 AM
    saturday_late = offered_check(cal, ("2026-11-14T12:00:00-05:00", "2026-11-14T12:30:00-05:00"))
    assert not saturday_late.passed and "outside your hours for that day" in saturday_late.detail
    sunday = offered_check(cal, ("2026-11-15T10:00:00-05:00", "2026-11-15T10:30:00-05:00"))
    assert not sunday.passed and "a day you don't take meetings" in sunday.detail


def test_checker_enforces_notice_horizon_and_buffer_settings():
    cal, _, _ = build(busy=[EVENT], events=[(*EVENT, "Practice")], min_notice_hours=72, horizon_days=5,
                      buffer_minutes=60)
    assert not offered_check(cal, ("2026-11-11T10:00:00-05:00", "2026-11-11T10:30:00-05:00")).passed  # 48 h away
    assert not offered_check(cal, ("2026-11-15T10:00:00-05:00", "2026-11-15T10:30:00-05:00")).passed  # day 6
    assert not offered_check(cal, ("2026-11-12T15:30:00-05:00", "2026-11-12T16:00:00-05:00")).passed  # 30 min after
    assert offered_check(cal, ("2026-11-12T16:00:00-05:00", "2026-11-12T16:30:00-05:00")).passed  # 60 min after


def test_accepted_time_is_checked_the_same_way():
    answer = DraftAnswer(action="accept_time", draft_text="Hi", accepted=interval(*RIGHT_AFTER))
    by_name = {c.name: c for c in checker.run_checks(answer, calendar_with("Soccer practice"), "")}
    assert not by_name["accepted_time_allowed"].passed
    by_name = {c.name: c for c in checker.run_checks(answer, calendar_with("Gym"), "")}
    assert by_name["accepted_time_allowed"].passed


# --- Move suggestions --------------------------------------------------------------------------

# A short week: Thursday Nov 12 is the only meeting day in the next 5 days (9 AM-5 PM), booked solid.
ONE_DAY = weekly("09:00", "17:00", ("thu",))
MORNING = ("2026-11-12T09:00:00-05:00", "2026-11-12T12:00:00-05:00")
AFTERNOON = ("2026-11-12T12:00:00-05:00", "2026-11-12T17:00:00-05:00")


def suggest(morning_title, afternoon_title):
    cal, blocks, events = build(busy=[MORNING, AFTERNOON], events=[(*MORNING, morning_title),
                                                                     (*AFTERNOON, afternoon_title)],
                                weekly_hours=ONE_DAY, horizon_days=5)
    assert slots.free_slots(cal, 30) == []  # nothing free as it is
    return cal, tiers.move_suggestions(cal, blocks, events, 30)


def test_flexible_events_are_suggested_and_the_times_they_open_follow_every_other_rule():
    cal, found = suggest("Study block", "Soccer practice")
    assert [(s.event.title, s.event.tier, s.needs_approval) for s in found] == [("Study block", "flexible", False)]
    opens = found[0].opens
    assert 1 <= len(opens) <= tiers.MAX_OPENED_TIMES
    # Inside the moved event's time, and clear of the Fixed practice's 15-minute buffer.
    assert all(interval(*MORNING).start <= t.start and t.end <= dt("2026-11-12T11:45:00-05:00") for t in opens)
    # Suggestions never change what may be offered: these times are still refused today.
    assert all(slots.check_time(t.start, t.end, cal) for t in opens)


def test_protected_events_are_suggested_only_when_no_flexible_move_helps_and_need_approval():
    _, found = suggest("Office hours", "Soccer practice")
    assert [(s.event.title, s.needs_approval) for s in found] == [("Office hours", True)]
    _, found = suggest("Office hours", "Gym")
    assert [s.event.title for s in found] == ["Gym"]  # Flexible first; Protected not listed


def test_fixed_events_are_never_suggested():
    _, found = suggest("Soccer practice", "Practice")
    assert found == []


def test_moving_an_event_doesnt_free_another_calendars_busy_time():
    # Calendar 1 (free/busy only) is also busy all morning: moving the Study block frees nothing there.
    cal, blocks, events = build(busy=[MORNING, AFTERNOON, (*MORNING, "1")],
                                events=[(*MORNING, "Study block"), (*AFTERNOON, "Practice")], weekly_hours=ONE_DAY,
                                horizon_days=5)
    assert tiers.move_suggestions(cal, blocks, events, 30) == []
