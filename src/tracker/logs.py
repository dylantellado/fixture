"""Structured JSON logs that Cloud Logging understands (same format as the drafter's).

Each record is one JSON object on one line of stdout: severity, message, time,
logger, plus allow-listed fields (jsonPayload on Cloud Run), e.g.

    {"severity": "INFO", "message": "track: status=ok stage=time_agreed decided_by=model_and_code latency_ms=3120",
     "time": "2026-12-02T20:15:02.311Z", "logger": "tracker", "event": "track", "stage": "time_agreed",
     "checks_passed": 9, "checks_failed": 0, "event_ready": true, "attendees": 1, "input_tokens": 2410, ...}

Privacy: email text, subjects, addresses, names, times, the summary, reasons,
check details and the event are never passed to the logger. As a second guard,
the formatter writes only the fields in ALLOWED_FIELDS and drops anything else,
and stack traces keep the exception type but not its message (a message could
quote data). Failed checks are logged by name only; their details quote emails.
"""

import json
import logging
import sys
import traceback
from datetime import datetime, timezone

# The only extra fields a log line may carry. Never add email text, subjects, senders,
# recipients, names, times, summaries, reasons, check details or the event.
ALLOWED_FIELDS = {
    "event",             # startup, track
    "status",            # ok, error
    "error_type",        # gemini_unavailable, model_answer_invalid, invalid_request, or an exception type
    "thread_id",         # the caller's id for the thread (e.g. Gmail's), never its text
    "stage", "waiting_on", "next_step", "decided_by",
    "fast_label",        # the label that settled the stage without a model call
    "model_state",       # what the model said: agreed, in_progress, ...
    "thread_length", "user_messages", "labeled_messages", "participants",
    "busy_count", "busy_with_details", "busy_with_titles",  # counts only; titles are never logged
    "idle_days", "stall_after_days",
    "checks_passed", "checks_failed", "failed_checks",  # failed_checks: names only
    "event_ready", "attendees",          # attendees: a count
    "acceptance", "offered_by", "accepted_by", "length_source",
    "warnings_count", "reasons_count", "rules_warnings_count",
    "attempts", "retry_reason", "gemini_calls", "gemini_code", "gemini_error",
    "input_tokens", "output_tokens", "thinking_tokens",
    "latency_ms", "gemini_ms",
    "model", "project", "location", "thinking_budget",
    "rules_check", "rules_version", "rules_sent",
}


def _stack_without_message(exc_info) -> str:
    exc_type, _, tb = exc_info
    return f"Traceback (most recent call last):\n{''.join(traceback.format_tb(tb))}{exc_type.__name__}"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "time": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "logger": record.name,
        }
        fields = getattr(record, "fields", None) or {}
        entry.update({k: v for k, v in fields.items() if k in ALLOWED_FIELDS and v is not None})
        if record.exc_info and record.exc_info[0] is not None:
            entry["stack_trace"] = _stack_without_message(record.exc_info)
        return json.dumps(entry, default=str)


def setup(level: int = logging.INFO) -> logging.Handler:
    """Send every log record (ours, uvicorn's, libraries') to stdout as JSON."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        if uvicorn_logger.handlers:
            uvicorn_logger.handlers[:] = [handler]
    for name in ("httpx", "httpcore", "google_genai", "google.auth"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return handler
