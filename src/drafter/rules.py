"""The user's scheduling rules: the format, the defaults, validation and versions.

This module is the single source of truth for the rules format (version 2). The
web app stores each user's rules and sends them with every draft in the
request's "rules" field, so the drafter stays stateless; other services (e.g. a
tracker) can receive the same object. GET /rules/defaults and POST /rules/validate
(main.py) expose the defaults and this validation, so no caller re-implements them.

The format (rules/default_rules.json is a complete example):

  version                  the defaults' version. Set by Fixture, never in a user's rules.
  weekly_hours             {"mon": {"start": "09:00", "end": "17:00"} or null, ..., "sun": ...}:
                           every weekday, in the user's time zone; null = no meetings that day;
                           "24:00" ends at midnight
  buffer_minutes           minutes kept free before and after busy events (not Flexible ones)
  min_notice_hours         the earliest a meeting may start, counted from now
  horizon_days             how far ahead times may be offered
  default_meeting_minutes  the meeting length when the email names none
  slot_step_minutes        offered times start on this step (30: on the hour and half hour)
  event_tiers              {"fixed": [keywords], "protected": [keywords], "flexible": [keywords],
                            "default": "protected"}: an event's tier comes from keywords in its
                           title (whole words or phrases, any case; the strictest matching tier
                           wins); events matching none, and busy times without a title, get
                           "default". What each tier does: tiers.py.

A user's rules ("overrides") are any of these fields except version. Each one
replaces the default as a whole: weekly_hours lists all seven days and
event_tiers all four keys. The effective rules for a draft, later winning:
  1. rules/default_rules.json            the defaults for everyone (versioned)
  2. RulesStore.overrides_for(user)      stored overrides: none, the drafter is stateless
                                         (NoStoredRules); kept as a hook for other callers
  3. the request's "rules" field         the user's saved rules, sent by the web app

rules_version: the defaults' version (e.g. "2.0") when no overrides apply,
otherwise the defaults' version plus "+" and the first 8 hex digits of the
sha256 of the overrides in canonical form (e.g. "2.0+3f9a1c2e"). Validation
normalizes the overrides first (keywords lowercased, deduplicated and sorted;
nested rules complete), so the same rules always get the same version and
different rules a different one.

One rule is not a setting: busy calendar events are never offered, whatever
their tier. It is in code (slots.check_time) and no override can turn it off.
"""

import hashlib
import json
import re
from datetime import time
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DEFAULT_RULES_PATH = Path(__file__).resolve().parent / "rules" / "default_rules.json"

WEEKDAYS: list[str] = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]  # index = datetime.weekday()
DAY_NAMES = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday",
             "sat": "Saturday", "sun": "Sunday"}

Tier = Literal["fixed", "protected", "flexible"]
TIERS: list[str] = ["fixed", "protected", "flexible"]  # strictest first
BUFFERED_TIERS = {"fixed", "protected"}  # tiers that get buffer_minutes around them

# The numeric rules: (lowest, highest, name used in messages, unit).
LIMITS = {
    "buffer_minutes": (0, 180, "Buffer between meetings", "minutes"),
    "min_notice_hours": (0, 336, "Minimum notice", "hours"),
    "horizon_days": (1, 60, "How far ahead to book", "days"),
    "default_meeting_minutes": (10, 240, "Default meeting length", "minutes"),
    "slot_step_minutes": (5, 120, "Slot step", "minutes"),
}
MAX_KEYWORDS = 30  # per tier
MAX_KEYWORD_CHARS = 40

_CLOCK = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$|^24:00$")


def _to_minutes(clock: str) -> int:
    hours, minutes = map(int, clock.split(":"))
    return hours * 60 + minutes


class DayHours(BaseModel):
    """One day's window, in the user's time zone, that meetings must fit inside."""

    model_config = ConfigDict(extra="forbid")
    start: str  # "09:00"
    end: str  # "17:00" ("24:00" = midnight)

    @field_validator("start", "end")
    @classmethod
    def clock_format(cls, value: str) -> str:
        if not _CLOCK.match(value):
            raise ValueError("use a 24-hour time such as 09:00 or 17:30.")
        return value

    @model_validator(mode="after")
    def start_before_end(self):
        if self.start_minutes >= self.end_minutes:
            raise ValueError("the start time must be before the end time.")
        return self

    @property
    def start_minutes(self) -> int:
        return _to_minutes(self.start)

    @property
    def end_minutes(self) -> int:
        return _to_minutes(self.end)

    def start_time(self) -> time:
        return time(self.start_minutes // 60, self.start_minutes % 60)


class WeeklyHours(BaseModel):
    """Every weekday's window, or None for no meetings that day. All seven are required."""

    model_config = ConfigDict(extra="forbid")
    mon: DayHours | None
    tue: DayHours | None
    wed: DayHours | None
    thu: DayHours | None
    fri: DayHours | None
    sat: DayHours | None
    sun: DayHours | None

    @model_validator(mode="after")
    def at_least_one_day(self):
        if all(self.for_day(day) is None for day in WEEKDAYS):
            raise ValueError("allow meetings on at least one day.")
        return self

    def for_day(self, day: str) -> DayHours | None:
        return getattr(self, day)


def _keyword_pattern(keyword: str) -> re.Pattern:
    # Whole words or phrases: "practice" matches "Soccer Practice" but not "practices".
    return re.compile(rf"(?<!\w){re.escape(keyword)}(?!\w)", re.IGNORECASE)


class EventTiers(BaseModel):
    """Which tier each calendar event is in, by keywords in its title."""

    model_config = ConfigDict(extra="forbid")
    fixed: list[str] = Field(default_factory=list)
    protected: list[str] = Field(default_factory=list)
    flexible: list[str] = Field(default_factory=list)
    default: Tier = "protected"  # events that match no keyword, and busy times without a title

    @field_validator("fixed", "protected", "flexible")
    @classmethod
    def clean_keywords(cls, keywords: list[str]) -> list[str]:
        """Lowercase, single spaces, no blanks or repeats, sorted (so the version doesn't depend on order)."""
        cleaned: list[str] = []
        for keyword in keywords:
            word = " ".join(keyword.split()).lower()
            if not word:
                continue
            if len(word) > MAX_KEYWORD_CHARS:
                raise ValueError(f'"{word[:20]}..." is too long: keywords have at most {MAX_KEYWORD_CHARS} characters.')
            if not re.search(r"\w", word):
                raise ValueError(f'"{word}" needs at least one letter or digit.')
            if word not in cleaned:
                cleaned.append(word)
        if len(cleaned) > MAX_KEYWORDS:
            raise ValueError(f"at most {MAX_KEYWORDS} keywords per tier.")
        return sorted(cleaned)

    @model_validator(mode="after")
    def one_tier_per_keyword(self):
        seen: dict[str, str] = {}
        for tier in TIERS:
            for word in getattr(self, tier):
                if word in seen:
                    raise ValueError(f'"{word}" is in both {seen[word].capitalize()} and {tier.capitalize()}; '
                                     "keep it in one tier.")
                seen[word] = tier
        return self

    def tier_for(self, title: str) -> str:
        """The strictest tier with a keyword in this title, else the default tier."""
        title = " ".join((title or "").split())
        for tier in TIERS:
            if any(_keyword_pattern(word).search(title) for word in getattr(self, tier)):
                return tier
        return self.default


def _not_a_bool(cls, value, info):
    """JSON true would otherwise count as 1."""
    if isinstance(value, bool):
        raise ValueError(f"{LIMITS[info.field_name][2]} must be a number.")
    return value


def _check_limit(name: str, value):
    low, high, label, unit = LIMITS[name]
    if not low <= value <= high:  # also refuses NaN
        raise ValueError(f"{label} must be between {low} and {high} {unit}.")
    return value


class Rules(BaseModel):
    """A complete, checked set of rules."""

    model_config = ConfigDict(extra="forbid")
    version: str
    weekly_hours: WeeklyHours
    buffer_minutes: int
    min_notice_hours: float
    horizon_days: int
    default_meeting_minutes: int
    slot_step_minutes: int
    event_tiers: EventTiers = Field(default_factory=EventTiers)

    _no_bools = field_validator(*LIMITS, mode="before")(_not_a_bool)

    @field_validator(*LIMITS)
    @classmethod
    def in_range(cls, value, info):
        return _check_limit(info.field_name, value)

    @model_validator(mode="after")
    def rules_fit_together(self):
        if self.min_notice_hours >= self.horizon_days * 24:
            raise ValueError("Minimum notice must be shorter than how far ahead you book, "
                             "or no time could ever be offered.")
        days = [self.weekly_hours.for_day(day) for day in WEEKDAYS]
        if max(d.end_minutes - d.start_minutes for d in days if d) < self.default_meeting_minutes:
            raise ValueError(f"No day's hours are long enough for a {self.default_meeting_minutes}-minute meeting.")
        return self


class RuleOverrides(BaseModel):
    """A user's rules: any rule but version. Unknown names are an error, not ignored."""

    model_config = ConfigDict(extra="forbid")
    weekly_hours: WeeklyHours | None = None
    buffer_minutes: int | None = None
    min_notice_hours: float | None = None
    horizon_days: int | None = None
    default_meeting_minutes: int | None = None
    slot_step_minutes: int | None = None
    event_tiers: EventTiers | None = None

    _no_bools = field_validator(*LIMITS, mode="before")(_not_a_bool)

    @field_validator(*LIMITS)
    @classmethod
    def in_range(cls, value, info):
        # Also checked here (not only on the merged Rules), so one pass reports every problem.
        return value if value is None else _check_limit(info.field_name, value)

    def as_dict(self) -> dict:
        """The rules given, in canonical form (nested rules complete, keywords cleaned)."""
        return {name: (value.model_dump() if isinstance(value, BaseModel) else value)
                for name in sorted(self.model_fields_set) for value in [getattr(self, name)]}


class RulesStore(Protocol):
    """Where per-user overrides could be kept server-side. The drafter keeps none (it's stateless)."""

    def overrides_for(self, user_email: str) -> dict: ...


class NoStoredRules:
    """The drafter's store: nothing stored. The web app sends each user's rules with the request."""

    def overrides_for(self, user_email: str) -> dict:
        return {}


class InMemoryRulesStore:
    """Overrides by email address, kept in memory. Used by tests."""

    def __init__(self, overrides: dict[str, dict] | None = None):
        self._overrides = {k.lower(): v for k, v in (overrides or {}).items()}

    def overrides_for(self, user_email: str) -> dict:
        return dict(self._overrides.get(user_email.lower(), {}))


def load_defaults(path: Path = DEFAULT_RULES_PATH) -> dict:
    """The default rules file as a dict (its "notes" are documentation only)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    data.pop("notes", None)
    return Rules(**data).model_dump()  # fail at startup if the file itself is invalid


DEFAULTS = load_defaults()


def overrides_hash(overrides: dict) -> str:
    canonical = json.dumps(overrides, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:8]


def rules_for(user_email: str, request_overrides: dict | None = None, store: RulesStore | None = None,
              defaults: dict | None = None) -> Rules:
    """The rules for one draft: defaults, then the user's stored overrides, then the request's.

    Raises pydantic's ValidationError if an override is unknown or invalid, or the
    merged rules don't fit together.
    """
    base = dict(defaults or DEFAULTS)
    applied: dict = {}
    for source in ((store or NoStoredRules()).overrides_for(user_email or ""), request_overrides or {}):
        applied.update(RuleOverrides.model_validate(source).as_dict())
    merged = {**base, **applied}
    if applied:
        merged["version"] = f"{base['version']}+{overrides_hash(applied)}"
    return Rules(**merged)


def check(user_rules: dict) -> tuple[Rules, dict]:
    """Validate a user's rules. Returns (effective rules, the user's rules in canonical form).

    The canonical form is what to store and send back in a draft request's "rules":
    sending it again gives the same rules_version. Raises ValidationError.
    """
    canonical = RuleOverrides.model_validate(user_rules).as_dict()
    return rules_for("", canonical), canonical


# --- Messages for people --------------------------------------------------------------

_TYPE_MESSAGES = {
    "int_parsing": "must be a whole number", "int_type": "must be a whole number",
    "int_from_float": "must be a whole number", "float_parsing": "must be a number",
    "float_type": "must be a number", "finite_number": "must be a number", "string_type": "must be text",
    "list_type": "must be a list of keywords", "model_type": "must be an object", "dict_type": "must be an object",
    "model_attributes_type": "must be an object", "literal_error": "must be fixed, protected or flexible",
}


def _field_label(loc: list[str]) -> str:
    """'Tuesday', 'Fixed keywords', 'Buffer between meetings', ... for a field path."""
    if not loc:
        return "Rules"
    if loc[0] in LIMITS:
        return LIMITS[loc[0]][2]
    if loc[0] == "weekly_hours":
        return DAY_NAMES.get(loc[1], "Days and hours") if len(loc) > 1 else "Days and hours"
    if loc[0] == "event_tiers" and len(loc) > 1:
        return "Default tier" if loc[1] == "default" else f"{loc[1].capitalize()} keywords"
    return loc[0].replace("_", " ").capitalize()


def friendly_errors(error: ValidationError) -> list[dict]:
    """[{"field": "weekly_hours.tue", "message": "Tuesday: The start time must be before the end time."}]

    field is the path of the rule (for showing the message next to it); message
    reads on its own. Messages quote only the rules themselves (e.g. a keyword).
    """
    errors = []
    for item in error.errors():
        loc = [str(p) for p in item["loc"]]
        # Point at the day or tier, not at start/end or a list index.
        if loc[:1] == ["weekly_hours"]:
            loc = loc[:2]
        elif loc[:1] == ["event_tiers"]:
            loc = loc[:2]
        kind = item["type"]
        label = _field_label(loc)
        if kind == "value_error":
            message = str(item["ctx"]["error"])
            if loc and loc[0] not in LIMITS:  # range messages already name the rule
                message = f"{label}: {message}"
        elif kind == "missing":
            message = (f"{label}: give hours, or null for no meetings that day." if loc[:1] == ["weekly_hours"]
                       else f"{label} is required.")
        elif kind == "extra_forbidden":
            message = ("version is set by Fixture; leave it out of your rules." if loc[-1:] == ["version"]
                       else f'"{loc[-1]}" is not a rule Fixture knows.')
        else:
            message = f"{label} {_TYPE_MESSAGES.get(kind, 'is not valid')}."
        errors.append({"field": ".".join(loc) or "rules", "message": message})
    return errors


def _clock(minutes: int) -> str:
    hour, minute = divmod(minutes % (24 * 60), 60)
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def describe_hours(weekly: WeeklyHours) -> str:
    """'8:00 AM-8:00 PM every day', or 'Mon-Fri 9:00 AM-5:00 PM, Sat 10:00 AM-2:00 PM'."""
    windows = [weekly.for_day(day) for day in WEEKDAYS]
    text = [f"{_clock(w.start_minutes)}-{_clock(w.end_minutes)}" if w else None for w in windows]
    if all(t == text[0] for t in text) and text[0]:
        return f"{text[0]} every day"
    runs: list[tuple[int, int]] = []  # (first day, last day) of consecutive days with the same hours
    for i, value in enumerate(text):
        if value and runs and runs[-1][1] == i - 1 and text[runs[-1][0]] == value:
            runs[-1] = (runs[-1][0], i)
        elif value:
            runs.append((i, i))
    parts = []
    for first, last in runs:
        names = [WEEKDAYS[d].capitalize() for d in range(first, last + 1)]
        days = f"{names[0]}-{names[-1]}" if len(names) > 2 else ", ".join(names)
        parts.append(f"{days} {text[first]}")
    return ", ".join(parts)


def describe(rules: Rules) -> str:
    """One line for the prompt and the UI, e.g. '8:00 AM-8:00 PM every day, 24 h notice, 15 min buffer...'."""
    buffer = f"{rules.buffer_minutes} min buffer around busy events" if rules.buffer_minutes else "no buffer"
    tiers = rules.event_tiers
    if rules.buffer_minutes and (tiers.flexible or tiers.default == "flexible"):
        buffer += " (none around Flexible ones)"
    return (f"{describe_hours(rules.weekly_hours)}, {rules.min_notice_hours:g} h notice, {buffer}, "
            f"up to {rules.horizon_days} days ahead")
