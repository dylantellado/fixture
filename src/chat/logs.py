"""Structured JSON logs that Cloud Logging understands (same format as the drafter's and tracker's).

Each record is one JSON object on one line of stdout: severity, message, time,
logger, plus allow-listed fields, e.g.

    {"severity": "INFO", "message": "chat: status=ok mode=account grounded=True latency_ms=2310",
     "time": "2026-12-02T21:15:02.311Z", "logger": "chat", "event": "chat", "mode": "account",
     "tools": ["find_free_times"], "tool_calls": 1, "grounded": true, "sources": 3, ...}

Privacy: message text, the reply, email text, subjects, names, addresses, event
titles and times are never passed to the logger. As a second guard, the
formatter writes only the fields in ALLOWED_FIELDS and drops anything else, and
stack traces keep the exception type but not its message (a message could quote data).
"""

import json
import logging
import sys
import traceback
from datetime import datetime, timezone

# The only extra fields a log line may carry. Never add text, names, titles or times.
ALLOWED_FIELDS = {
    "event",              # startup, chat, gemini_retry
    "status",             # ok, error
    "error_type",         # gemini kind (rate_limited, unreachable, ...), api_unavailable, or an exception type
    "mode",               # demo, account
    "messages",           # how many messages the conversation has
    "tools_offered",      # how many tools this mode offers
    "tools",              # tool names used (fixed names from our own code)
    "tool_calls", "tool_errors", "rounds",
    "grounded", "grounding_retry", "fallback", "ungrounded_count",  # counts and flags only
    "sources", "results",
    "gemini_calls", "gemini_code", "attempts",
    "input_tokens", "output_tokens", "thinking_tokens",
    "latency_ms", "gemini_ms",
    "model", "project", "location", "thinking_budget", "api_url",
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
