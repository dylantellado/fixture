"""Request and response shapes for POST /chat (see README.md "Data contract" → "Chat").

Pydantic checks every request before any work is done, so a bad request gets 422
and never reaches Gemini or the api.
"""

from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_MESSAGES = 20
MAX_EMAILS = 50

# The kinds of things a source can point at.
SourceKind = Literal["email", "event", "free_time", "thread"]


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=2000)


class User(BaseModel):
    name: str = Field(default="", max_length=200)
    email: str = Field(default="", max_length=320)
    timezone: str = Field(max_length=64)  # IANA name, e.g. "America/New_York"

    @field_validator("timezone")
    @classmethod
    def known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("unknown time zone; use an IANA name such as America/New_York")
        return value


class Event(BaseModel):
    """One event on the user's calendar (busy time). The title is shown to the user and the
    model, and sets the event's tier for free times; it is never logged."""

    start: AwareDatetime
    end: AwareDatetime
    title: str = Field(default="", max_length=500)


class Thread(BaseModel):
    """One scheduling thread as the web app tracks it (the tracker's stage)."""

    model_config = ConfigDict(populate_by_name=True)
    thread_id: str = Field(min_length=1, max_length=200)
    subject: str = Field(default="", max_length=1000)
    with_: str = Field(default="", alias="with", max_length=500)  # "with" is a Python keyword
    stage: str = Field(default="", max_length=40)
    agreed_start: AwareDatetime | None = None
    agreed_end: AwareDatetime | None = None


class Schedule(BaseModel):
    events: list[Event] = Field(default_factory=list, max_length=5000)
    busy_until: AwareDatetime | None = None  # end of the period `events` covers; nothing later is free
    rules: dict = Field(default_factory=dict)  # the user's rules, format v2 ({} = defaults)
    threads: list[Thread] = Field(default_factory=list, max_length=500)


class Email(BaseModel):
    """One recent inbox email (account mode). "from" is a Python keyword, so the field is from_."""

    model_config = ConfigDict(populate_by_name=True)
    id: str = Field(min_length=1, max_length=200)
    thread_id: str = Field(default="", max_length=200)
    from_: str = Field(default="", alias="from", max_length=1000)
    date: str = Field(default="", max_length=200)  # the Date header or ISO 8601
    subject: str = Field(default="", max_length=1000)
    snippet: str = Field(default="", max_length=5000)
    label: str | None = Field(default=None, max_length=40)


class ChatRequest(BaseModel):
    mode: Literal["demo", "account"]
    messages: list[ChatMessage] = Field(min_length=1, max_length=MAX_MESSAGES)  # oldest first
    now: AwareDatetime
    user: User
    mailbox: str | None = Field(default=None, pattern=r"^[a-z0-9_]+$", max_length=100)
    schedule: Schedule | None = None
    emails: list[Email] | None = Field(default=None, max_length=MAX_EMAILS)

    @model_validator(mode="after")
    def fits_the_mode(self):
        if self.messages[-1].role != "user":
            raise ValueError("the last message must be the user's")
        if self.mode == "demo":
            if not self.mailbox:
                raise ValueError("demo mode needs a mailbox")
            if self.schedule is not None or self.emails is not None:
                raise ValueError("demo mode takes no schedule or emails")
        else:
            if self.mailbox is not None:
                raise ValueError("account mode takes no mailbox")
            if self.schedule is None:
                raise ValueError("account mode needs a schedule")
        return self


class Source(BaseModel):
    kind: SourceKind
    id: str | None = None
    thread_id: str | None = None
    title: str
    detail: str = ""


class ChatResponse(BaseModel):
    reply: str
    sources: list[Source] = []
    tools_used: list[str] = []
    grounded: bool
    # How many Gemini calls this answer made (the web app counts them against the public demo's
    # daily budget). A count only, like the log field of the same name.
    gemini_calls: int = 0
