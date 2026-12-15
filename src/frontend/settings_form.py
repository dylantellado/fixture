"""The settings page's form <-> the drafter's rules format (src/drafter/rules.py, version 2).

Only translation happens here. The drafter owns the defaults (GET /rules/defaults)
and the validation (POST /rules/validate), so the rules are checked in one place
and every message comes from there. Values that aren't numbers are passed through
as typed, so the drafter's message can say what's wrong with them.

Form fields:
  <day>_on, <day>_start, <day>_end    per weekday (mon ... sun): a checkbox and two times;
                                      an end of 00:00 means midnight ("24:00" in the rules)
  buffer_minutes, min_notice_hours, horizon_days, default_meeting_minutes
  fixed_keywords, protected_keywords, flexible_keywords   comma- or line-separated
  default_tier                        fixed, protected or flexible
slot_step_minutes isn't on the form: it keeps the drafter's default.
"""

import re

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday",
             "sat": "Saturday", "sun": "Sunday"}
NUMBER_FIELDS = ["buffer_minutes", "min_notice_hours", "horizon_days", "default_meeting_minutes"]
TIERS = ["fixed", "protected", "flexible"]


def _number(text) -> int | float | str:
    text = str(text if text is not None else "").strip()
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text


def _keywords(text) -> list[str]:
    return [word.strip() for word in re.split(r"[,\n]", text or "") if word.strip()]


def rules_from_form(form) -> dict:
    """The user's rules from the submitted form (any Mapping of field -> string)."""
    weekly = {}
    for day in WEEKDAYS:
        if form.get(f"{day}_on"):
            end = (form.get(f"{day}_end") or "").strip()
            weekly[day] = {"start": (form.get(f"{day}_start") or "").strip(), "end": "24:00" if end == "00:00" else end}
        else:
            weekly[day] = None
    rules: dict = {"weekly_hours": weekly}
    for name in NUMBER_FIELDS:
        rules[name] = _number(form.get(name))
    rules["event_tiers"] = {tier: _keywords(form.get(f"{tier}_keywords")) for tier in TIERS}
    rules["event_tiers"]["default"] = form.get("default_tier") or "protected"
    return rules


def effective(defaults: dict, user_rules: dict | None) -> dict:
    """Defaults with the user's rules on top (each rule replaces the default whole, as in the drafter)."""
    return {**defaults, **(user_rules or {})}


def _shown(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def form_values(rules: dict) -> dict:
    """What the form shows for these rules (effective ones, or what was just submitted)."""
    weekly = rules.get("weekly_hours") or {}
    days = []
    for day in WEEKDAYS:
        hours = weekly.get(day)
        days.append({
            "key": day, "name": DAY_NAMES[day], "on": bool(hours),
            "start": hours.get("start", "") if hours else "09:00",
            "end": ("00:00" if hours.get("end") == "24:00" else hours.get("end", "")) if hours else "17:00",
        })
    tiers = rules.get("event_tiers") or {}
    return {
        "days": days,
        **{name: _shown(rules.get(name)) for name in NUMBER_FIELDS},
        "keywords": {tier: ", ".join(tiers.get(tier) or []) for tier in TIERS},
        "default_tier": tiers.get("default", "protected"),
    }


MAX_SUGGESTIONS = 8
MAX_KEYWORD_CHARS = 40  # the drafter's limit (src/drafter/rules.py)


def suggest_fixed(titles: list[str]) -> list[str]:
    """Event titles worth offering as Fixed keywords on the setup page: the user's recurring events.

    A title that appears at least twice in the coming weeks (a class, a practice, a shift) is
    likely a commitment the user can't move. Titles too long for a keyword, or with a comma
    (the form's separator), are left out. Most frequent first, at most MAX_SUGGESTIONS. The
    titles come from the user's calendar and are only shown back to them: never sent or saved.
    """
    counts: dict[str, int] = {}
    shown: dict[str, str] = {}  # lowercase -> how it was first written
    for title in titles:
        title = " ".join((title or "").split())
        if not title or "," in title or len(title) > MAX_KEYWORD_CHARS or not re.search(r"\w", title):
            continue
        key = title.lower()
        counts[key] = counts.get(key, 0) + 1
        shown.setdefault(key, title)
    recurring = sorted((key for key, n in counts.items() if n >= 2), key=lambda k: (-counts[k], k))
    return [shown[key] for key in recurring[:MAX_SUGGESTIONS]]


def errors_by_field(errors: list[dict]) -> dict[str, list[str]]:
    """The drafter's [{"field", "message"}] grouped by the form section they belong to.

    Keys: a day ("mon"), "days" (the week as a whole), a number field, a tier
    ("fixed"), "default_tier", "tiers" (e.g. a keyword in two tiers), or "general".
    Every error is also listed at the top of the form.
    """
    grouped: dict[str, list[str]] = {}
    for error in errors:
        parts = error.get("field", "").split(".")
        if parts[0] == "weekly_hours":
            key = parts[1] if len(parts) > 1 else "days"
        elif parts[0] == "event_tiers":
            key = ("default_tier" if parts[1] == "default" else parts[1]) if len(parts) > 1 else "tiers"
        elif parts[0] in NUMBER_FIELDS:
            key = parts[0]
        else:
            key = "general"
        grouped.setdefault(key, []).append(error.get("message", ""))
    return grouped
