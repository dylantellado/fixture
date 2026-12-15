"""Tests for the settings page (the rules checklist and the auto-draft switch), the dashboard's
Gmail drafts card and activity, and how sign-in records the Gmail draft permission.
The drafter's rule endpoints and Google are fakes; every address is made up."""

import html
import json
import os
from base64 import b64encode

import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from itsdangerous import TimestampSigner

import auto_drafts
import drafter_client
import google_data
import main
import settings_form

USER = "settings.user@example.com"


def session_cookie(data: dict) -> str:
    return TimestampSigner(os.environ["SESSION_SECRET"]).sign(b64encode(json.dumps(data).encode())).decode()


def login(scopes=(*main.REQUIRED_SCOPES, auto_drafts.DRAFT_SCOPE)):
    return Credentials(token="fake", scopes=list(scopes))


@pytest.fixture
def browser(monkeypatch):
    """USER signed in, with the Gmail draft permission; their saved rules and activity cleared."""
    main.store.save(USER, login(), name="Sam Rivera")
    main.user_settings.delete_rules(USER)
    main.user_settings.signed_out(USER)
    main.user_settings.signed_in(USER, gmail_granted=True)
    monkeypatch.setattr(main, "current_credentials", lambda request: login())
    client = TestClient(main.app)
    client.cookies.set("session", session_cookie({"email": USER}))
    return client


# --- The form <-> the rules format ------------------------------------------------------------


def test_the_form_becomes_rules_in_the_drafters_format():
    form = {"mon_on": "1", "mon_start": "09:00", "mon_end": "17:30", "tue_on": "1", "tue_start": "18:00",
            "tue_end": "00:00", "buffer_minutes": "10", "min_notice_hours": "1.5", "horizon_days": "abc",
            "default_meeting_minutes": "", "fixed_keywords": "Practice, exam\nclass, ",
            "protected_keywords": "", "flexible_keywords": "gym", "default_tier": "flexible"}
    rules = settings_form.rules_from_form(form)
    assert rules["weekly_hours"]["mon"] == {"start": "09:00", "end": "17:30"}
    assert rules["weekly_hours"]["tue"] == {"start": "18:00", "end": "24:00"}  # 12:00 AM end = midnight
    assert rules["weekly_hours"]["wed"] is None  # unchecked: no meetings
    assert rules["buffer_minutes"] == 10 and rules["min_notice_hours"] == 1.5
    assert rules["horizon_days"] == "abc" and rules["default_meeting_minutes"] == ""  # the drafter says what's wrong
    assert rules["event_tiers"] == {"fixed": ["Practice", "exam", "class"], "protected": [], "flexible": ["gym"],
                                    "default": "flexible"}
    assert "slot_step_minutes" not in rules and "version" not in rules


def test_form_values_show_the_rules(fake_rules_defaults):
    rules = settings_form.effective(fake_rules_defaults["rules"], {
        "weekly_hours": {**fake_rules_defaults["rules"]["weekly_hours"], "sun": None,
                         "fri": {"start": "10:00", "end": "24:00"}},
        "event_tiers": {"fixed": ["exam", "practice"], "protected": [], "flexible": [], "default": "protected"}})
    shown = settings_form.form_values(rules)
    days = {d["key"]: d for d in shown["days"]}
    assert days["mon"] == {"key": "mon", "name": "Monday", "on": True, "start": "09:00", "end": "18:00"}
    assert days["sun"]["on"] is False and days["fri"]["end"] == "00:00"
    assert shown["buffer_minutes"] == "15" and shown["min_notice_hours"] == "24"
    assert shown["keywords"]["fixed"] == "exam, practice" and shown["default_tier"] == "protected"


def test_errors_are_grouped_by_form_section():
    grouped = settings_form.errors_by_field([
        {"field": "weekly_hours.mon", "message": "Monday: a"}, {"field": "buffer_minutes", "message": "b"},
        {"field": "event_tiers.fixed", "message": "c"}, {"field": "event_tiers.default", "message": "d"},
        {"field": "", "message": "e"}, {"field": "event_tiers", "message": "f"}, {"field": "weekly_hours", "message": "g"}])
    assert grouped == {"mon": ["Monday: a"], "buffer_minutes": ["b"], "fixed": ["c"], "default_tier": ["d"],
                       "general": ["e"], "tiers": ["f"], "days": ["g"]}


# --- The settings page --------------------------------------------------------------------------


def test_settings_needs_sign_in(monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: None)
    response = TestClient(main.app).get("/settings", follow_redirects=False)
    assert response.status_code == 307 and response.headers["location"] == "/"


def test_settings_shows_the_defaults(browser):
    page = browser.get("/settings").text
    assert "Days and hours" in page and "Event tiers" in page and 'name="mon_start" value="09:00"' in page
    assert 'name="sat_on" value="1" >' in page  # weekends are off by default
    assert "You're using Fixture's default rules (version 2.1)" in html.unescape(page)
    assert 'aria-current="page"' in page and ">Settings<" in page


def test_saving_valid_rules_stores_the_drafters_canonical_form(browser, monkeypatch):
    sent = {}

    def validate(rules):
        sent["rules"] = rules
        return {"valid": True, "errors": [], "rules": {"buffer_minutes": 5, "event_tiers": {
            "fixed": ["practice"], "protected": [], "flexible": [], "default": "protected"}},
                "rules_version": "2.0+deadbeef", "description": "d"}

    monkeypatch.setattr(drafter_client, "validate_rules", validate)
    form = {"mon_on": "1", "mon_start": "09:00", "mon_end": "17:00", "buffer_minutes": "5", "min_notice_hours": "24",
            "horizon_days": "14", "default_meeting_minutes": "30", "fixed_keywords": "Practice",
            "default_tier": "protected"}
    response = browser.post("/settings", data=form, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/settings?notice=saved"
    assert sent["rules"]["event_tiers"]["fixed"] == ["Practice"]
    saved = main.user_settings.rules(USER)
    assert saved["rules_version"] == "2.0+deadbeef" and saved["rules"]["buffer_minutes"] == 5
    page = browser.get("/settings?notice=saved").text
    assert "Your rules are saved" in page and "version 2.0+deadbeef" in page and "Reset to defaults" in page


def test_invalid_rules_are_not_saved_and_every_problem_is_shown(browser, monkeypatch):
    monkeypatch.setattr(drafter_client, "validate_rules", lambda rules: {
        "valid": False, "rules": None, "errors": [
            {"field": "weekly_hours.mon", "message": "Monday: the start time must be before the end time."},
            {"field": "buffer_minutes", "message": "Buffer between meetings must be between 0 and 180 minutes."},
            {"field": "event_tiers", "message": 'Event tiers: "practice" is in both Fixed and Flexible; keep it in one tier.'}]})
    form = {"mon_on": "1", "mon_start": "18:00", "mon_end": "09:00", "buffer_minutes": "500",
            "min_notice_hours": "24", "horizon_days": "14", "default_meeting_minutes": "30", "default_tier": "protected"}
    response = browser.post("/settings", data=form)
    assert response.status_code == 422
    assert "Your rules weren't saved." in html.unescape(response.text)
    assert "Monday: the start time must be before the end time." in response.text
    assert "must be between 0 and 180 minutes" in response.text
    page = html.unescape(response.text)  # the tier problem is shown in the Event tiers section, and at the top
    assert page.count('"practice" is in both Fixed and Flexible') == 2
    assert 'name="buffer_minutes" value="500"' in response.text  # what the user typed is kept
    assert main.user_settings.rules(USER) is None


def test_the_drafter_down_is_explained(browser, monkeypatch):
    def down(*args):
        raise drafter_client.DrafterUnavailable("ConnectError")

    monkeypatch.setattr(drafter_client, "rules_defaults", down)
    monkeypatch.setattr(drafter_client, "validate_rules", down)
    assert "can't load your rules right now" in html.unescape(browser.get("/settings").text)
    response = browser.post("/settings", data={"buffer_minutes": "5"})
    assert response.status_code == 503 and "can't load your rules right now" in html.unescape(response.text)
    assert main.user_settings.rules(USER) is None


def test_reset_deletes_the_saved_rules(browser):
    main.user_settings.save_rules(USER, {"buffer_minutes": 0}, "2.0+00000000")
    response = browser.post("/settings/reset", follow_redirects=False)
    assert response.headers["location"] == "/settings?notice=reset" and main.user_settings.rules(USER) is None


def test_the_auto_draft_switch(browser):
    assert "Draft replies in Gmail automatically" in browser.get("/settings").text
    response = browser.post("/settings/auto-draft", data={"enabled": "off", "back": "/"}, follow_redirects=False)
    assert response.headers["location"] == "/?notice=auto_off"
    assert main.user_settings.auto_draft(USER)["active"] is False
    browser.post("/settings/auto-draft", data={"enabled": "on", "back": "https://evil.example.com"},
                 follow_redirects=False)
    assert main.user_settings.auto_draft(USER)["active"] is True


def test_without_the_permission_settings_offers_to_allow_it(browser, monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: login(scopes=main.REQUIRED_SCOPES))
    page = browser.get("/settings").text
    assert "Allow Gmail drafts" in page and "Manage drafts and send emails" in page


# --- The dashboard: Gmail drafts card, needs your attention, activity ---------------------------


@pytest.fixture
def dashboard(browser, monkeypatch):
    monkeypatch.setattr(google_data, "fetch_events", lambda creds: {"items": [], "calendars": [], "skipped": []})
    monkeypatch.setattr(google_data, "fetch_emails", lambda creds: [
        {"id": "dash-drafted", "thread_id": "t-dash-1", "sender": "Jordan", "address": "j@example.com",
         "subject": "Coffee?", "date": "Tue, Nov 10", "unread": False, "snippet": "...", "scheduling_match": None}])

    def labels(creds, items, cache, email):
        for item in items:
            item["ai"] = {"state": "done", "label": "new_request", "label_name": "New request",
                          "needs_response": True, "reason": "r"}
            item["is_scheduling"] = item["needs_response"] = True
        return {"mode": "gemini", "model": "m", "rules_version": "1.5", "pending": 0, "errors": 0}

    monkeypatch.setattr(main.live_labels, "label_emails", labels)
    monkeypatch.setattr(google_data, "fetch_email_headers", lambda creds, ids: {
        i: {"id": i, "sender": "Riley Chen", "subject": "Advising meeting"} for i in ids})
    for message_id, thread_id, status, reason in [
            ("dash-drafted", "t-dash-1", "drafted", "Offers 2 times from your calendar."),
            ("dash-attn", "t-dash-2", "needs_attention", "No free 30-minute time in the next 14 days fits your rules.")]:
        main.activity.claim(USER, message_id, thread_id)
        main.activity.finish(USER, message_id, status, status, reason, rules_version="2.0")
    yield browser
    for message_id in ("dash-drafted", "dash-attn"):
        main.activity.finish(USER, message_id, "dismissed", "x", "x")


def test_dashboard_shows_drafts_attention_and_activity(dashboard, monkeypatch):
    monkeypatch.setattr(main, "AUTO_DRAFT_ON", True)  # as in the real app (tests turn the background check off)
    page = dashboard.get("/").text
    assert "Auto-drafts on" in page and "Check now" in page and "Pause" in page
    # Last checked and Check now sit in the greeting at the top, not below the calendar.
    welcome = page.split('class="welcome"')[1].split("<h2>Needs you</h2>")[0]
    assert "Last checked" in welcome and "/auto-drafts/check-now" in welcome
    assert "Needs you" in page and "Riley Chen" in page and "No free 30-minute time" in page
    assert 'action="/auto-drafts/dash-attn/dismiss"' in page
    assert 'href="/draft/t-dash-2/dash-attn"' in page  # Draft reply in Gmail right there
    assert "Fixture activity" in page and "Offers 2 times from your calendar." in page
    assert "Draft in Gmail" in page and "#all/t-dash-1" in page


def test_dismiss_takes_an_email_off_the_attention_list(dashboard):
    response = dashboard.post("/auto-drafts/dash-attn/dismiss", follow_redirects=False)
    assert response.headers["location"] == "/?notice=dismissed"
    assert main.activity.get(USER, "dash-attn")["status"] == "dismissed"
    assert 'action="/auto-drafts/dash-attn/dismiss"' not in dashboard.get("/").text


def test_dashboard_without_the_permission_offers_to_allow_it(dashboard, monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: login(scopes=main.REQUIRED_SCOPES))
    page = dashboard.get("/").text
    assert "Allow on Google" in page and "Not allowed yet" in page


def test_check_now_is_off_when_the_app_has_auto_drafting_off(dashboard, monkeypatch):
    monkeypatch.setattr(main.watcher, "check_now", lambda email, wait=0: pytest.fail("AUTO_DRAFT=off in tests"))
    response = dashboard.post("/auto-drafts/check-now", follow_redirects=False)
    assert response.headers["location"] == "/?notice=checked"
    assert "Off for this app" in dashboard.get("/").text


@pytest.mark.parametrize("finished, notice", [(True, "checked"), (False, "checking")])
def test_check_now_waits_for_the_check(dashboard, monkeypatch, finished, notice):
    waited = []
    monkeypatch.setattr(main, "AUTO_DRAFT_ON", True)
    monkeypatch.setattr(main.watcher, "check_now", lambda email, wait=0: waited.append(wait) or finished)
    response = dashboard.post("/auto-drafts/check-now", follow_redirects=False)
    assert waited == [main.CHECK_NOW_WAIT_SECONDS]
    assert response.headers["location"] == f"/?notice={notice}"


def test_the_watchers_check_now_reports_whether_it_finished(monkeypatch):
    import threading

    import auto_drafts
    release = threading.Event()
    watcher = auto_drafts.Watcher(stores=None)
    monkeypatch.setattr(watcher, "_check_one", lambda email: release.wait(2))
    assert watcher.check_now("a@example.com", wait=0.05) is False  # still running
    release.set()
    assert watcher.check_now("a@example.com", wait=2) is True


# --- Sign-in: the Gmail draft permission is optional and recorded -------------------------------


class FakeFlow:
    def __init__(self, granted):
        self.credentials = Credentials(token="t", refresh_token="r", client_id="c", client_secret="s",
                                       token_uri="https://oauth2.googleapis.com/token", scopes=main.SCOPES)
        self.credentials._granted_scopes = granted

    def fetch_token(self, authorization_response):
        pass


def sign_in(monkeypatch, granted):
    monkeypatch.setattr(main, "make_flow", lambda **kwargs: FakeFlow(granted))
    monkeypatch.setattr(google_data, "fetch_profile", lambda creds: {"email": USER, "name": "Sam", "picture": None})
    main.user_settings.signed_out(USER)
    client = TestClient(main.app)
    client.cookies.set("session", session_cookie({"state": "s1", "code_verifier": "v"}))
    return client.get("/auth/callback?state=s1&code=c", follow_redirects=False)


def test_granting_drafts_turns_auto_drafting_on(monkeypatch):
    response = sign_in(monkeypatch, [*main.REQUIRED_SCOPES, auto_drafts.DRAFT_SCOPE, "openid"])
    assert response.headers["location"] == "/"
    assert main.user_settings.auto_draft(USER)["active"] is True
    assert auto_drafts.can_draft(main.store.load(USER))


def test_without_drafts_fixture_stays_read_only(monkeypatch):
    response = sign_in(monkeypatch, [*main.REQUIRED_SCOPES, "openid"])
    assert response.headers["location"] == "/"
    state = main.user_settings.auto_draft(USER)
    assert state["active"] is False and state["gmail_granted"] is False
    stored = main.store.load(USER)
    assert not auto_drafts.can_draft(stored) and auto_drafts.DRAFT_SCOPE not in stored.scopes  # saved as granted


def test_reading_calendar_and_gmail_is_still_required(monkeypatch):
    response = sign_in(monkeypatch, ["openid", auto_drafts.DRAFT_SCOPE])
    assert response.headers["location"] == "/?error=scopes"


def test_needs_you_lists_each_thread_once_and_leaves_out_answered_and_tracked_ones():
    account = "needs-you@example.com"
    main.activity.claim(account, "closed", "t-closed")
    main.activity.finish(account, "closed", "dismissed", "dismissed", "x")
    attention = [{"message_id": "attn", "thread_id": "t-attn", "sender": "Ana", "subject": "Lunch?",
                  "reason": "No free time.", "when": "1 h ago", "gmail_url": "g"}]

    def email(i, needs=True, **extra):
        return {"id": i, "thread_id": f"t-{i}", "sender": i, "subject": "s", "date": "Tue", "needs_response": needs,
                "ai": {"reason": f"why {i}"}, **extra}

    def thread(thread_id, last, stage, **extra):
        return {"thread_id": thread_id, "last_message_id": last, "shown_stage": stage, "with": "Alex Kim",
                "subject": "Coffee", "when": "2 h ago", "gmail_url": "g", **extra}
    inbox = [email("attn"), email("new"), email("fyi", needs=False), email("closed"), email("tracked"),
             email("drafted", gmail_draft_url="https://mail.google.com/x")]
    threads = [thread("t-tracked", "tracked", "waiting_on_them")]  # the tracker read it: not waiting on you
    rows = main.needs_you(account, inbox, attention, threads)
    assert [r["id"] for r in rows] == ["attn", "new", "drafted"]
    assert rows[0]["why"] == "No free time."         # the auto-drafter's reason, once
    assert rows[1]["why"] == "why new" and rows[1]["draft_url"] is None
    assert rows[2]["draft_url"] == "https://mail.google.com/x"


def test_threads_waiting_on_you_are_in_needs_you_with_fixtures_draft():
    """A tracked thread at "Waiting on you" is the one thing to do: it must not read "all caught up"."""
    account = "waiting@example.com"

    def thread(thread_id, last, stage):
        return {"thread_id": thread_id, "last_message_id": last, "shown_stage": stage, "with": "Alex Kim",
                "subject": "Coffee before winter break?", "when": "2 h ago", "gmail_url": f"g-{thread_id}"}
    newer = {"id": "newer", "thread_id": "t-newer", "sender": "Sam", "subject": "s", "date": "Tue",
             "needs_response": True, "ai": {"reason": "Asks for times."}}
    threads = [thread("t-coffee", "coffee-2", "waiting_on_me"),
               thread("t-newer", "older", "waiting_on_them"),   # a newer email the tracker hasn't read yet
               thread("t-replied", "replied-1", "waiting_on_me"),  # the user already answered it
               thread("t-agreed", "agreed-1", "time_agreed")]   # Scheduling threads asks for approval
    rows = main.needs_you(account, [newer], [], threads, {"t-coffee": "https://mail.google.com/draft"}, {"replied-1"})
    assert [(r["id"], r["thread_id"]) for r in rows] == [("newer", "t-newer"), ("coffee-2", "t-coffee")]
    coffee = rows[1]
    assert coffee["sender"] == "Alex Kim" and coffee["draft_url"] == "https://mail.google.com/draft"
    assert coffee["why"] == "Fixture's reply is waiting in your Gmail drafts."
    main.activity.claim(account, "coffee-2", "t-coffee")
    main.activity.finish(account, "coffee-2", "dismissed", "dismissed", "x")  # Dismiss takes it off
    assert [r["id"] for r in main.needs_you(account, [], [], threads, {}, {"replied-1"})] == []


def test_thread_with_is_never_the_user():
    assert main.thread_with({"sender": "Alex Kim", "address": "alex@example.com"}, USER) == "Alex Kim"
    assert main.thread_with({"sender": "Me", "address": USER, "sent": True, "to": "Alex Kim"}, USER) == "Alex Kim"
    assert main.thread_with({}, USER) == "(email no longer in your inbox)"


def test_an_answered_email_leaves_the_dashboard(dashboard, monkeypatch):
    monkeypatch.setattr(google_data, "fetch_emails", lambda creds: [
        {"id": "dash-answered", "thread_id": "t-dash-3", "sender": "Sam", "address": "s@example.com",
         "subject": "Dinner?", "date": "Tue, Nov 10", "unread": False, "snippet": "...", "scheduling_match": None}])
    monkeypatch.setattr(google_data, "replied_to", lambda creds, messages: {"dash-attn", "dash-answered"})
    page = dashboard.get("/").text
    assert 'action="/auto-drafts/dash-attn/dismiss"' not in page
    assert main.activity.get(USER, "dash-attn")["status"] == "resolved"
    assert ">Replied</span>" in page and "Needs response</span>" not in page


def test_dismiss_works_on_an_email_the_auto_drafter_never_saw(dashboard):
    response = dashboard.post("/auto-drafts/dash-new/dismiss", data={"thread_id": "t-dash-new"},
                              follow_redirects=False)
    assert response.headers["location"] == "/?notice=dismissed"
    assert main.activity.get(USER, "dash-new")["status"] == "dismissed"
    main.activity.finish(USER, "dash-new", "dismissed", "x", "x")
