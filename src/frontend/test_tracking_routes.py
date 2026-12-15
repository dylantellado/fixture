"""Tests for the web app's tracking routes and the dashboard's "Scheduling threads" card.

thread_tracking.py is tested on its own (test_thread_tracking.py); here it's faked, to
check sign-in, input checks, error messages, and what the dashboard shows. Every
value is made up.
"""

import json
import os
from base64 import b64encode
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from itsdangerous import TimestampSigner

import calendar_writer
import google_data
import main
import thread_tracking

USER = "sam.rivera@example.com"
FINGERPRINT = "a" * 64


@pytest.fixture
def browser(monkeypatch):
    """A signed-in browser whose login can add calendar events (credentials faked)."""
    main.store.save(USER, Credentials(token="fake"), name="Sam Rivera")
    creds = SimpleNamespace(scopes=[calendar_writer.EVENTS_SCOPE])
    monkeypatch.setattr(main, "current_credentials", lambda request: creds)
    client = TestClient(main.app)
    session = b64encode(json.dumps({"email": USER}).encode())
    client.cookies.set("session", TimestampSigner(os.environ["SESSION_SECRET"]).sign(session).decode())
    return client


@pytest.mark.parametrize("path, body", [
    ("/api/tracking/review", {"thread_id": "t1"}),
    ("/api/tracking/approve", {"thread_id": "t1", "fingerprint": FINGERPRINT}),
])
def test_tracking_routes_need_sign_in(monkeypatch, path, body):
    monkeypatch.setattr(main, "current_credentials", lambda request: None)
    response = TestClient(main.app).post(path, json=body)
    assert response.status_code == 401 and response.json()["code"] == "signed_out"


@pytest.mark.parametrize("body", [
    {"thread_id": "t1"},                                         # no fingerprint
    {"thread_id": "t1", "fingerprint": "not-a-fingerprint"},
    {"thread_id": "../t1", "fingerprint": FINGERPRINT},
])
def test_approve_rejects_bad_input(browser, monkeypatch, body):
    monkeypatch.setattr(thread_tracking, "approve", lambda *a: pytest.fail("approve was called"))
    assert browser.post("/api/tracking/approve", json=body).status_code == 422


def test_approve_passes_the_reviewed_fingerprint_and_the_confirmation(browser, monkeypatch):
    calls = []

    def approve(stores, creds, email, thread_id, fingerprint, confirmed):
        calls.append((email, thread_id, fingerprint, confirmed))
        return {"status": "created", "html_link": "https://calendar.google.com/e", "when": "Thu"}

    monkeypatch.setattr(thread_tracking, "approve", approve)
    response = browser.post("/api/tracking/approve", json={"thread_id": "t1", "fingerprint": FINGERPRINT,
                                                           "confirmed": True})
    assert response.json()["status"] == "created"
    assert calls == [(USER, "t1", FINGERPRINT, True)]


@pytest.mark.parametrize("code, status", [("no_permission", 403), ("review_again", 409), ("changed", 409),
                                          ("confirm_rules", 400), ("already_added", 409), ("tracker_down", 503)])
def test_tracking_errors_become_messages(browser, monkeypatch, code, status):
    def refuse(*args):
        raise thread_tracking.TrackingError(code, status)

    monkeypatch.setattr(thread_tracking, "approve", refuse)
    monkeypatch.setattr(thread_tracking, "review", refuse)
    for path, body in (("/api/tracking/review", {"thread_id": "t1"}),
                       ("/api/tracking/approve", {"thread_id": "t1", "fingerprint": FINGERPRINT})):
        response = browser.post(path, json=body)
        assert response.status_code == status
        assert response.json() == {"error": main.TRACKING_ERRORS[code], "code": code}


def test_reviews_are_limited_per_account(browser, monkeypatch, fresh_usage_limits):
    import usage_limits
    monkeypatch.setitem(fresh_usage_limits.limits, "review", usage_limits.Limit(1, 99, "thread checks"))
    monkeypatch.setattr(thread_tracking, "review", lambda *a: {"stage": "waiting_on_them"})
    assert browser.post("/api/tracking/review", json={"thread_id": "t1"}).status_code == 200
    response = browser.post("/api/tracking/review", json={"thread_id": "t1"})
    assert response.status_code == 429 and response.json()["code"] == "rate_minute"  # tracking.js shows the error


def test_every_tracking_error_has_a_message():
    codes = {"not_tracked", "tracker_down", "tracker_unavailable", "tracker_error", "google_error", "thread_gone",
             "no_permission", "review_again", "confirm_rules", "already_added", "in_progress", "changed"}
    assert codes <= set(main.TRACKING_ERRORS)
    assert set(thread_tracking.ERROR_REASONS) <= codes


# --- The dashboard -------------------------------------------------------------------------------


@pytest.fixture
def dashboard(browser, monkeypatch):
    monkeypatch.setattr(google_data, "fetch_events", lambda creds: {"items": [], "calendars": [], "skipped": []})
    monkeypatch.setattr(google_data, "fetch_emails", lambda creds: [])
    monkeypatch.setattr(google_data, "fetch_email_headers", lambda creds, ids: {
        i: {"id": i, "sender": "Jordan Lee", "subject": "Coffee chat"} for i in ids})
    agreed = {"status": "ok", "stage": "time_agreed", "next_step": "create_event", "checks": [],
              "meeting_time": {"start": "2099-11-12T15:30:00-05:00", "end": "2099-11-12T16:00:00-05:00",
                               "label": "Thu, Nov 12, 3:30–4:00 PM EST"}}
    main.tracking.save_result(USER, "dash-agreed", ["d1"], agreed)
    main.tracking.save_result(USER, "dash-waiting", ["d2"], {"status": "ok", "stage": "waiting_on_them"})
    main.tracking.save_result(USER, "dash-review", ["d3"], {"status": "ok", "stage": "needs_review", "checks": [
        {"name": "user_rules", "passed": False, "detail": "x"}]})
    return browser


def test_the_dashboard_shows_each_threads_stage_and_what_to_approve(dashboard):
    page = dashboard.get("/").text
    assert "Scheduling threads" in page and "1 to approve" in page
    assert 'data-thread-id="dash-agreed"' in page and "Review and add to calendar" in page
    assert "Agreed: Thu, Nov 12, 3:30–4:00 PM EST" in page
    assert "Waiting on them" in page and "Needs review" in page
    assert thread_tracking.CHECK_REASONS["user_rules"] in page
    assert "Jordan Lee" in page and "Coffee chat" in page  # read live from Gmail, not stored
    assert page.index("dash-agreed") < page.index("dash-review") < page.index("dash-waiting")  # what needs you first
    assert "/static/tracking.js" in page and "Let it add meetings you approve to your calendar." not in page


def test_a_thread_waiting_on_you_is_in_needs_you_with_the_draft_and_who_its_with(dashboard, monkeypatch):
    """The review that started this: "Needs you" said all caught up while a thread waited on the
    user, the draft was hard to find, and rows named the user instead of the other person."""
    monkeypatch.setattr(google_data, "fetch_email_headers", lambda creds, ids: {i: (
        {"id": i, "sender": "Dylan Tellado", "address": USER, "sent": True, "to": "Alex Kim", "subject": "Re: Lunch"}
        if i == "w-mine" else {"id": i, "sender": "Alex Kim", "address": "alex@example.com", "subject": "Coffee?"})
        for i in ids})
    main.tracking.save_result(USER, "dash-coffee", ["w1", "w2"], {"status": "ok", "stage": "waiting_on_me"})
    main.tracking.save_result(USER, "dash-lunch", ["w-mine"], {"status": "ok", "stage": "waiting_on_them"})
    main.activity.claim(USER, "w2", "dash-coffee")
    main.activity.finish(USER, "w2", "drafted", "drafted", "Drafted a reply.")
    page = dashboard.get("/").text
    needs_you = page.split("<h2>Needs you</h2>")[1].split("<h2>Scheduling threads</h2>")[0]
    assert "all caught up" not in needs_you
    assert "Alex Kim" in needs_you and "Review draft in Gmail" in needs_you
    assert "Fixture&#39;s reply is waiting in your Gmail drafts." in needs_you
    threads = page.split("<h2>Scheduling threads</h2>")[1]
    assert 'data-draft-url="https://mail.google.com/' in threads  # the panel links the draft too
    assert '<span class="with">Alex Kim</span> · <span class="sub-inline">Re: Lunch' in threads  # not "Dylan Tellado"


def test_without_the_calendar_permission_the_dashboard_offers_to_allow_it(dashboard, monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: SimpleNamespace(scopes=[]))
    page = dashboard.get("/").text
    assert "Allow on Google" in page and 'href="/auth/login"' in page
    assert "Calendar: read-only" not in page  # there's something to approve, so that shows instead
    assert "It never changes your calendar on its own." in page


def test_tracking_script_never_uses_inner_html():
    script = (main.APP_DIR / "static" / "tracking.js").read_text()
    assert ".innerHTML" not in script and ".outerHTML" not in script and "insertAdjacentHTML(" not in script
    assert "textContent" in script


def test_dashboard_filters_preserve_server_rendered_events_and_review_actions(dashboard, monkeypatch):
    """The full list, including later events, still works without JavaScript."""
    events = [
        {"day": "Fri, Dec 31", "time": "All day", "title": "Travel & study"},
        {"day": "Mon, Jan 10", "time": "9:00 AM – 10:00 AM", "title": "Check-in"},
    ]
    monkeypatch.setattr(google_data, "fetch_events", lambda creds: {
        "items": events, "calendars": [], "skipped": [], "timezone": "America/New_York",
    })
    page = dashboard.get("/").text
    assert 'data-zone="America/New_York"' in page
    assert 'data-day="Fri, Dec 31"' in page and 'data-day="Mon, Jan 10"' in page
    assert "Travel &amp; study" in page and "Check-in" in page
    assert 'data-stage="time_agreed"' in page and 'data-stage="needs_review"' in page
    assert 'data-thread-id="dash-agreed"' in page
    assert "/static/dashboard.js" in page and "/static/tracking.js" in page
