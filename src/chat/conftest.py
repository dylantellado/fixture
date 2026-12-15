"""Shared test helpers. Gemini and the api are never called: every test uses FakeGemini and
FakeSearchApi with made-up people and events (example.com addresses).

It is Wed, Dec 2, 2026, 4:00 PM in New York. Priya's calendar: CS 181 lecture Thu Dec 3
2:00-3:15 PM, Soccer practice Fri Dec 4 4:00-6:00 PM. One tracked thread is agreed for
Mon, Dec 7, 11:00-11:30 AM.
"""

import copy

import pytest

import chat
from gemini import ToolCall, Turn

NOW = "2026-12-02T16:00:00-05:00"
USER = {"name": "Priya Shah", "email": "priya.shah@example.com", "timezone": "America/New_York"}

EVENTS = [
    {"start": "2026-12-03T14:00:00-05:00", "end": "2026-12-03T15:15:00-05:00", "title": "CS 181 lecture"},
    {"start": "2026-12-04T16:00:00-05:00", "end": "2026-12-04T18:00:00-05:00", "title": "Soccer practice"},
]
THREADS = [
    {"thread_id": "t-north", "subject": "Northbridge first-round interview", "with": "Jordan Lee",
     "stage": "time_agreed", "agreed_start": "2026-12-07T11:00:00-05:00", "agreed_end": "2026-12-07T11:30:00-05:00"},
    {"thread_id": "t-coffee", "subject": "Coffee chat?", "with": "Dana Kim", "stage": "waiting_on_me",
     "agreed_start": None, "agreed_end": None},
]
EMAILS = [
    {"id": "m1", "thread_id": "t-north", "from": "Jordan Lee <jordan.lee@northbridge.example.com>",
     "date": "Tue, 01 Dec 2026 09:12:00 -0500", "subject": "Northbridge first-round interview",
     "snippet": "Great, let's do Monday at 11:00 AM. I'll send a video link.", "label": "acceptance"},
    {"id": "m2", "thread_id": "t-coffee", "from": "Dana Kim <dana.kim@example.com>",
     "date": "2026-11-30T18:00:00-05:00", "subject": "Coffee chat?",
     "snippet": "Would you have 20 minutes next week to talk about the TA role?", "label": "new_request"},
    {"id": "m3", "thread_id": "t-news", "from": "Campus News <news@example.com>",
     "date": "not a date", "subject": "Weekly digest", "snippet": "Library hours change this week.",
     "label": "none"},
]


def account_request(text="When am I free on Thursday?", **changes) -> dict:
    request = {
        "mode": "account",
        "messages": [{"role": "user", "content": text}],
        "now": NOW,
        "user": dict(USER),
        "mailbox": None,
        "schedule": {"events": copy.deepcopy(EVENTS), "busy_until": "2026-12-16T16:00:00-05:00", "rules": {},
                     "threads": copy.deepcopy(THREADS)},
        "emails": copy.deepcopy(EMAILS),
    }
    request.update(changes)
    return request


def every_day_8_to_8(request: dict) -> dict:
    """The account request with rules for 8 AM-8 PM every day (the default hours before rules
    version 2.1), for tests whose expected free times assume those hours."""
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    request["schedule"]["rules"] = {"weekly_hours": {d: {"start": "08:00", "end": "20:00"} for d in days}}
    return request


def demo_request(text="When is my Northbridge interview?", **changes) -> dict:
    request = {"mode": "demo", "messages": [{"role": "user", "content": text}], "now": NOW, "user": dict(USER),
               "mailbox": "user_01", "schedule": None, "emails": None}
    request.update(changes)
    return request


DEMO_RESULTS = [
    {"text": "Subject: Northbridge interview\nFrom: Jordan Lee\n\nLet's do Tuesday, October 20 at 2:30 pm Eastern.",
     "score": 0.81,
     "metadata": {"message_id": "msg-1", "thread_id": "t001", "user_id": "user_01",
                  "sender": "Jordan Lee <EMAIL_003>", "timestamp": "2026-10-13T15:05:00-04:00",
                  "subject": "Re: Northbridge Capital first-round interview"}},
]


def text(reply: str) -> Turn:
    return Turn(text=reply, usage={"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 5})


def call(name: str, **args) -> Turn:
    return Turn(calls=[ToolCall(name=name, args=args, id=f"call-{name}")],
                usage={"input_tokens": 100, "output_tokens": 10, "thinking_tokens": 5})


class FakeGemini:
    """Returns the scripted Turns in order (the last one repeats), or raises a scripted
    exception, and records every call (a copy of the conversation and the tools offered)."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def chat(self, system, history, tools, allow_calls=True):
        self.calls.append({"system": system, "history": copy.deepcopy(history),
                           "tools": [t["name"] for t in tools], "allow_calls": allow_calls})
        item = self.script[min(len(self.calls), len(self.script)) - 1]
        if isinstance(item, Exception):
            raise item
        return copy.deepcopy(item)


class FakeSearchApi:
    def __init__(self, results=None, error: Exception | None = None):
        self.results = DEMO_RESULTS if results is None else results
        self.error = error
        self.calls = []

    def search(self, user_id, query, k):
        self.calls.append({"user_id": user_id, "query": query, "k": k})
        if self.error:
            raise self.error
        return copy.deepcopy(self.results)


@pytest.fixture
def make_deps():
    def make(*script, api=None):
        return chat.Deps(gemini=FakeGemini(*script), search_api=api or FakeSearchApi(), model="gemini-test")
    return make
