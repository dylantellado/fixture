"""Shared test helpers. Gemini is never called: every test uses FakeGemini and
made-up emails (example.com addresses).

The default thread: Jordan asks for a call (Mon Nov 9), Sam offers three times,
Jordan picks Friday at 2. It is now Wed Nov 11, 10:00 AM in New York.
"""

import copy
from datetime import datetime
from zoneinfo import ZoneInfo

import facts
from agreement import check_agreement

NY = ZoneInfo("America/New_York")
NOW = "2026-11-11T10:00:00-05:00"  # a Wednesday
USER = {"name": "Sam Rivera", "email": "sam.rivera@example.edu", "timezone": "America/New_York"}
JORDAN = "Jordan Lee <jordan.lee@northbridge.example.com>"
SAM = "Sam Rivera <sam.rivera@example.edu>"
FRIDAY_2PM = "2026-11-13T14:00:00-05:00"

SAM_OFFERS = ("Hi Jordan,\n\nHere are a few times:\n- Thu, Nov 12, 10:00–10:30 AM EST\n"
              "- Fri, Nov 13, 2:00–2:30 PM EST\n- Mon, Nov 16, 11:00–11:30 AM EST\n\nBest,\nSam")


def dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def msg(sender: str, date: str, body: str, *, me: bool = False, to: str | None = None, cc: str = "",
        label: str | None = None, needs_response: bool | None = None, subject: str = "Analyst role call") -> dict:
    """One message in request form. sender is a From header; me=True marks the user's own email."""
    return {"from": sender, "to": to if to is not None else (JORDAN if me else SAM), "cc": cc, "date": date,
            "subject": subject, "body": body, "from_user": me, "label": label, "needs_response": needs_response}


def default_thread(reply: str = "Friday at 2 works great. Here's the Zoom: https://zoom.us/j/5551234567\n\nJordan",
                   **reply_fields) -> list[dict]:
    return [
        msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500",
            "Hi Sam, could we set up a 30-minute call about the analyst role?", label="new_request",
            needs_response=True),
        msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", SAM_OFFERS, me=True, label="proposed_times",
            needs_response=False),
        msg(JORDAN, "Tue, 10 Nov 2026 09:15:00 -0500", reply, **reply_fields),
    ]


def run_agreement(thread: list[dict], start: str, accepted: int, now: str = NOW, default_minutes: int = 30):
    """check_agreement on a thread of msg() dicts (accepted is 0-based)."""
    infos = facts.message_infos(thread, NY)
    return check_agreement(dt(start), accepted, thread, infos, NY, dt(now), default_minutes)


def agreed_answer(start: str = FRIDAY_2PM, accepted_in: int = 3, **meeting) -> dict:
    """A model answer saying start was agreed in message accepted_in (1-based, as the model writes it)."""
    return {"state": "agreed", "waiting_on": "nobody", "reason": "Jordan picked Friday.",
            "meeting": {"start": start, "accepted_in": accepted_in, "attendee_ids": ["P1"],
                        "title": "Sam Rivera / Jordan Lee: Northbridge analyst call", "location": None,
                        "video_link": "https://zoom.us/j/5551234567", "phone": None} | meeting}


def base_request(**changes) -> dict:
    """A valid /track request for the default thread."""
    request = {
        "thread_id": "thread-1",
        "now": NOW,
        "user": dict(USER),
        "thread": default_thread(),
        "busy": [{"start": "2026-11-12T09:00:00-05:00", "end": "2026-11-12T12:00:00-05:00"}],
        "busy_until": "2026-11-25T10:00:00-05:00",
    }
    request.update(changes)
    return request


class FakeGemini:
    """Returns the given answers in order (the last one repeats), or raises errors, and records calls.

    Each item of `script` is an answer dict or an exception to raise for that call."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []

    def generate_json(self, system, user, schema, temperature):
        self.calls.append({"system": system, "user": user, "temperature": temperature})
        item = self.script[min(len(self.calls), len(self.script)) - 1]
        if isinstance(item, Exception):
            raise item
        return copy.deepcopy(item), {"input_tokens": 1000, "output_tokens": 100, "thinking_tokens": 10}
