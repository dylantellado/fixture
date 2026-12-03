"""No message text, reply, email text, subjects, names, addresses, titles or times in any log line.

Every text field of the request (and of the fake model's reply) carries a SECRET marker,
and no marker, name, title or time may appear in any captured log line, whatever happens.
"""

import json
import logging

import pytest
from fastapi.testclient import TestClient

import logs
import main
from conftest import FakeSearchApi, account_request, call, demo_request, text
from gemini import GeminiError

client = TestClient(main.app)
SECRETS = ["SECRET", "Priya", "priya.shah", "Jordan", "northbridge", "Northbridge", "CS 181", "Soccer", "Dana",
           "Dec 3", "Dec 7", "2:00", "4:00", "11:00", "2026-12-03", "Thu,", "Coffee", "Oct 13"]


def secret_request():
    request = account_request("SECRET-QUESTION when is CS 181 on Dec 3?")
    request["user"]["name"] = "Priya Shah SECRET-NAME"
    for event in request["schedule"]["events"]:
        event["title"] += " SECRET-TITLE"
    for email in request["emails"]:
        email["snippet"] = "SECRET-SNIPPET " + email["snippet"]
    request["schedule"]["threads"][0]["subject"] = "SECRET-SUBJECT Northbridge"
    return request


def capture(caplog, make_deps, request, *script, api=None):
    deps = make_deps(*script, api=api)
    main.app.dependency_overrides[main.get_deps] = lambda: deps
    try:
        with caplog.at_level(logging.DEBUG):
            response = client.post("/chat", json=request)
    finally:
        main.app.dependency_overrides.clear()
    formatter = logs.JsonFormatter()
    raw = [formatter.format(r) for r in caplog.records]
    return response, [json.loads(line) for line in raw], "\n".join(raw)


def assert_clean(text_):
    for secret in SECRETS:
        assert secret not in text_, f"{secret!r} reached the logs"


def test_a_grounded_answer_logs_counts_only(caplog, make_deps):
    response, lines, raw = capture(
        caplog, make_deps, secret_request(),
        call("list_events", start_date="2026-12-03", end_date="2026-12-04"),
        call("search_emails", query="SECRET northbridge"), call("scheduling_threads"),
        text("SECRET-REPLY CS 181 is Thu, Dec 3, 2:00–3:15 PM EST."))
    assert response.status_code == 200 and response.json()["grounded"]
    assert_clean(raw)
    line = [entry for entry in lines if entry.get("event") == "chat"][0]
    assert line["status"] == "ok" and line["mode"] == "account" and line["grounded"] is True
    assert line["tools"] == ["list_events", "search_emails", "scheduling_threads"] and line["tool_calls"] == 3
    assert line["sources"] >= 3 and line["input_tokens"] == 400 and "latency_ms" in line


def test_the_fallback_and_errors_log_no_text(caplog, make_deps):
    _, lines, raw = capture(caplog, make_deps, secret_request(), call("list_events", start_date="2026-12-03",
                                                                      end_date="2026-12-04"),
                            text("SECRET-REPLY at 9:00 AM"), text("SECRET-RETRY at 9:00 AM"))
    assert_clean(raw)
    line = [entry for entry in lines if entry.get("event") == "chat"][0]
    assert line["fallback"] is True and line["ungrounded_count"] == 2

    _, lines, raw = capture(caplog, make_deps, secret_request(), GeminiError("SECRET in a message", kind="api_error"))
    assert_clean(raw)
    _, lines, raw = capture(caplog, make_deps, secret_request(), RuntimeError("SECRET in a bug"))
    assert_clean(raw)
    assert any(entry.get("stack_trace", "").endswith("RuntimeError") for entry in lines)


def test_demo_search_logs_no_text(caplog, make_deps):
    request = demo_request("SECRET-QUESTION Northbridge?")
    _, _, raw = capture(caplog, make_deps, request, call("search_emails", query="SECRET Northbridge"),
                        text("SECRET-REPLY Jordan proposed Tuesday, October 20 at 2:30 PM."), api=FakeSearchApi())
    assert_clean(raw)


@pytest.mark.parametrize("field", ["reply", "text", "query", "title", "subject", "name", "email", "start"])
def test_fields_outside_the_allow_list_are_dropped(field):
    record = logging.LogRecord("chat", logging.INFO, __file__, 1, "msg", None, None)
    record.fields = {field: "SECRET", "mode": "demo"}
    entry = json.loads(logs.JsonFormatter().format(record))
    assert field not in entry and entry["mode"] == "demo"


def test_setup_sends_everything_to_one_json_handler():
    root = logging.getLogger()
    before = root.handlers[:]
    try:
        handler = logs.setup()
        assert root.handlers == [handler] and isinstance(handler.formatter, logs.JsonFormatter)
    finally:
        root.handlers[:] = before
