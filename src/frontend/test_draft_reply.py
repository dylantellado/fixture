"""Tests for "Draft reply": gathering the inputs (free/busy, time zone, past emails,
cached label), the /api/draft-reply route and the dashboard button. Google and the
drafter are never called: every test uses fakes and made-up emails."""

import html
import json
import logging
import os
import sqlite3
import uuid
from base64 import b64encode
from datetime import datetime
from types import SimpleNamespace

import httplib2
import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from itsdangerous import TimestampSigner

import auto_drafts
import classifier_client
import draft_inputs
import drafter_client
import google_data
import main
import usage_limits

USER = "draft.user@example.com"


class Call:
    """Stands in for a googleapiclient request: .execute() returns the result."""

    def __init__(self, result):
        self.result = result

    def execute(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def http_error(status=500):
    return HttpError(httplib2.Response({"status": status}), b"{}")


# --- Calendar: free/busy and time zone ----------------------------------------------


class FakeCalendar:
    def __init__(self, calendars, freebusy, timezone="America/New_York", events=None):
        self.calendars_list, self.freebusy_result, self.timezone = calendars, freebusy, timezone
        self.event_pages = events or {}  # calendar id -> list of pages (each a list of events)
        self.queries, self.event_queries = [], []

    def calendarList(self):
        return SimpleNamespace(list=lambda: Call({"items": self.calendars_list}))

    def calendars(self):
        return SimpleNamespace(get=lambda calendarId: Call({"timeZone": self.timezone}))

    def freebusy(self):
        def query(body):
            self.queries.append(body)
            return Call(self.freebusy_result)
        return SimpleNamespace(query=query)

    def events(self):
        def list_events(calendarId, pageToken=None, **kwargs):
            self.event_queries.append({"calendarId": calendarId, "pageToken": pageToken, **kwargs})
            pages = self.event_pages.get(calendarId, [[]])
            if isinstance(pages, Exception):
                return Call(pages)
            page = int(pageToken or 0)
            result = {"items": pages[page]}
            if page + 1 < len(pages):
                result["nextPageToken"] = str(page + 1)
            return Call(result)
        return SimpleNamespace(list=list_events)


def test_calendar_context_reads_free_busy_of_checked_calendars(monkeypatch):
    service = FakeCalendar(
        calendars=[{"id": "me@example.com", "primary": True, "selected": True},
                   {"id": "class@example.com", "summary": "Classes", "selected": True},
                   {"id": "hidden@example.com", "summary": "Hidden", "selected": False},
                   {"id": "shared@example.com", "summary": "Team", "selected": True, "accessRole": "freeBusyReader"},
                   {"id": "broken@example.com", "summary": "Broken", "selected": True}],
        freebusy={"calendars": {
            "me@example.com": {"busy": [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z"}]},
            "class@example.com": {"busy": [{"start": "2026-11-11T15:00:00Z", "end": "2026-11-11T16:15:00Z"}]},
            "shared@example.com": {"busy": [{"start": "2026-11-12T18:00:00Z", "end": "2026-11-12T19:00:00Z"}]},
            "broken@example.com": {"errors": [{"domain": "global", "reason": "notFound"}]},
        }},
        events={"me@example.com": [[{"summary": "Soccer practice", "start": {"dateTime": "2026-11-10T14:00:00Z"},
                                     "end": {"dateTime": "2026-11-10T15:00:00Z"}}]],
                "class@example.com": http_error(403)})  # titles unreadable: its busy time still counts
    monkeypatch.setattr(google_data, "build", lambda *args, **kwargs: service)
    result = google_data.fetch_calendar_context("creds", days=14)
    assert result["timezone"] == "America/New_York"
    # Each busy block carries a calendar label (its position), never the calendar's id.
    assert result["busy"] == [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z", "calendar": "0"},
                              {"start": "2026-11-11T15:00:00Z", "end": "2026-11-11T16:15:00Z", "calendar": "1"},
                              {"start": "2026-11-12T18:00:00Z", "end": "2026-11-12T19:00:00Z", "calendar": "2"}]
    assert result["events"] == [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z",
                                 "title": "Soccer practice", "event_id": "", "attendees": [],
                                 "fixture_thread_id": "", "calendar": "0"}]
    assert "example.com" not in json.dumps(result["busy"] + result["events"])
    # Titles are read only where they can be: not from free/busy-only or unreadable calendars.
    assert [q["calendarId"] for q in service.event_queries] == ["me@example.com", "class@example.com"]
    fields = service.event_queries[0]["fields"]
    assert "description" not in fields and "location" not in fields  # no places or descriptions
    assert "attendees(email" in fields and "extendedProperties(private)" in fields  # for the tracker
    assert result["unreadable"] == ["Broken"] and result["calendars"] == 3
    [query] = service.queries
    assert [item["id"] for item in query["items"]] == ["me@example.com", "class@example.com", "shared@example.com",
                                                       "broken@example.com"]  # checked calendars only
    assert query["timeMax"] == result["busy_until"]
    span = datetime.fromisoformat(query["timeMax"]) - datetime.fromisoformat(query["timeMin"])
    assert span.days == 14


def test_busy_events_follow_free_busy_and_read_every_page():
    service = FakeCalendar([], {}, events={"me@example.com": [
        [{"summary": "Lunch", "start": {"dateTime": "2026-11-10T12:00:00-05:00"},
          "end": {"dateTime": "2026-11-10T13:00:00-05:00"}}],
        [{"summary": "Gym", "start": {"dateTime": "2026-11-11T07:00:00-05:00"},
          "end": {"dateTime": "2026-11-11T08:00:00-05:00"}}],
    ]})
    found = google_data.fetch_busy_events(service, "me@example.com", datetime(2026, 11, 9), datetime(2026, 11, 20),
                                          "America/New_York")
    assert [e["title"] for e in found] == ["Lunch", "Gym"] and len(service.event_queries) == 2


NO_DETAILS = {"event_id": "", "attendees": [], "fixture_thread_id": ""}


@pytest.mark.parametrize("event, expected", [
    ({"summary": "Class", "start": {"dateTime": "2026-11-10T09:00:00-05:00"},
      "end": {"dateTime": "2026-11-10T10:00:00-05:00"}},
     {"start": "2026-11-10T09:00:00-05:00", "end": "2026-11-10T10:00:00-05:00", "title": "Class", **NO_DETAILS}),
    # All-day events run from local midnight to midnight (the end date is exclusive).
    ({"summary": "Retreat", "start": {"date": "2026-11-10"}, "end": {"date": "2026-11-11"}},
     {"start": "2026-11-10T00:00:00-05:00", "end": "2026-11-11T00:00:00-05:00", "title": "Retreat", **NO_DETAILS}),
    ({"start": {"dateTime": "2026-11-10T09:00:00Z"}, "end": {"dateTime": "2026-11-10T10:00:00Z"}},
     {"start": "2026-11-10T09:00:00Z", "end": "2026-11-10T10:00:00Z", "title": "", **NO_DETAILS}),
    # Event details the tracker uses: the id, attendees and organizer (lowercase), Fixture's marker.
    ({"id": "ev1", "summary": "Call", "start": {"dateTime": "2026-11-10T09:00:00Z"},
      "end": {"dateTime": "2026-11-10T09:30:00Z"}, "organizer": {"email": "Jordan@Example.com"},
      "attendees": [{"email": "sam@example.com", "self": True, "responseStatus": "accepted"}, {"displayName": "x"}],
      "extendedProperties": {"private": {"fixtureThreadId": "t1"}}},
     {"start": "2026-11-10T09:00:00Z", "end": "2026-11-10T09:30:00Z", "title": "Call", "event_id": "ev1",
      "attendees": ["jordan@example.com", "sam@example.com"], "fixture_thread_id": "t1"}),
    # Not busy, as in Calendar's free/busy:
    ({"summary": "x", "status": "cancelled", "start": {"dateTime": "a"}, "end": {"dateTime": "b"}}, None),
    ({"summary": "x", "transparency": "transparent", "start": {"dateTime": "a"}, "end": {"dateTime": "b"}}, None),
    ({"summary": "x", "eventType": "workingLocation", "start": {"date": "2026-11-10"}, "end": {"date": "2026-11-11"}},
     None),
    ({"summary": "x", "attendees": [{"self": True, "responseStatus": "declined"}], "start": {"dateTime": "a"},
      "end": {"dateTime": "b"}}, None),
    ({"summary": "x", "start": {}, "end": {}}, None),
])
def test_busy_event(event, expected):
    assert google_data.busy_event(event, "America/New_York") == expected


def test_long_titles_are_cut():
    event = {"summary": "x" * 500, "start": {"dateTime": "a"}, "end": {"dateTime": "b"}}
    assert len(google_data.busy_event(event, "UTC")["title"]) == google_data.MAX_TITLE_CHARS


# --- Gmail: past messages with the sender --------------------------------------------


def thread_message(message_id, body, sender="Jordan Lee <jordan@example.com>", to=USER, sent=False):
    name, address = sender.split(" <")
    return {"id": message_id, "from": sender, "sender_name": name, "address": address.rstrip(">").lower(),
            "to": to, "date": "Tue, 20 Oct 2026 16:05:00 -0400", "subject": "Earlier chat", "body": body,
            "sent": sent}


class FakeGmail:
    def __init__(self, thread_ids):
        self.thread_ids = thread_ids
        self.queries = []

    def users(self):
        return self

    def threads(self):
        return self

    def list(self, userId, q, maxResults):
        self.queries.append({"q": q, "maxResults": maxResults})
        return Call({"threads": [{"id": t} for t in self.thread_ids]})


def test_past_messages_search_the_sender_and_skip_this_thread(monkeypatch):
    gmail = FakeGmail(["current", "t1", "t2", "t3"])
    monkeypatch.setattr(google_data, "build", lambda *args, **kwargs: gmail)
    threads = {
        "t1": [thread_message("a", "from Jordan"),
               thread_message("b", "from Sam", sender=f"Sam <{USER}>", to="jordan@example.com", sent=True),
               thread_message("c", "someone else", sender="Other <other@example.com>")],
        "t2": [thread_message(f"d{i}", f"message {i}") for i in range(8)],
        "t3": http_error(404),
    }

    def fake_fetch_thread(creds, thread_id):
        result = threads[thread_id]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(google_data, "fetch_thread", fake_fetch_thread)
    found = google_data.fetch_past_messages("creds", "jordan@example.com", "current", max_threads=10)
    assert gmail.queries == [{"q": 'from:"jordan@example.com" OR to:"jordan@example.com"', "maxResults": 11}]
    assert [m["id"] for m in found] == ["a", "b", "d3", "d4", "d5", "d6", "d7"]  # last 5 per thread; t3 skipped
    assert {m["thread_id"] for m in found} == {"t1", "t2"}


@pytest.mark.parametrize("address", ["", "not an address", 'x@example.com" OR from:"y@example.com'])
def test_unsearchable_addresses_are_not_searched(monkeypatch, address):
    monkeypatch.setattr(google_data, "build", lambda *a, **k: pytest.fail("Gmail should not be called"))
    assert google_data.fetch_past_messages("creds", address, "current") == []


# --- Gathering the drafter's inputs ---------------------------------------------------


@pytest.fixture
def google(monkeypatch):
    """Fake Gmail, Calendar, classifier health and drafter. Returns what the drafter was sent."""
    sent = {}
    thread = [
        thread_message("m1", "Could we find 30 minutes next week?\n\nBest,\nJordan\nRecruiter, Example Co\n+1 617 555 0142"),
        thread_message("m2", "Sure!\n\nOn Tue, Jordan Lee wrote:\n> Could we find 30 minutes?",
                       sender=f"Sam <{USER}>", to="jordan@example.com", sent=True),
        thread_message("m3", "Great, what works for you?"),
    ]
    monkeypatch.setattr(google_data, "fetch_thread", lambda creds, thread_id: [dict(m) for m in thread])
    def calendar_context(creds, days):
        sent["days_read"] = days
        return {"busy": [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z", "calendar": "0"}],
                "events": [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z", "title": "Practice",
                            "calendar": "0", "event_id": "ev1", "attendees": ["coach@example.com"],
                            "fixture_thread_id": ""}],
                "busy_from": "2026-11-09T15:00:00+00:00", "busy_until": "2026-11-23T15:00:00+00:00",
                "timezone": "America/Chicago", "calendars": 2, "unreadable": []}

    monkeypatch.setattr(google_data, "fetch_calendar_context", calendar_context)
    monkeypatch.setattr(google_data, "fetch_past_messages", lambda creds, address, thread_id: [
        {**thread_message("p1", "I prefer mornings.\n\nOn Mon, Sam wrote:\n> hi"), "thread_id": "t9",
         "subject": "Info session", "date": "Tue, 20 Oct 2026 16:05:00 -0400"}])
    monkeypatch.setattr(classifier_client, "health", lambda: {"status": "ok", "model": "m", "rules_version": "1.5"})

    def fake_draft(payload):
        sent.update(payload)
        return {"status": "drafted", "draft_text": "Hi Jordan, ... Sam", "action": "offer_times",
                "offered_times": [{"start": "2026-11-11T10:00:00-06:00", "end": "2026-11-11T10:30:00-06:00",
                                   "label": "Wed, Nov 11, 10:00–10:30 AM CST"}],
                "accepted_time": None, "confirmed_time": None, "checks": [{"name": "answer_well_formed",
                                                                          "passed": True, "detail": "ok"}],
                "context_used": [{"id": "p1", "why": "Prefers mornings", "score": 0.8, "cited": True}],
                "warnings": ["from the drafter"], "model": "gemini-test", "rules_version": "1.0", "attempts": 1,
                "latency_ms": 4000, "label": "new_request"}

    monkeypatch.setattr(drafter_client, "draft", fake_draft)
    return sent


@pytest.fixture
def cache(tmp_path):
    from classification_cache import ClassificationCache
    return ClassificationCache(tmp_path / "fixture.db")


def test_draft_inputs_are_gathered_and_cleaned(google, cache):
    cache.save(USER, "m3", {"label": "proposed_times", "needs_response": True, "reason": "D2.", "model": "m",
                            "rules_version": "1.5"})
    result = draft_inputs.draft_reply("creds", cache, {"name": "Sam Rivera", "email": USER}, "m3", "thread-1")
    assert google["target_index"] == 2 and len(google["thread"]) == 3
    assert "617" not in google["thread"][0]["body"] and "Recruiter" not in google["thread"][0]["body"]
    assert google["thread"][1]["body"] == "Sure!" and google["thread"][1]["from_user"] is True
    assert google["user"] == {"name": "Sam Rivera", "email": USER, "timezone": "America/Chicago"}
    assert google["busy"] == [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z", "calendar": "0"}]
    # The drafter gets titles for tiers only: no event ids, attendees or Fixture's marker.
    assert google["events"] == [{"start": "2026-11-10T14:00:00Z", "end": "2026-11-10T15:00:00Z",
                                 "title": "Practice", "calendar": "0"}]
    assert google["busy_until"] == "2026-11-23T15:00:00+00:00"
    assert "rules" not in google  # no saved rules: the drafter's defaults
    assert google["days_read"] == 14  # the defaults' horizon (drafter_client.rules_defaults is faked below)
    assert google["past_messages"] == [{"id": "p1", "thread_id": "t9", "from": "Jordan Lee <jordan@example.com>",
                                        "to": USER, "date": "Tue, 20 Oct 2026 16:05:00 -0400",
                                        "subject": "Info session", "body": "I prefer mornings.", "from_user": False}]
    assert google["classification"] == {"label": "proposed_times", "needs_response": True, "reason": "D2."}
    assert google["regenerate"] is False and google["message_id"] == "m3" and google["now"]
    # The browser gets the subject and date of each past email used (the drafter only knows ids).
    assert result["context_used"][0] == {"id": "p1", "why": "Prefers mornings", "score": 0.8, "cited": True,
                                              "subject": "Info session", "date": "Tue, Oct 20"}
    assert result["timezone"] == "America/Chicago" and result["warnings"] == ["from the drafter"]


def test_saved_rules_go_with_the_request_and_set_how_far_ahead_to_read(google, cache):
    rules = {"horizon_days": 5, "buffer_minutes": 0}
    draft_inputs.draft_reply("creds", cache, {"name": "", "email": USER}, "m3", "thread-1", user_rules=rules)
    assert google["rules"] == rules and google["days_read"] == 5


def test_without_a_current_cached_label_the_drafter_classifies(google, cache):
    cache.save(USER, "m3", {"label": "none", "needs_response": False, "reason": "x", "model": "m",
                            "rules_version": "1.4"})  # old rules: ignored
    draft_inputs.draft_reply("creds", cache, {"name": "", "email": USER}, "m3", "thread-1", regenerate=True)
    assert "classification" not in google and google["regenerate"] is True


def test_older_email_and_unreadable_calendars_add_warnings(google, cache, monkeypatch):
    monkeypatch.setattr(google_data, "fetch_calendar_context", lambda creds, days: {
        "busy": [], "events": [], "busy_from": "", "busy_until": "2026-11-23T15:00:00+00:00", "timezone": "UTC",
        "calendars": 1, "unreadable": ["Team"]})
    result = draft_inputs.draft_reply("creds", cache, {"name": "", "email": USER}, "m1", "thread-1")
    assert google["target_index"] == 0 and len(google["thread"]) == 1  # up to the email that was opened
    assert result["warnings"][:2] == ["Couldn't read busy times from: Team. Times there may not be free.",
                                      "This thread has newer messages; the draft replies to the email you opened."]


def test_replying_to_your_own_email_skips_the_past_email_search(google, cache, monkeypatch):
    monkeypatch.setattr(google_data, "fetch_past_messages", lambda *a: pytest.fail("no search for the user's own email"))
    draft_inputs.draft_reply("creds", cache, {"name": "", "email": USER}, "m2", "thread-1")
    assert google["past_messages"] == []


# --- The route and the dashboard ---------------------------------------------------------


@pytest.fixture
def browser(monkeypatch):
    """A signed-in browser (credentials faked)."""
    main.store.save(USER, Credentials(token="fake"), name="Sam Rivera")
    monkeypatch.setattr(main, "current_credentials", lambda request: "fake-credentials")
    client = TestClient(main.app)
    session = b64encode(json.dumps({"email": USER}).encode())
    client.cookies.set("session", TimestampSigner(os.environ["SESSION_SECRET"]).sign(session).decode())
    return client


def test_route_returns_the_drafters_answer(google, browser):
    response = browser.post("/api/draft-reply", json={"message_id": "m3", "thread_id": "thread-1"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "drafted" and body["context_used"][0]["subject"] == "Info session"
    assert google["user"]["name"] == "Sam Rivera"


def test_route_sends_the_users_saved_rules(google, browser):
    main.user_settings.save_rules(USER, {"buffer_minutes": 0, "horizon_days": 7}, "2.0+abcd1234")
    try:
        browser.post("/api/draft-reply", json={"message_id": "m3", "thread_id": "thread-1"})
    finally:
        main.user_settings.delete_rules(USER)
    assert google["rules"] == {"buffer_minutes": 0, "horizon_days": 7} and google["days_read"] == 7


def test_route_needs_sign_in(monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: None)
    response = TestClient(main.app).post("/api/draft-reply", json={"message_id": "m3", "thread_id": "t"})
    assert response.status_code == 401 and "sign" in response.json()["error"]


@pytest.mark.parametrize("payload", [
    {"message_id": "m3"},
    {"message_id": "../etc", "thread_id": "t"},
    {"message_id": "m3", "thread_id": "a b"},
])
def test_route_rejects_bad_ids(browser, payload):
    assert browser.post("/api/draft-reply", json=payload).status_code == 422


@pytest.mark.parametrize("error, status", [
    (LookupError("not in thread"), 404),
    (http_error(500), 502),
    (drafter_client.DrafterUnavailable("ConnectError"), 503),
])
def test_route_turns_failures_into_messages(browser, monkeypatch, error, status):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(draft_inputs, "draft_reply", fail)
    response = browser.post("/api/draft-reply", json={"message_id": "m3", "thread_id": "t"})
    assert response.status_code == status and response.json()["error"] == main.DRAFT_ERRORS[
        {404: "not_found", 502: "google", 503: "drafter_down"}[status]]


def test_drafts_are_not_stored_or_logged(google, browser, caplog, monkeypatch):
    marker = "SECRET-" + uuid.uuid4().hex
    monkeypatch.setattr(google_data, "fetch_thread", lambda creds, thread_id: [
        thread_message("m3", f"{marker} could we meet?", sender=f"{marker} <jordan@example.com>")])
    original = drafter_client.draft
    monkeypatch.setattr(drafter_client, "draft", lambda payload: {**original(payload), "draft_text": marker})
    with caplog.at_level(logging.DEBUG):
        response = browser.post("/api/draft-reply", json={"message_id": "m3", "thread_id": "thread-1"})
    assert response.json()["draft_text"] == marker  # the browser gets it...
    assert marker not in caplog.text  # ...the logs don't
    assert "draft message_id=m3 status=drafted" in caplog.text
    with sqlite3.connect(main.DATA_DIR / "fixture.db") as db:  # ...and the database doesn't
        tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        # Fixture's own tables: none can hold a draft (auto_drafts keeps ids, statuses and a fingerprint;
        # setup_done only when the user finished first-run setup).
        assert sorted(tables) == ["auto_draft", "auto_drafts", "classifications", "setup_done", "tracked_threads",
                                  "user_rules", "users"]
        for table in tables:
            assert marker not in json.dumps(db.execute(f"SELECT * FROM {table}").fetchall(), default=str)


def test_dashboard_shows_the_button_only_when_a_reply_is_needed(browser, monkeypatch):
    def labeled(message_id, needs_response):
        return {"id": message_id, "thread_id": f"t-{message_id}", "sender": "Jordan", "address": "j@example.com",
                "subject": "Hi", "date": "Tue, Nov 10", "unread": False, "snippet": "...", "scheduling_match": None}

    emails = [labeled("needs1", True), labeled("fyi1", False)]
    monkeypatch.setattr(google_data, "fetch_events", lambda creds: {"items": [], "calendars": [], "skipped": []})
    monkeypatch.setattr(google_data, "fetch_emails", lambda creds: [dict(e) for e in emails])

    def fake_labels(creds, items, cache, email):
        for item in items:
            needs = item["id"] == "needs1"
            item["ai"] = {"state": "done", "label": "new_request" if needs else "none", "label_name": "x",
                          "needs_response": needs, "reason": "r"}
            item["is_scheduling"], item["needs_response"] = needs, needs
        return {"mode": "gemini", "model": "m", "rules_version": "1.5", "pending": 0, "errors": 0}

    monkeypatch.setattr(main.live_labels, "label_emails", fake_labels)
    page = browser.get("/").text
    # Once in "Needs you" and once in the folded list of recent emails.
    assert page.count('class="btn-draft"') == 2
    assert page.count('href="/draft/t-needs1/needs1" target="_blank"') == 2  # opens the draft tab
    assert "/draft/t-fyi1/fyi1" not in page


def test_draft_tab_page_needs_sign_in():
    response = TestClient(main.app).get("/draft/thread1/m1", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"


def test_draft_tab_page_rejects_strange_ids(browser):
    response = browser.get("/draft/thread1/not..an-id!", follow_redirects=False)
    assert response.status_code in (303, 404)


def test_draft_tab_page_runs_the_draft_script(browser):
    page = browser.get("/draft/thread1/m1").text
    assert 'class="draft-tab" data-message-id="m1" data-thread-id="thread1"' in page
    assert "/static/draft.js" in page and "Drafting your reply" in page


@pytest.mark.parametrize("scopes, can_save", [(main.REQUIRED_SCOPES, "false"),
                                              ([*main.REQUIRED_SCOPES, auto_drafts.DRAFT_SCOPE], "true")])
def test_draft_tab_knows_whether_it_can_save_to_gmail(browser, monkeypatch, scopes, can_save):
    """Without the Gmail draft permission the tab shows the checked reply to copy, instead of failing to save it."""
    monkeypatch.setattr(main, "current_credentials", lambda request: Credentials(token="fake", scopes=list(scopes)))
    page = browser.get("/draft/thread1/m1").text
    assert f'data-can-save="{can_save}"' in page
    assert f'data-gmail-url="https://mail.google.com/mail/?authuser={USER}#all/thread1"' in page
    assert ("You'll copy it into Gmail" in html.unescape(page)) is (can_save == "false")


def test_draft_script_offers_the_reply_to_copy_without_the_permission():
    script = (main.APP_DIR / "static" / "draft.js").read_text()
    assert 'tab.dataset.canSave !== "true"' in script  # known before saving
    assert 'saved.data.code === "no_permission"' in script  # or found out when saving
    assert "navigator.clipboard.writeText" in script


def test_drafting_is_limited_per_account(google, browser, monkeypatch, fresh_usage_limits):
    monkeypatch.setitem(fresh_usage_limits.limits, "draft", usage_limits.Limit(per_minute=1, per_day=99, noun="drafts"))
    assert browser.post("/api/draft-reply", json={"message_id": "m3", "thread_id": "thread-1"}).status_code == 200
    response = browser.post("/api/draft-reply", json={"message_id": "m3", "thread_id": "thread-1"})
    assert response.status_code == 429 and response.json()["code"] == "rate_minute"
    assert "1 drafts a minute" in response.json()["error"] and int(response.headers["Retry-After"]) > 0


def test_draft_script_never_uses_inner_html():
    script = (main.APP_DIR / "static" / "draft.js").read_text()
    assert ".innerHTML" not in script and ".outerHTML" not in script and "insertAdjacentHTML(" not in script
    assert "textContent" in script
