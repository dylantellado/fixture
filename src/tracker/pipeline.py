"""The steps of tracking one thread, as a plain function so anything can call it.

run(request, deps) is what POST /track does. A Gmail watcher can later call the
same function (or the endpoint) whenever a scheduling thread gets a new email.

  1. Facts (facts.py): participants from the headers, who wrote last and when.
  2. Fast path: if the latest email's label can never lead to a booking (their
     request or proposal that needs a reply, the user's own offer), the stage
     follows from who wrote last and how long ago. No model call.
  3. Read (reader.py): one Gemini call says where the scheduling stands, and if
     a time was agreed, its start, the accepting message and the event details.
     One retry, only for a transient API error or an unparseable answer.
  4. Check (agreement.py, booking.py, booking_rules.py), all in code: the time was
     offered by one side and identified by the other, nothing changed it since, it's
     in the future, not on the calendar yet, clashes with nothing, and follows the
     user's rules (hours and buffers by tier; a broken notice or how-far-ahead limit
     only adds rules_warnings). Only then is an event returned (stage time_agreed). A failed
     check is never retried: it's a fact about the thread, so the stage is
     needs_review with the reasons.

Every request logs one JSON line (logs.py): stage, counts, check names, tokens
and timing; never email text, subjects, names, addresses or times.
"""

import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

import booking
import facts
import reader
import stages
from agreement import check_agreement
from booking_rules import BookingRules, UserRules, default_meeting_minutes, rules_version
from gemini import GeminiError
from schemas import TrackRequest
from times import days_between, format_interval, interval, iso_local, time_out

log = logging.getLogger("tracker")


@dataclass
class Deps:
    """What the pipeline calls out to. Tests pass fakes; main.py passes the real ones."""

    gemini: object  # .generate_json(system, user, schema, temperature) -> (dict, usage)
    model: str
    rules_check: BookingRules = field(default_factory=UserRules)
    sleep: Callable[[float], None] = time.sleep  # the wait before a retry (tests pass a no-op)


def run(request: TrackRequest, deps: Deps) -> dict:
    """Track request.thread. Returns a TrackResponse dict."""
    started = time.perf_counter()
    tz = ZoneInfo(request.user.timezone)
    now = request.now or datetime.now(timezone.utc)
    thread = [m.as_dict() for m in request.thread]
    infos = facts.message_infos(thread, tz)
    people = facts.participants(thread, request.user.email)
    last = infos[-1]
    idle = round(days_between(last.sent_at, now), 1) if last.sent_at else None
    name = facts.counterpart(thread, people)

    response = {"status": "ok", "stage": None, "waiting_on": None, "next_step": None, "summary": "", "reasons": [],
                "meeting_time": None, "evidence": None, "event": None, "checks": [], "warnings": [],
                "rules_warnings": [],
                "last_message": {"index": last.index, "sent_by": "me" if last.from_user else "them",
                                 "date": iso_local(last.sent_at, tz) if last.sent_at else None},
                "idle_days": idle, "decided_by": None, "error": None, "error_type": None, "model": deps.model,
                "rules_check": deps.rules_check.name, "rules_version": rules_version(request.rules),
                "attempts": 0, "latency_ms": 0,
                "usage": {"gemini_calls": 0, "input_tokens": 0, "output_tokens": 0, "thinking_tokens": 0}}
    fields = {"event": "track", "thread_id": request.thread_id, "thread_length": len(thread),
              "user_messages": sum(m["from_user"] for m in thread), "labeled_messages": sum(
                  bool(m["label"]) for m in thread), "participants": len(people), "busy_count": len(request.busy),
              "busy_with_details": sum(booking._has_details(b) for b in request.busy),
              "busy_with_titles": sum(bool(b.title) for b in request.busy),
              "stall_after_days": request.stall_after_days, "model": deps.model,
              "rules_check": deps.rules_check.name, "rules_version": response["rules_version"],
              "rules_sent": request.rules is not None}
    if last.sent_at is None:
        response["warnings"].append("The latest email has no readable date, so Fixture can't tell how long "
                                    "it has waited.")

    def finish(status: str = "ok", error_type: str | None = None, error: str | None = None) -> dict:
        response.update(status=status, error_type=error_type, error=error,
                        latency_ms=round((time.perf_counter() - started) * 1000))
        if status == "ok":
            response["next_step"] = stages.next_step(response["stage"], response["waiting_on"])
        usage, checks, evidence = response["usage"], response["checks"], response["evidence"] or {}
        log_fields = {**fields, "status": status, "error_type": error_type, "stage": response["stage"],
                      "waiting_on": response["waiting_on"], "next_step": response["next_step"],
                      "decided_by": response["decided_by"], "idle_days": idle,
                      "checks_passed": sum(c["passed"] for c in checks),
                      "checks_failed": sum(not c["passed"] for c in checks),
                      "failed_checks": [c["name"] for c in checks if not c["passed"]] or None,
                      "event_ready": response["event"] is not None,
                      "attendees": len((response["event"] or {}).get("attendees", [])),
                      "acceptance": evidence.get("acceptance"), "offered_by": evidence.get("offered_by"),
                      "accepted_by": evidence.get("accepted_by"), "length_source": evidence.get("length_source"),
                      "warnings_count": len(response["warnings"]), "reasons_count": len(response["reasons"]),
                      "rules_warnings_count": len(response["rules_warnings"]),
                      "attempts": response["attempts"], "gemini_calls": usage["gemini_calls"],
                      "input_tokens": usage["input_tokens"], "output_tokens": usage["output_tokens"],
                      "thinking_tokens": usage["thinking_tokens"], "latency_ms": response["latency_ms"]}
        level = logging.ERROR if status == "error" else logging.INFO
        log.log(level, "track: status=%s stage=%s decided_by=%s latency_ms=%d", status, response["stage"],
                response["decided_by"], response["latency_ms"], extra={"fields": log_fields})
        return response

    # 2. Fast path: the label settles it.
    fast = facts.fast_path(thread)
    if fast:
        waiting_on, label = fast
        stage = stages.waiting_stage(waiting_on, idle, request.stall_after_days)
        response.update(stage=stage, waiting_on=waiting_on, decided_by="code",
                        summary=stages.waiting_summary(stage, stages.fast_summary(waiting_on, label, name), idle))
        fields["fast_label"] = label
        return finish()

    # 3. Read the thread with Gemini (one retry for a transient error or an unparseable answer).
    system, prompt = reader.build_prompt(thread=thread, infos=infos, people=people,
                                         user=request.user.model_dump(), tz=tz, now=now)
    answer = None
    gemini_started = time.perf_counter()
    for attempt in (1, 2):
        response["attempts"] = attempt
        try:
            raw, usage = reader.ask_model(deps.gemini, system, prompt)
        except GeminiError as error:
            fields.update(gemini_code=error.code, gemini_error=error.kind)
            retry = error.transient or error.kind == "invalid_answer"
            if retry and attempt == 1:
                fields["retry_reason"] = "transient_error" if error.transient else "invalid_answer"
                deps.sleep(1 + random.uniform(0, 0.5) if error.transient else 0)
                continue
            fields["gemini_ms"] = round((time.perf_counter() - gemini_started) * 1000)
            if error.kind == "invalid_answer":
                return finish("error", "model_answer_invalid", "Fixture couldn't read the model's answer.")
            return finish("error", "gemini_unavailable", f"Gemini couldn't read the thread ({error.kind}).")
        totals = response["usage"]
        totals["gemini_calls"] += 1
        for key in ("input_tokens", "output_tokens", "thinking_tokens"):
            totals[key] += usage.get(key, 0)
        answer = reader.parse_answer(raw, len(thread))
        if answer.problems and attempt == 1:
            fields["retry_reason"] = "invalid_answer"
            continue
        break
    fields["gemini_ms"] = round((time.perf_counter() - gemini_started) * 1000)
    if answer is None or answer.problems:
        return finish("error", "model_answer_invalid", "Fixture couldn't read the model's answer.")
    fields["model_state"] = answer.state
    reason = stages.clean(answer.reason)
    response.update(decided_by="model_and_code", waiting_on=answer.waiting_on)

    # 4. Decide the stage; check an agreed time in code.
    if answer.state == "agreed":
        _agreed(request, deps, answer, thread, infos, people, tz, now, name, response)
    elif answer.state == "cancelled":
        response.update(stage="cancelled", summary=reason or "The meeting was called off.")
        response["warnings"] += _still_on_calendar(request, answer, people, tz, now)
    elif answer.state == "unclear":
        response.update(stage="needs_review", summary=reason or "Fixture can't tell where this thread stands.",
                        reasons=[reason or "Fixture can't tell whether a time was agreed."])
    elif answer.state == "not_scheduling":
        response.update(stage="not_scheduling", summary=reason or "Not about scheduling a meeting.")
    else:  # in_progress
        stage = stages.waiting_stage(answer.waiting_on, idle, request.stall_after_days)
        response.update(stage=stage, summary=stages.waiting_summary(stage, reason or "Scheduling is under way.",
                                                                    idle))
        if answer.waiting_on == "nobody":
            response["waiting_on"] = "them"
    return finish()


def _agreed(request, deps, answer, thread, infos, people, tz, now, name, response) -> None:
    """The model says a time was agreed: check it in code and set the stage (and event)."""
    agreement = check_agreement(answer.start, answer.accepted_index, thread, infos, tz, now,
                                default_meeting_minutes(request.rules))
    response["checks"] = [c.as_dict() for c in agreement.checks]
    if not agreement.passed:
        reasons = [c.detail for c in agreement.checks if not c.passed]
        response.update(stage="needs_review", reasons=reasons,
                        summary=f"{name} may have agreed to a time, but Fixture couldn't confirm it. {reasons[0]}")
        return

    meeting = agreement.meeting
    label = format_interval(meeting, tz)
    response.update(meeting_time=time_out(meeting, tz),
                    evidence={**agreement.evidence, "length_source": agreement.length_source})
    cal = booking.calendar_checks(meeting, busy=request.busy, busy_until=request.busy_until,
                                  thread_id=request.thread_id, people=people, now=now, tz=tz,
                                  rules_check=deps.rules_check, rules=request.rules)
    response["checks"] += [c.as_dict() for c in cal.checks]
    response["warnings"] += cal.warnings
    response["rules_warnings"] = cal.rules_warnings
    if cal.outcome == "completed":
        response.update(stage="completed", summary=f"The meeting on {label} has passed.")
    elif cal.outcome == "booked":
        response.update(stage="booked", summary=f"Booked: {label} is on your calendar.")
    elif cal.outcome == "needs_review":
        reasons = [c.detail for c in cal.checks if not c.passed]
        response.update(stage="needs_review", reasons=reasons,
                        summary=f"Agreed on {label}, but not booked. {reasons[0]}")
    else:
        details = booking.event_details(answer, people, thread, request.user.name)
        response["warnings"] += details.warnings
        response.update(stage="time_agreed", event=booking.build_event(meeting, tz, details, request.thread_id),
                        summary=f"Agreed: {label}. Ready to add to your calendar.")


def _still_on_calendar(request, answer, people, tz, now) -> list[str]:
    """For a cancelled meeting: events on the calendar that are this thread's meeting (by Fixture's
    marker, or an attendee from the thread at the cancelled time). The times come from the calendar."""
    emails = {p.email for p in people}
    cancelled = interval(answer.start, answer.start + timedelta(minutes=1)) if answer.start else None
    warnings = []
    for block in request.busy:
        span = interval(block.start, block.end)
        if span.end <= now:
            continue
        ours = block.fixture_thread_id == request.thread_id
        theirs = cancelled is not None and span.overlaps(cancelled) and bool(
            {a.strip().lower() for a in block.attendees} & emails)
        if ours or theirs:
            warnings.append(f"Your calendar still has this meeting on {format_interval(span, tz)}; remove it "
                            "if it's off.")
    return warnings
