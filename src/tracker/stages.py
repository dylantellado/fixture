"""Stages, next steps and dashboard summaries (no LLM).

Stage              Meaning                                                   next_step
waiting_on_me      they wrote and the user owes a reply                      reply
waiting_on_them    the user wrote and is waiting                             none
stalled            waiting on them for stall_after_days or more              follow_up
time_agreed        a time passed every check and isn't on the calendar yet   create_event
booked             the agreed time is already on the calendar                none*
completed          the agreed time has passed                                none*
cancelled          the meeting was called off                                none*
needs_review       Fixture can't safely decide; `reasons` says why           review
not_scheduling     the thread isn't arranging a meeting                      none

* reply instead when they asked the user something (waiting_on is "me").
"""

import re

from booking import EMAIL, PHONE, URL

MAX_SUMMARY_CHARS = 200

FAST_SUMMARY_THEM = {
    "new_request": "{name} asked to meet.",
    "proposed_times": "{name} proposed times.",
    "reschedule": "{name} asked to move the meeting.",
    "assistant_handoff": "{name} is arranging the meeting and needs your reply.",
}
FAST_SUMMARY_ME = {
    "new_request": "You asked {name} to meet.",
    "proposed_times": "You offered times to {name}.",
    "reschedule": "You asked {name} to move the meeting.",
}


def waiting_stage(waiting_on: str, idle_days: float | None, stall_after_days: float) -> str:
    """waiting_on_me, waiting_on_them or stalled. "nobody" while in progress counts as waiting on them."""
    if waiting_on == "me":
        return "waiting_on_me"
    if waiting_on == "them" and idle_days is not None and idle_days >= stall_after_days:
        return "stalled"
    return "waiting_on_them"


def next_step(stage: str, waiting_on: str | None) -> str:
    if stage == "waiting_on_me":
        return "reply"
    if stage == "stalled":
        return "follow_up"
    if stage == "time_agreed":
        return "create_event"
    if stage == "needs_review":
        return "review"
    # A settled meeting can still have an open question for the user ("Zoom or in person?").
    return "reply" if waiting_on == "me" and stage in ("booked", "cancelled", "completed") else "none"


def clean(text: str) -> str:
    """The model's one-line reason, safe to show: no email addresses, links or phone numbers, one
    line, at most MAX_SUMMARY_CHARS. It's shown to the user only, never logged."""
    text = EMAIL.sub("[removed]", text or "")
    text = URL.sub("[removed]", text)
    text = PHONE.sub("[removed]", text)
    text = re.sub(r"[<>{}]", "", " ".join(text.split()))
    return text[:MAX_SUMMARY_CHARS - 1] + "…" if len(text) > MAX_SUMMARY_CHARS else text


def waiting_summary(stage: str, base: str, idle_days: float | None) -> str:
    if stage == "stalled":
        return f"{base} No reply in {idle_days:.0f} days."
    if stage == "waiting_on_them":
        return f"{base} Waiting for their reply."
    return base


def fast_summary(waiting_on: str, label: str, name: str) -> str:
    table = FAST_SUMMARY_ME if waiting_on == "them" else FAST_SUMMARY_THEM
    return table[label].format(name=name)
