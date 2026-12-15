"""Tests for the chat page: GET /chat, POST /api/chat, chat_inputs.py and chat_client.py.

The chat service, the api and Google are never called: every test uses fakes and
made-up people, emails and events.
"""

import json
import os
import re
from base64 import b64encode
from types import SimpleNamespace

import httplib2
import httpx
import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from itsdangerous import TimestampSigner

import api_client
import calendar_writer
import chat_client
import chat_inputs
import classifier_client
import demo_limits
import gmail_writer
import google_data
import main

USER = "casey.chat@example.com"
USERS = [
    {"user_id": "user_01", "name": "Priya Shah", "indexed_at": "2026-10-20T01:20:48+00:00"},
    {"user_id": "user_02", "name": "Marcus Bell", "indexed_at": "2026-10-20T01:20:48+00:00"},
]
ANSWER = {
    "reply": "Your Northbridge interview is Thursday, Nov 12 at 3:30 PM.",
    "sources": [{"kind": "email", "id": "m1", "thread_id": "t1", "title": "Northbridge interview",
                 "detail": "From: recruiter@northbridge.example · Nov 10"}],
    "tools_used": ["search_emails"],
    "grounded": True,
}
# A fake calendar: one titled event, and one free/busy-only block no event explains.
CALENDAR = {
    "busy": [{"start": "2026-12-03T10:00:00-05:00", "end": "2026-12-03T11:00:00-05:00", "calendar": "0"},
             {"start": "2026-12-04T09:00:00-05:00", "end": "2026-12-04T10:00:00-05:00", "calendar": "1"}],
    "events": [{"start": "2026-12-03T10:00:00-05:00", "end": "2026-12-03T11:00:00-05:00", "title": "CS 181 lecture",
                "calendar": "0", "event_id": "e1", "attendees": ["prof@example.edu"], "fixture_thread_id": ""}],
    "busy_from": "2026-12-02T21:00:00+00:00", "busy_until": "2026-12-16T21:00:00+00:00",
    "timezone": "America/New_York", "calendars": 2, "unreadable": [],
}
EMAILS = [
    {"id": "m1", "thread_id": "t1", "sender": "Dana Lee", "address": "dana@example.com", "subject": "Coffee chat?",
     "date": "Tue, Dec 1", "received": "2026-12-01T14:30:00+00:00", "unread": True,
     "snippet": "Are you free Thursday?", "scheduling_match": "free to"},
    {"id": "m2", "thread_id": "t2", "sender": "noreply@example.com", "address": "noreply@example.com",
     "subject": "Newsletter", "date": "Mon, Nov 30", "received": "2026-11-30T09:00:00+00:00", "unread": False,
     "snippet": "This week...", "scheduling_match": None},
]


def user_message(text="When am I free on Thursday?"):
    return {"role": "user", "content": text}


@pytest.fixture
def chat_service(monkeypatch):
    """A fake chat service that records every request it gets."""
    sent = []

    def fake_chat(payload):
        sent.append(json.loads(json.dumps(payload)))  # what would go over the wire
        return ANSWER

    monkeypatch.setattr(chat_client, "chat", fake_chat)
    return sent


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(api_client, "list_users", lambda: USERS)


@pytest.fixture
def no_google_writes(monkeypatch):
    """Fail the test if anything tries to build a Google client or write to Gmail or Calendar."""
    def refuse(*args, **kwargs):
        raise AssertionError("Google was called")
    monkeypatch.setattr(google_data, "build", refuse)
    monkeypatch.setattr(calendar_writer, "create_event", refuse)
    monkeypatch.setattr(gmail_writer, "create_reply_draft", refuse)


@pytest.fixture
def fake_google(monkeypatch, no_google_writes):
    """Read-only Google helpers, faked. Records which ones were called."""
    calls = []

    def calendar_context(creds, days=14):
        calls.append(("calendar", days))
        return CALENDAR

    def emails(creds, limit=20):
        calls.append(("emails", limit))
        return [dict(e) for e in EMAILS]

    def headers(creds, ids):
        calls.append(("headers", sorted(ids)))
        return {"m9": {"id": "m9", "sender": "Jordan Park", "address": "jordan@example.com", "subject": "Mock interview"}}

    monkeypatch.setattr(google_data, "fetch_calendar_context", calendar_context)
    monkeypatch.setattr(google_data, "fetch_emails", emails)
    monkeypatch.setattr(google_data, "fetch_email_headers", headers)
    monkeypatch.setattr(classifier_client, "health", lambda: {"rules_version": "labels-1"})
    return calls


def browser(monkeypatch, signed_in: bool) -> TestClient:
    """A browser, signed in as USER (credentials faked) or signed out."""
    client = TestClient(main.app)
    if signed_in:
        main.store.save(USER, Credentials(token="fake"), name="Casey Chat")
        monkeypatch.setattr(main, "current_credentials", lambda request: SimpleNamespace(valid=True))
        session = b64encode(json.dumps({"email": USER}).encode())
        client.cookies.set("session", TimestampSigner(os.environ["SESSION_SECRET"]).sign(session).decode())
    else:
        monkeypatch.setattr(main, "current_credentials", lambda request: None)
    return client


# --- The page -------------------------------------------------------------------------------


def test_page_signed_out_is_demo_only(monkeypatch, api):
    page = browser(monkeypatch, signed_in=False).get("/chat")
    assert page.status_code == 200
    assert 'data-mode="demo"' in page.text
    assert "My account" not in page.text  # no account mode without sign-in
    assert "Sign in</a> to ask about your own calendar" in page.text
    assert '<option value="user_01" selected>Priya Shah</option>' in page.text
    assert 'href="/chat" aria-current="page">Chat</a>' in page.text  # in the top bar
    assert "Demo data · fictional mailboxes" in page.text
    config = json.loads(re.search(r'id="chat-config">(.*?)</script>', page.text).group(1))
    assert config["demo"]["user_01"] == main.EXAMPLE_QUESTIONS["user_01"]


def test_page_signed_in_starts_in_account_mode(monkeypatch, api):
    page = browser(monkeypatch, signed_in=True).get("/chat")
    assert page.status_code == 200
    assert 'data-mode="account"' in page.text
    assert "My account" in page.text and "Demo mailbox" in page.text
    assert "Your account · read-only" in page.text
    config = json.loads(re.search(r'id="chat-config">(.*?)</script>', page.text).group(1))
    assert config["account"] == main.ACCOUNT_QUESTIONS


def test_page_signed_in_can_open_a_demo_mailbox(monkeypatch, api):
    page = browser(monkeypatch, signed_in=True).get("/chat?mode=demo&mailbox=user_02")
    assert 'data-mode="demo"' in page.text
    assert '<option value="user_02" selected>Marcus Bell</option>' in page.text


def test_page_shows_a_friendly_error_when_the_api_is_down(monkeypatch):
    def down():
        raise api_client.ApiUnavailable("refused")
    monkeypatch.setattr(api_client, "list_users", down)
    page = browser(monkeypatch, signed_in=False).get("/chat")
    assert page.status_code == 200
    assert "available right now. Try again in a minute" in page.text
    assert "Traceback" not in page.text


def test_page_says_when_no_mailbox_is_indexed(monkeypatch):
    monkeypatch.setattr(api_client, "list_users", lambda: [])
    page = browser(monkeypatch, signed_in=False).get("/chat")
    assert "set up yet. Try again later" in page.text


# --- POST /api/chat: demo mode --------------------------------------------------------------


def test_demo_request_matches_the_contract(monkeypatch, api, chat_service, no_google_writes):
    response = browser(monkeypatch, signed_in=False).post(
        "/api/chat", json={"mode": "demo", "mailbox": "user_02", "messages": [user_message()]})
    assert response.status_code == 200
    assert response.json() == {**ANSWER, "sources": [{"kind": "email", "title": "Northbridge interview",
                                                      "detail": ANSWER["sources"][0]["detail"]}]}  # no Gmail link
    [sent] = chat_service
    assert set(sent) == {"mode", "messages", "now", "user", "mailbox", "schedule", "emails"}
    assert sent["mode"] == "demo" and sent["mailbox"] == "user_02"
    assert sent["schedule"] is None and sent["emails"] is None
    assert sent["messages"] == [user_message()]
    assert sent["user"] == {"name": "Marcus Bell", "email": "user_02@demo.example", "timezone": "America/New_York"}
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", sent["now"])  # ISO 8601 with an offset


def test_demo_defaults_to_the_first_mailbox(monkeypatch, api, chat_service):
    browser(monkeypatch, signed_in=False).post("/api/chat", json={"mode": "demo", "messages": [user_message()]})
    assert chat_service[0]["mailbox"] == "user_01"


def test_demo_unknown_mailbox(monkeypatch, api, chat_service):
    response = browser(monkeypatch, signed_in=False).post(
        "/api/chat", json={"mode": "demo", "mailbox": "user_99", "messages": [user_message()]})
    assert response.status_code == 400
    assert "isn't available" in response.json()["error"]
    assert chat_service == []


@pytest.mark.parametrize("users, error, status", [
    (api_client.ApiUnavailable("refused"), "api_down", 503),
    (api_client.ApiError("API returned 418"), "api_down", 503),
    ([], "no_users", 503),
])
def test_demo_when_the_api_has_no_mailboxes(monkeypatch, chat_service, users, error, status):
    def list_users():
        if isinstance(users, Exception):
            raise users
        return users
    monkeypatch.setattr(api_client, "list_users", list_users)
    response = browser(monkeypatch, signed_in=False).post(
        "/api/chat", json={"mode": "demo", "messages": [user_message()]})
    assert response.status_code == status
    assert response.json() == {"error": main.CHAT_ERRORS[error], "code": error}
    assert chat_service == []


# --- POST /api/chat: the public demo's limits (demo_limits.py) ----------------------------------


def ask_demo(client, forwarded_for=None):
    headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else {}
    return client.post("/api/chat", json={"mode": "demo", "messages": [user_message()]}, headers=headers)


def test_too_many_demo_questions_get_a_friendly_429(monkeypatch, api, chat_service, fresh_demo_limits):
    client = browser(monkeypatch, signed_in=False)
    for _ in range(10):
        assert ask_demo(client).status_code == 200
    response = ask_demo(client)
    assert response.status_code == 429
    assert response.json()["code"] == "rate_minute"
    assert "Wait a moment, then try again." in response.json()["error"]  # shown as is by chat.js
    assert 0 < int(response.headers["Retry-After"]) <= 60
    assert len(chat_service) == 10  # the refused question never reached the chat service


def test_each_demo_answer_is_charged_its_gemini_calls(monkeypatch, api, fresh_demo_limits):
    monkeypatch.setattr(chat_client, "chat", lambda payload: {**ANSWER, "gemini_calls": 2})
    response = ask_demo(browser(monkeypatch, signed_in=False))
    assert response.status_code == 200 and "gemini_calls" not in response.json()  # the page never sees it
    assert fresh_demo_limits.usage() == {"questions": 1, "gemini_calls": 2}


@pytest.mark.parametrize("error", [chat_client.ChatUnavailable("chat service returned 500"),
                                   chat_client.ChatError(400)])
def test_a_failed_demo_answer_is_still_charged(monkeypatch, api, fresh_demo_limits, error):
    def fail(payload):
        raise error
    monkeypatch.setattr(chat_client, "chat", fail)
    assert ask_demo(browser(monkeypatch, signed_in=False)).status_code in (502, 503)
    assert fresh_demo_limits.usage()["gemini_calls"] == demo_limits.UNKNOWN_GEMINI_CALLS


def test_when_todays_budget_is_spent_the_demo_says_come_back_tomorrow(monkeypatch, api, chat_service,
                                                                     fresh_demo_limits):
    fresh_demo_limits.charge(fresh_demo_limits.limits.gemini_calls_per_day)
    response = ask_demo(browser(monkeypatch, signed_in=False))
    assert response.status_code == 429 and response.json()["code"] == "demo_budget"
    assert chat_service == []


def test_signed_in_chat_is_not_limited(monkeypatch, chat_service, fresh_demo_limits):
    fresh_demo_limits.charge(fresh_demo_limits.limits.gemini_calls_per_day)  # the demo's budget is spent
    spent = fresh_demo_limits.usage()
    client = browser(monkeypatch, signed_in=True)
    monkeypatch.setattr(chat_inputs, "account_payload", lambda *a, **k: {
        "mode": "account", "messages": [user_message()], "schedule": None, "emails": None})
    response = client.post("/api/chat", json={"mode": "account", "messages": [user_message()]})
    assert response.status_code == 200
    assert fresh_demo_limits.usage() == spent  # not counted against the demo


def test_behind_the_load_balancer_each_visitor_is_counted_separately(monkeypatch, api, chat_service, tmp_path):
    limiter = demo_limits.DemoLimiter(tmp_path / "lb.db", demo_limits.Limits(per_minute=1, forwarded_client_index=2))
    monkeypatch.setattr(main, "demo_limiter", limiter)
    client = browser(monkeypatch, signed_in=False)
    assert ask_demo(client, "203.0.113.7, 34.120.1.1").status_code == 200
    # Making up a first entry doesn't make the same visitor someone new...
    assert ask_demo(client, "1.2.3.4, 203.0.113.7, 34.120.1.1").status_code == 429
    # ...but a different visitor is.
    assert ask_demo(client, "198.51.100.4, 34.120.1.1").status_code == 200


# --- POST /api/chat: account mode -----------------------------------------------------------


def test_account_mode_needs_sign_in(monkeypatch, chat_service, no_google_writes):
    response = browser(monkeypatch, signed_in=False).post(
        "/api/chat", json={"mode": "account", "messages": [user_message()]})
    assert response.status_code == 401
    assert response.json()["code"] == "signed_out"
    assert chat_service == []


def test_account_request_matches_the_contract(monkeypatch, chat_service, fake_google):
    # A cached label for m1 (made with the classifier's current rules), saved rules, and two tracked threads.
    main.label_cache.save(USER, "m1", {"label": "new_request", "needs_response": True, "reason": "asks to meet",
                                       "model": "fake", "rules_version": "labels-1"})
    rules = {**main.drafter_client.rules_defaults()["rules"], "horizon_days": 10}
    main.user_settings.save_rules(USER, rules, "2.0+test")
    main.tracking.save_result(USER, "t1", ["m1"], {"stage": "waiting_on_me", "waiting_on": "me"})
    main.tracking.save_result(USER, "t9", ["m9"], {
        "stage": "time_agreed", "meeting_time": {"start": "2030-01-08T15:30:00-05:00",
                                                 "end": "2030-01-08T16:00:00-05:00", "label": "Tue, Jan 8"}})
    main.tracking.save_result(USER, "t5", ["m5"], {"stage": "not_scheduling"})  # left out

    response = browser(monkeypatch, signed_in=True).post(
        "/api/chat", json={"mode": "account", "messages": [user_message()]})
    assert response.status_code == 200
    # Email and thread sources link to Gmail in account mode.
    assert response.json()["sources"][0]["url"] == "https://mail.google.com/mail/u/0/#all/t1"

    [sent] = chat_service
    assert set(sent) == {"mode", "messages", "now", "user", "mailbox", "schedule", "emails"}
    assert sent["mode"] == "account" and sent["mailbox"] is None
    assert sent["user"] == {"name": "Casey Chat", "email": USER, "timezone": "America/New_York"}
    assert re.fullmatch(r".+T.+[+-]0[45]:00", sent["now"])  # New York time

    schedule = sent["schedule"]
    assert set(schedule) == {"events", "busy_until", "rules", "threads"}
    assert ("calendar", 10) in fake_google  # the user's horizon
    assert schedule["busy_until"] == CALENDAR["busy_until"]
    assert schedule["rules"] == rules
    # Titled events only carry start, end and title (no attendees or ids); bare busy time is "(busy)".
    assert schedule["events"] == [
        {"start": "2026-12-03T10:00:00-05:00", "end": "2026-12-03T11:00:00-05:00", "title": "CS 181 lecture"},
        {"start": "2026-12-04T09:00:00-05:00", "end": "2026-12-04T10:00:00-05:00", "title": "(busy)"},
    ]
    threads = {t["thread_id"]: t for t in schedule["threads"]}
    assert set(threads) == {"t1", "t9"}
    assert threads["t1"] == {"thread_id": "t1", "subject": "Coffee chat?", "with": "Dana Lee",
                             "stage": "waiting_on_me", "agreed_start": None, "agreed_end": None}
    assert threads["t9"] == {"thread_id": "t9", "subject": "Mock interview", "with": "Jordan Park",
                             "stage": "time_agreed", "agreed_start": "2030-01-08T15:30:00-05:00",
                             "agreed_end": "2030-01-08T16:00:00-05:00"}
    assert ("headers", ["m9"]) in fake_google  # m1 was in the inbox already; t5 is left out

    assert ("emails", 50) in fake_google
    assert sent["emails"] == [
        {"id": "m1", "thread_id": "t1", "from": "Dana Lee <dana@example.com>", "date": "2026-12-01T09:30:00-05:00",
         "subject": "Coffee chat?", "snippet": "Are you free Thursday?", "label": "new_request"},
        {"id": "m2", "thread_id": "t2", "from": "noreply@example.com", "date": "2026-11-30T04:00:00-05:00",
         "subject": "Newsletter", "snippet": "This week..."},
    ]


def test_account_mode_without_saved_rules_sends_empty_rules(monkeypatch, chat_service, fake_google):
    monkeypatch.setattr(classifier_client, "health", lambda: (_ for _ in ()).throw(
        classifier_client.ClassifierUnavailable("down")))
    main.user_settings.delete_rules(USER)
    browser(monkeypatch, signed_in=True).post("/api/chat", json={"mode": "account", "messages": [user_message()]})
    [sent] = chat_service
    assert sent["schedule"]["rules"] == {}
    assert ("calendar", 14) in fake_google  # the drafter's default horizon
    assert all("label" not in e for e in sent["emails"])  # the classifier is down: no labels


def test_account_mode_google_error(monkeypatch, chat_service, no_google_writes):
    def broken(creds, days=14):
        raise HttpError(httplib2.Response({"status": 500}), b"{}")
    monkeypatch.setattr(google_data, "fetch_calendar_context", broken)
    response = browser(monkeypatch, signed_in=True).post(
        "/api/chat", json={"mode": "account", "messages": [user_message()]})
    assert response.status_code == 502
    assert response.json()["code"] == "google"
    assert chat_service == []


# --- The chat service failing, and input checks ---------------------------------------------


@pytest.mark.parametrize("error, code, status", [
    (chat_client.ChatUnavailable("ConnectError"), "chat_down", 503),
    (chat_client.ChatBusy("rate limited"), "chat_busy", 503),
    (chat_client.ChatError(422), "chat_error", 502),
])
def test_chat_service_errors_are_friendly(monkeypatch, api, error, code, status):
    def fail(payload):
        raise error
    monkeypatch.setattr(chat_client, "chat", fail)
    response = browser(monkeypatch, signed_in=False).post(
        "/api/chat", json={"mode": "demo", "messages": [user_message()]})
    assert response.status_code == status
    assert response.json() == {"error": main.CHAT_ERRORS[code], "code": code}
    assert "Traceback" not in response.text


def test_only_the_last_20_messages_are_sent(monkeypatch, api, chat_service):
    messages = []
    for i in range(30):
        messages += [{"role": "user", "content": f"question {i}"}, {"role": "assistant", "content": f"answer {i}"}]
    messages.append(user_message("last question"))
    response = browser(monkeypatch, signed_in=False).post("/api/chat", json={"mode": "demo", "messages": messages})
    assert response.status_code == 200
    sent = chat_service[0]["messages"]
    assert len(sent) == 20
    assert sent == messages[-20:] and sent[-1]["content"] == "last question"


@pytest.mark.parametrize("body", [
    {"mode": "chatty", "messages": [user_message()]},
    {"mode": "demo", "messages": []},
    {"mode": "demo", "messages": [{"role": "user", "content": ""}]},
    {"mode": "demo", "messages": [{"role": "user", "content": "x" * 2001}]},
    {"mode": "demo", "messages": [{"role": "system", "content": "hi"}]},
    {"mode": "demo", "messages": [user_message(), {"role": "assistant", "content": "the last one isn't the user's"}]},
    {"mode": "demo", "mailbox": "../user_01", "messages": [user_message()]},
    {"mode": "demo", "messages": [user_message()] * 101},
    {"messages": [user_message()]},
])
def test_invalid_input_is_422(monkeypatch, api, chat_service, body):
    response = browser(monkeypatch, signed_in=False).post("/api/chat", json=body)
    assert response.status_code == 422
    assert chat_service == []


# --- Shaping the answer ---------------------------------------------------------------------


def test_shown_answer_links_only_plain_gmail_ids_in_account_mode():
    answer = {"reply": "Here you go.", "grounded": False, "tools_used": ["scheduling_threads", "find_free_times"],
              "sources": [
                  {"kind": "thread", "thread_id": "18c2f_a-1", "title": "Coffee", "detail": "Waiting on you"},
                  {"kind": "email", "thread_id": "javascript:alert(1)", "title": "Odd"},
                  {"kind": "free_time", "title": "Thu, Dec 3 · 2:00–2:30 PM"},
                  {"kind": "weird", "title": None},
                  "not a source",
              ]}
    shown = chat_inputs.shown_answer(answer, "account")
    assert shown["grounded"] is False and shown["reply"] == "Here you go."
    assert shown["sources"][0]["url"] == "https://mail.google.com/mail/u/0/#all/18c2f_a-1"
    assert "url" not in shown["sources"][1]  # not a Gmail id
    assert "url" not in shown["sources"][2]
    assert shown["sources"][3] == {"kind": "email", "title": "", "detail": ""}
    assert len(shown["sources"]) == 4
    assert chat_inputs.shown_answer({}, "demo") == {"reply": "", "sources": [], "tools_used": [], "grounded": False}


def test_now_in_falls_back_to_utc_for_an_unknown_zone():
    assert chat_inputs.now_in("Not/AZone").endswith("+00:00")


# --- chat_client ----------------------------------------------------------------------------


def fake_post(monkeypatch, response=None, error=None):
    calls = []

    def post(url, json, timeout):
        calls.append({"url": url, "json": json, "timeout": timeout})
        if error:
            raise error
        return response
    monkeypatch.setattr(chat_client.httpx, "post", post)
    return calls


def test_client_posts_to_the_chat_service(monkeypatch):
    calls = fake_post(monkeypatch, httpx.Response(200, json=ANSWER))
    assert chat_client.chat({"mode": "demo"}) == ANSWER
    assert calls[0]["url"] == f"{chat_client.CHAT_URL}/chat"
    assert calls[0]["json"] == {"mode": "demo"} and calls[0]["timeout"] == chat_client.CHAT_TIMEOUT


@pytest.mark.parametrize("response, error, raised", [
    (None, httpx.ConnectError("refused"), chat_client.ChatUnavailable),
    (httpx.Response(503, json={"detail": "Gemini down"}), None, chat_client.ChatUnavailable),
    (httpx.Response(503, json={"detail": "busy"}, headers={"Retry-After": "10"}), None, chat_client.ChatBusy),
    (httpx.Response(200, text="not json"), None, chat_client.ChatUnavailable),
    (httpx.Response(422, json={"detail": []}), None, chat_client.ChatError),
])
def test_client_errors(monkeypatch, response, error, raised):
    fake_post(monkeypatch, response, error)
    with pytest.raises(raised):
        chat_client.chat({"mode": "demo"})


# --- Speed: Calendar and Gmail are reused for a couple of minutes ------------------------------


def test_a_follow_up_question_reuses_the_calendar_and_inbox(monkeypatch, fake_google, chat_service):
    client = browser(monkeypatch, signed_in=True)
    ask = {"mode": "account", "messages": [user_message()]}
    assert client.post("/api/chat", json=ask).status_code == 200
    reads = [c[0] for c in fake_google]
    assert "calendar" in reads and "emails" in reads
    fake_google.clear()
    assert client.post("/api/chat", json=ask).status_code == 200
    assert fake_google == []  # nothing read from Google the second time

    # Once the copy is too old, Google is read again.
    monkeypatch.setattr(chat_inputs, "ACCOUNT_CACHE_SECONDS", -1)
    chat_inputs.forget(USER)
    assert client.post("/api/chat", json=ask).status_code == 200
    fake_google.clear()
    assert client.post("/api/chat", json=ask).status_code == 200
    assert {"calendar", "emails"} <= {c[0] for c in fake_google}


def test_changed_rules_or_signing_out_drop_the_copy(monkeypatch, fake_google, chat_service):
    client = browser(monkeypatch, signed_in=True)
    ask = {"mode": "account", "messages": [user_message()]}
    client.post("/api/chat", json=ask)
    fake_google.clear()
    monkeypatch.setattr(main.user_settings, "rules", lambda email: {"rules": {"buffer_minutes": 5}})
    client.post("/api/chat", json=ask)
    assert "calendar" in [c[0] for c in fake_google]  # new rules: read again
    assert USER in chat_inputs._recent
    client.get("/auth/logout", follow_redirects=False)
    assert USER not in chat_inputs._recent
