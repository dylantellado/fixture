"""Meal invitations: offer dinner times for a dinner, not 9 AM.

When the email asks to meet over breakfast, brunch, lunch or dinner, the drafter only offers
times inside that meal's usual window (MEAL_WINDOWS), and a meal-sized default length when the
email names none. The window only ever *narrows* the user's own hours: it is intersected with
each day's weekly_hours, so a meal can never be offered outside the hours the user set, and busy
times, buffers, notice and horizon apply exactly as before (slots.py and tiers.py are unchanged).

If the user's hours don't overlap the meal window on any day, their rules win: the usual hours
are used and the draft gets a warning saying so.
"""

import re

from rules import WEEKDAYS, DayHours, Rules, WeeklyHours

# Each meal's window in the user's time zone ("HH:MM", 24-hour) and its default length in minutes.
MEAL_WINDOWS = {
    "breakfast": ("07:00", "10:00", 45),
    "brunch": ("10:00", "13:00", 60),
    "lunch": ("11:30", "14:00", 60),
    "dinner": ("17:30", "21:00", 90),
}
_ALIASES = {"supper": "dinner"}

# "lunch", "dinner" ... as whole words, but not "after lunch", "before dinner", "during lunch" or
# "lunch break": those place some other meeting around a meal, they don't invite you to one.
_MEAL = re.compile(r"(?<![\w-])(?<!after )(?<!before )(?<!during )(breakfast|brunch|lunch|dinner|supper)"
                   r"(?!\w)(?! break)", re.IGNORECASE)


def detect_meal(texts: list[str]) -> str | None:
    """The meal the email is about, or None. texts are most recent first; the first that names a meal wins."""
    for text in texts:
        match = _MEAL.search(text or "")
        if match:
            word = match.group(1).lower()
            return _ALIASES.get(word, word)
    return None


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def meal_rules(rules: Rules, meal: str) -> Rules | None:
    """The rules with each day's hours cut down to the meal's window, or None if no day overlaps it."""
    start, end, _ = MEAL_WINDOWS[meal]
    meal_day = DayHours(start=start, end=end)
    days = {}
    for day in WEEKDAYS:
        hours = rules.weekly_hours.for_day(day)
        lo = max(hours.start_minutes, meal_day.start_minutes) if hours else 0
        hi = min(hours.end_minutes, meal_day.end_minutes) if hours else 0
        days[day] = DayHours(start=_clock(lo), end=_clock(hi)) if hours and lo < hi else None
    if all(v is None for v in days.values()):
        return None
    # model_copy skips Rules' whole-object checks, which the user's own rules already passed.
    return rules.model_copy(update={"weekly_hours": WeeklyHours(**days)})


def meal_default_minutes(meal: str) -> int:
    return MEAL_WINDOWS[meal][2]


def window_label(meal: str) -> str:
    """'5:30-9:00 PM' style text for warnings."""
    start, end, _ = MEAL_WINDOWS[meal]

    def fmt(clock: str) -> str:
        h, m = map(int, clock.split(":"))
        return f"{(h - 1) % 12 + 1}:{m:02d} {'AM' if h < 12 else 'PM'}"
    return f"{fmt(start)} to {fmt(end)}"
