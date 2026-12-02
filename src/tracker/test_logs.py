"""No email text, subjects, names, addresses or times in any log line, whatever happens.

Every text field of the request (and of the fake model's answer) carries a SECRET
marker, and no marker, and no time from the thread, may appear in any captured log line.
"""

import json
import logging

from fastapi.testclient import TestClient

import logs
import main
import pipeline
from conftest import FakeGemini, agreed_answer, base_request, default_thread
from gemini import GeminiError

client = TestClient(main.app)
SECRETS = ["SECRET", "secret-user", "secret-sender", "secret-rules", "Sam Rivera", "Jordan", "northbridge", "zoom.us",
           "Nov 13", "2:00", "14:00", "2026-11-13", "Analyst"]


def secret_request(**changes):
    request = base_request(**changes)
    request["user"] = {"name": "Sam Rivera SECRET-NAME", "email": "secret-user@example.edu",
                       "timezone": "America/New_York"}
    for message in request["thread"]:
        message["subject"] = "SECRET-SUBJECT Analyst"
        message["body"] = "SECRET-BODY " + message["body"]
        message["cc"] = "SECRET-CC <secret-cc@example.com>"
    request["busy"] = [{"start": "2026-11-12T09:00:00-05:00", "end": "2026-11-12T12:00:00-05:00",
                        "event_id": "SECRET-EVENT", "attendees": ["secret-attendee@example.com"],
                        "title": "SECRET-EVENT-TITLE secret-rules"}]
    request["rules"] = {"buffer_minutes": 10, "event_tiers": {"fixed": ["secret-rules"], "protected": [],
                                                              "flexible": [], "default": "protected"}}
    return request


def secret_answer(**changes):
    return agreed_answer(title="SECRET-TITLE call", location="SECRET-LOCATION", **changes) | {
        "reason": "SECRET-REASON"}


def capture(caplog, request, gemini):
    deps = pipeline.Deps(gemini=gemini, model="gemini-test", sleep=lambda s: None)
    main.app.dependency_overrides[main.get_deps] = lambda: deps
    try:
        with caplog.at_level(logging.DEBUG):
            response = client.post("/track", json=request)
    finally:
        main.app.dependency_overrides.clear()
    formatter = logs.JsonFormatter()
    raw = [formatter.format(r) for r in caplog.records]
    return response, [json.loads(line) for line in raw], "\n".join(raw)


def assert_clean(text):
    for secret in SECRETS:
        assert secret not in text, f"{secret!r} reached the logs"


def track_line(lines):
    found = [line for line in lines if line.get("event") == "track"]
    assert len(found) == 1, "exactly one track log line per request"
    return found[0]


def test_an_event_is_logged_without_text_or_times(caplog):
    response, lines, text = capture(caplog, secret_request(), FakeGemini(secret_answer()))
    assert response.json()["stage"] == "time_agreed"  # the event (with the secrets) was returned...
    assert_clean(text)  # ...but none of it was logged
    line = track_line(lines)
    assert line["stage"] == "time_agreed" and line["event_ready"] is True and line["attendees"] == 1
    assert line["thread_id"] == "thread-1" and line["checks_failed"] == 0
    assert line["rules_version"].startswith("2.0+") and len(line["rules_version"]) == 12  # a hash, not the rules
    assert line["busy_with_titles"] == 1 and line["rules_warnings_count"] == 0  # counts, never titles


def test_failed_checks_are_logged_by_name_only(caplog):
    request = secret_request(thread=default_thread("SECRET Great, Thursday at 4pm it is!"))
    response, lines, text = capture(caplog, request, FakeGemini(secret_answer(start="2026-11-12T16:00:00-05:00")))
    assert response.json()["stage"] == "needs_review"
    assert_clean(text)
    assert track_line(lines)["failed_checks"] == ["time_offered"]


def test_errors_and_the_fast_path_log_no_text(caplog):
    for gemini in [FakeGemini(GeminiError("SECRET 503", kind="api_error", code=503, transient=True)),
                   FakeGemini({"state": "SECRET"})]:
        caplog.clear()
        response, lines, text = capture(caplog, secret_request(), gemini)
        assert response.json()["status"] == "error"
        assert_clean(text)
        assert track_line(lines)["status"] == "error"

    caplog.clear()
    request = secret_request(thread=default_thread("SECRET how about Monday?", label="proposed_times",
                                                   needs_response=True))
    response, lines, text = capture(caplog, request, FakeGemini())
    assert response.json()["decided_by"] == "code"
    assert_clean(text)


def test_a_bug_logs_the_type_only(caplog, monkeypatch):
    def broken(request, deps):
        raise ValueError(request.thread[2].body)  # a message that quotes email text
    monkeypatch.setattr(pipeline, "run", broken)
    response, lines, text = capture(caplog, secret_request(), FakeGemini())
    assert response.status_code == 500
    assert_clean(text)
    assert track_line(lines)["error_type"] == "ValueError"


def test_fields_outside_the_allow_list_are_dropped():
    record = logging.LogRecord("tracker", logging.INFO, __file__, 1, "msg", (), None)
    record.fields = {"stage": "booked", "summary": "SECRET", "body": "SECRET"}
    assert json.loads(logs.JsonFormatter().format(record)) == {
        "severity": "INFO", "message": "msg", "time": json.loads(logs.JsonFormatter().format(record))["time"],
        "logger": "tracker", "stage": "booked"}
