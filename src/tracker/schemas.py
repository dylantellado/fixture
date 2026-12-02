"""Request and response shapes for POST /track (see README "API")."""

from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

Label = Literal["new_request", "proposed_times", "acceptance", "reschedule", "assistant_handoff", "none"]
Stage = Literal["waiting_on_me", "waiting_on_them", "stalled", "time_agreed", "booked", "completed", "cancelled",
                "needs_review", "not_scheduling"]
WaitingOn = Literal["me", "them", "nobody"]
NextStep = Literal["reply", "follow_up", "create_event", "review", "none"]

STAGES: list[str] = list(Stage.__args__)


class Message(BaseModel):
    """One email of the thread. "from" is a Python keyword, so the field is from_ and accepts "from" in JSON."""

    model_config = ConfigDict(populate_by_name=True)
    id: str = Field(default="", max_length=200)  # optional: e.g. the Gmail message id
    from_: str = Field(default="", alias="from", max_length=1000)
    to: str = Field(default="", max_length=5000)
    cc: str = Field(default="", max_length=5000)
    date: str = Field(default="", max_length=200)  # the Date header, or ISO 8601 with an offset
    subject: str = Field(default="", max_length=1000)
    body: str = Field(default="", max_length=50_000)
    from_user: bool = False  # sent by the mailbox owner
    # The classifier's answer for this message, if the caller has it (e.g. the web app's cache).
    label: Label | None = None
    needs_response: bool | None = None

    def as_dict(self) -> dict:
        return {"id": self.id, "from": self.from_, "to": self.to, "cc": self.cc, "date": self.date,
                "subject": self.subject, "body": self.body, "from_user": self.from_user, "label": self.label,
                "needs_response": self.needs_response}


class User(BaseModel):
    name: str = Field(default="", max_length=200)
    email: str = Field(min_length=3, max_length=320)
    timezone: str = Field(max_length=64)  # IANA name, e.g. "America/New_York"

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone; use an IANA name such as America/New_York")
        return value


class BusyBlock(BaseModel):
    """A busy time on the user's calendar. Only start and end are required (free/busy); the
    optional event details let the tracker tell whether a block is this thread's meeting."""

    start: AwareDatetime
    end: AwareDatetime
    event_id: str = Field(default="", max_length=1024)
    # extendedProperties.private.fixtureThreadId of the event, if Fixture created it.
    fixture_thread_id: str = Field(default="", max_length=200)
    # Attendee and organizer email addresses of the event.
    attendees: list[str] = Field(default_factory=list, max_length=200)
    # The event's title, used only to find its tier for the rules check (booking_rules.py):
    # matched against the user's keywords in code, never sent to Gemini or logged.
    # "" (no title, or a free/busy block) gets the default tier.
    title: str = Field(default="", max_length=500)


class TrackRequest(BaseModel):
    thread_id: str = Field(min_length=1, max_length=200)  # the caller's id (e.g. Gmail's); marks the event
    thread: list[Message] = Field(min_length=1, max_length=100)  # oldest first
    user: User
    busy: list[BusyBlock] = Field(default_factory=list, max_length=5000)
    busy_until: AwareDatetime | None = None  # end of the period `busy` covers; nothing later is booked
    # The user's scheduling rules, in the drafter's format, sent by the caller (the web app
    # owns them). Passed to the BookingRules check (booking_rules.py).
    rules: dict | None = None
    stall_after_days: float = Field(default=4, ge=0.5, le=60)  # waiting on them this long -> "stalled"
    now: AwareDatetime | None = None  # default: the server's clock


class TimeOut(BaseModel):
    start: str  # ISO 8601 in the user's time zone
    end: str
    label: str  # e.g. "Tue, Nov 17, 2:00–2:30 PM EST"


class CheckOut(BaseModel):
    name: str
    passed: bool
    detail: str


class Evidence(BaseModel):
    """Where the agreement is in the thread (0-based message positions)."""

    offered_index: int
    offered_by: Literal["me", "them"]
    accepted_index: int
    accepted_by: Literal["me", "them"]
    acceptance: Literal["named", "only_time_offered"]  # how the acceptance identifies the time
    length_source: Literal["offered range", "email", "default"]  # where the meeting's length came from


class LastMessage(BaseModel):
    index: int
    sent_by: Literal["me", "them"]
    date: str | None  # ISO 8601 in the user's time zone, if the Date header could be read


class TrackResponse(BaseModel):
    status: Literal["ok", "error"]
    stage: Stage | None = None  # None only when status is "error"
    waiting_on: WaitingOn | None = None
    next_step: NextStep | None = None
    summary: str = ""  # one line for the dashboard (may name people and times; never logged)
    reasons: list[str] = []  # why the stage is needs_review, or why nothing was booked
    meeting_time: TimeOut | None = None  # the agreed time, once checked in code
    evidence: Evidence | None = None
    event: dict | None = None  # a Google Calendar events.insert body; only when stage is time_agreed
    checks: list[CheckOut] = []
    warnings: list[str] = []
    # Rules the agreed time breaks that the user may accept when approving (notice, how far
    # ahead). The event is still returned; the web app shows these and asks to confirm.
    rules_warnings: list[str] = []
    last_message: LastMessage | None = None
    idle_days: float | None = None  # days since the last message
    decided_by: Literal["code", "model_and_code"] | None = None
    error: str | None = None
    error_type: str | None = None
    model: str
    rules_check: str  # which BookingRules implementation ran
    rules_version: str | None = None  # the "version" of the rules the caller sent, if any
    attempts: int = 0
    latency_ms: int
    usage: dict = {}
