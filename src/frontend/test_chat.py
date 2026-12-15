"""Tests for the chat page: GET /chat, POST /api/chat, chat_inputs.py and chat_client.py.

The chat service and Google are never called: every test uses fakes and made-up
people, emails and events. The chat is for signed-in users only (the public demo over
fictional mailboxes is gone).
"""

import json
import os
import re
import time
from base64 import b64encode
from types import SimpleNamespace

import httplib2
import httpx
import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from itsdangerous import TimestampSigner

import calendar_writer
import chat_client
import chat_inputs
import classifier_client
import gmail_writer
import google_data
import main

USER = "casey.chat@example.com"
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
def quick_payload(monkeypatch):
    """Skip reading Google: account_payload returns a minimal request (for tests about the route itself)."""
    monkeypatch.setattr(chat_inputs, "account_payload", lambda creds, cache, tracking, user, messages, rules: {
        "mode": "account", "messages": chat_inputs.recent_messages(messages), "schedule": None, "emails": None})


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


def test_page_needs_sign_in(monkeypatch):
    response = browser(monkeypatch, signed_in=False).get("/chat", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"


def test_page_signed_in_asks_about_the_account(monkeypatch):
    page = browser(monkeypatch, signed_in=True).get("/chat")
    assert page.status_code == 200
    assert "Your account · read-only" in page.text
    assert 'href="/chat" aria-current="page">Chat</a>' in page.text  # in the top bar
    assert "Demo" not in page.text and "mailbox" not in page.text.lower()
    config = json.loads(re.search(r'id="chat-config">(.*?)</script>', page.text).group(1))
    assert config == {"examples": main.ACCOUNT_QUESTIONS}


def test_old_demo_links_open_the_account_chat(monkeypatch):
    page = browser(monkeypatch, signed_in=True).get("/chat?mode=demo&mailbox=user_02")
    assert page.status_code == 200 and "Your account · read-only" in page.text


# --- POST /api/chat: per-account limits (usage_limits.py) ------------------------------------


def ask(client, text="When am I free on Thursday?"):
    return client.post("/api/chat", json={"messages": [user_message(text)]})


def test_too_many_questions_get_a_friendly_429(monkeypatch, chat_service, quick_payload):
    client = browser(monkeypatch, signed_in=True)
    for _ in range(10):
        assert ask(client).status_code == 200
    response = ask(client)
    assert response.status_code == 429
    assert response.json()["code"] == "rate_minute"
    assert "Wait a moment, then try again." in response.json()["error"]  # shown as is by chat.js
    assert 0 < int(response.headers["Retry-After"]) <= 60
    assert len(chat_service) == 10  # the refused question never reached the chat service


def test_the_daily_limit_says_when_it_resets(monkeypatch, chat_service, quick_payload, fresh_usage_limits):
    monkeypatch.setitem(fresh_usage_limits.limits, "chat", main.usage_limits.Limit(per_minute=99, per_day=2,
                                                                                    noun="questions"))
    client = browser(monkeypatch, signed_in=True)
    assert ask(client).status_code == 200 and ask(client).status_code == 200
    response = ask(client)
    assert response.status_code == 429 and response.json()["code"] == "rate_day"
    assert "resets at midnight UTC" in response.json()["error"]
    assert len(chat_service) == 2


# --- POST /api/chat: account mode -----------------------------------------------------------


def test_account_mode_needs_sign_in(monkeypatch, chat_service, no_google_writes):
    response = browser(monkeypatch, signed_in=False).post("/api/chat", json={"messages": [user_message()]})
    assert response.status_code == 401
    assert response.json()["code"] == "signed_out"
    assert chat_service == []


def test_account_request_matches_the_contract(monkeypatch, chat_service, fake_google):
    # A cached label for m1 (made with the classifier's current rules), saved rules, and two tracked threads.
    main.label_cache.save(USER, "m1", {"label": "new_request", "needs_response": True, "reason": "asks to meet",
                                       "model": "fake", "rules_version": "labels-1"})
    rules = {**main.drafter_client.rules_defaults()["rules"], "horizon_days": 10}
    main.user_settings.save_rules(USER, rules, "2.1+test")
    main.tracking.save_result(USER, "t1", ["m1"], {"stage": "waiting_on_me", "waiting_on": "me"})
    main.tracking.save_result(USER, "t9", ["m9"], {
        "stage": "time_agreed", "meeting_time": {"start": "2030-01-08T15:30:00-05:00",
                                                 "end": "2030-01-08T16:00:00-05:00", "label": "Tue, Jan 8"}})
    main.tracking.save_result(USER, "t5", ["m5"], {"stage": "not_scheduling"})  # left out

    response = browser(monkeypatch, signed_in=True).post("/api/chat", json={"messages": [user_message()]})
    assert response.status_code == 200
    # Email and thread sources link to Gmail.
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
    browser(monkeypatch, signed_in=True).post("/api/chat", json={"messages": [user_message()]})
    [sent] = chat_service
    assert sent["schedule"]["rules"] == {}
    assert ("calendar", 14) in fake_google  # the drafter's default horizon
    assert all("label" not in e for e in sent["emails"])  # the classifier is down: no labels


def test_account_mode_google_error(monkeypatch, chat_service, no_google_writes):
    def broken(creds, days=14):
        raise HttpError(httplib2.Response({"status": 500}), b"{}")
    monkeypatch.setattr(google_data, "fetch_calendar_context", broken)
    response = browser(monkeypatch, signed_in=True).post("/api/chat", json={"messages": [user_message()]})
    assert response.status_code == 502
    assert response.json()["code"] == "google"
    assert chat_service == []


# --- The chat service failing, and input checks ---------------------------------------------


@pytest.mark.parametrize("error, code, status", [
    (chat_client.ChatUnavailable("ConnectError"), "chat_down", 503),
    (chat_client.ChatBusy("rate limited"), "chat_busy", 503),
    (chat_client.ChatError(422), "chat_error", 502),
])
def test_chat_service_errors_are_friendly(monkeypatch, quick_payload, error, code, status):
    def fail(payload):
        raise error
    monkeypatch.setattr(chat_client, "chat", fail)
    response = ask(browser(monkeypatch, signed_in=True))
    assert response.status_code == status
    assert response.json() == {"error": main.CHAT_ERRORS[code], "code": code}
    assert "Traceback" not in response.text


def test_only_the_last_20_messages_are_sent(monkeypatch, quick_payload, chat_service):
    messages = []
    for i in range(30):
        messages += [{"role": "user", "content": f"question {i}"}, {"role": "assistant", "content": f"answer {i}"}]
    messages.append(user_message("last question"))
    response = browser(monkeypatch, signed_in=True).post("/api/chat", json={"messages": messages})
    assert response.status_code == 200
    sent = chat_service[0]["messages"]
    assert len(sent) == 20
    assert sent == messages[-20:] and sent[-1]["content"] == "last question"


@pytest.mark.parametrize("body", [
    {"messages": []},
    {"messages": [{"role": "user", "content": ""}]},
    {"messages": [{"role": "user", "content": "x" * 2001}]},
    {"messages": [{"role": "system", "content": "hi"}]},
    {"messages": [user_message(), {"role": "assistant", "content": "the last one isn't the user's"}]},
    {"messages": [user_message()] * 101},
    {"mode": "account"},
])
def test_invalid_input_is_422(monkeypatch, quick_payload, chat_service, body):
    response = browser(monkeypatch, signed_in=True).post("/api/chat", json=body)
    assert response.status_code == 422
    assert chat_service == []


# --- Shaping the answer ---------------------------------------------------------------------


def test_shown_answer_links_only_plain_gmail_ids():
    answer = {"reply": "Here you go.", "grounded": False, "tools_used": ["scheduling_threads", "find_free_times"],
              "sources": [
                  {"kind": "thread", "thread_id": "18c2f_a-1", "title": "Coffee", "detail": "Waiting on you"},
                  {"kind": "email", "thread_id": "javascript:alert(1)", "title": "Odd"},
                  {"kind": "free_time", "title": "Thu, Dec 3 · 2:00–2:30 PM"},
                  {"kind": "weird", "title": None},
                  "not a source",
              ]}
    shown = chat_inputs.shown_answer(answer)
    assert shown["grounded"] is False and shown["reply"] == "Here you go."
    assert shown["sources"][0]["url"] == "https://mail.google.com/mail/u/0/#all/18c2f_a-1"
    assert "url" not in shown["sources"][1]  # not a Gmail id
    assert "url" not in shown["sources"][2]
    assert shown["sources"][3] == {"kind": "email", "title": "", "detail": ""}
    assert len(shown["sources"]) == 4
    assert chat_inputs.shown_answer({}) == {"reply": "", "sources": [], "tools_used": [], "grounded": False}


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


def test_an_expired_copy_leaves_memory(monkeypatch, fake_google, chat_service):
    """Expiring doesn't only stop reuse: the calendar and inbox are removed from memory, by a timer
    with no further questions, and by the sweep on the next question for any account."""
    monkeypatch.setattr(chat_inputs, "ACCOUNT_CACHE_SECONDS", 0.05)
    client = browser(monkeypatch, signed_in=True)
    client.post("/api/chat", json={"mode": "account", "messages": [user_message()]})
    deadline = time.monotonic() + 2
    while USER in chat_inputs._recent and time.monotonic() < deadline:
        time.sleep(0.01)
    assert USER not in chat_inputs._recent  # the timer removed it

    # The sweep: an expired copy of someone else's account goes on the next call.
    with chat_inputs._recent_lock:
        chat_inputs._recent["other@example.com"] = (time.monotonic() - 1, "{}", ({}, [], []))
    chat_inputs._expire(USER, 0.0)  # a stale timer for an entry that's gone changes nothing
    client.post("/api/chat", json={"mode": "account", "messages": [user_message()]})
    assert "other@example.com" not in chat_inputs._recent


@pytest.mark.parametrize("leave", ["logout", "delete"])
def test_a_read_under_way_does_not_put_data_back_after_signing_out(monkeypatch, fake_google, chat_service, leave):
    """A question asked just before signing out (or Delete my data) finishes its Google reads after
    forget() ran: the answer goes back, but the calendar and inbox are not kept."""
    client = browser(monkeypatch, signed_in=True)
    read_calendar = google_data.fetch_calendar_context

    def slow_calendar(creds, days):
        # The user signs out (or deletes their data) while this read is still going.
        if leave == "logout":
            main.chat_inputs.forget(USER)  # what /auth/logout calls
        else:
            monkeypatch.setattr(google_data, "revoke_access", lambda creds: True)
            client.post("/settings/delete-account", data={"confirm": "delete"}, follow_redirects=False)
        return read_calendar(creds, days)
    monkeypatch.setattr(google_data, "fetch_calendar_context", slow_calendar)
    assert client.post("/api/chat", json={"mode": "account", "messages": [user_message()]}).status_code == 200
    assert USER not in chat_inputs._recent
