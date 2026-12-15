"""Tests for first-run setup (/setup), the gate that sends new users there, and "Delete my data".
The drafter's rule endpoints and Google are fakes; every address is made up."""

import html
import json
import os
from base64 import b64encode

import httplib2
import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from itsdangerous import TimestampSigner

import auto_drafts
import drafter_client
import google_data
import main
import settings_form
from user_settings import UserSettings

USER = "new.user@example.com"
VALID = {"valid": True, "errors": [], "rules_version": "2.1+5e7a1c00", "description": "d",
         "rules": {"weekly_hours": {"mon": {"start": "10:00", "end": "16:00"}, "tue": None, "wed": None, "thu": None,
                                    "fri": None, "sat": None, "sun": None},
                   "event_tiers": {"fixed": ["soccer practice"], "protected": [], "flexible": [],
                                   "default": "protected"}}}
FORM = {"mon_on": "1", "mon_start": "10:00", "mon_end": "16:00", "buffer_minutes": "15", "min_notice_hours": "24",
        "horizon_days": "14", "default_meeting_minutes": "30", "fixed_keywords": "Soccer Practice",
        "protected_keywords": "", "flexible_keywords": "", "default_tier": "protected", "auto_draft": "on"}


def session_cookie(data: dict) -> str:
    return TimestampSigner(os.environ["SESSION_SECRET"]).sign(b64encode(json.dumps(data).encode())).decode()


def login(scopes=(*main.REQUIRED_SCOPES, auto_drafts.DRAFT_SCOPE)):
    return Credentials(token="fake", refresh_token="refresh", scopes=list(scopes))


def event(title: str) -> dict:
    return {"start": "2026-12-15T15:00:00-05:00", "end": "2026-12-15T16:00:00-05:00", "title": title}


@pytest.fixture
def first_run(monkeypatch, set_up_users):
    """USER signed in for the first time, with the Gmail draft permission. Setup is checked for real."""
    monkeypatch.setattr(main.user_settings, "setup_done", set_up_users)
    main.store.save(USER, login(), name="Robin Park")
    main.user_settings.delete_account(USER)
    main.user_settings.signed_in(USER, gmail_granted=True)
    monkeypatch.setattr(main, "current_credentials", lambda request: login())
    monkeypatch.setattr(google_data, "fetch_calendar_context", lambda creds, days=14: {
        "timezone": "America/Chicago", "events": [event("Soccer Practice"), event("soccer practice"),
                                                  event("CS 181 Lecture"), event("CS 181 Lecture"),
                                                  event("Dentist")]})
    client = TestClient(main.app)
    client.cookies.set("session", session_cookie({"email": USER}))
    return client


# --- The gate: new users set up first, once ------------------------------------------------------


@pytest.mark.parametrize("path", ["/", "/settings", "/draft/t1/m1"])
def test_pages_send_a_new_user_to_setup(first_run, path):
    response = first_run.get(path, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/setup"


def test_the_background_check_waits_for_setup(first_run, monkeypatch):
    ran = []
    monkeypatch.setattr(auto_drafts, "check_user", lambda stores, email: ran.append("draft"))
    monkeypatch.setattr(auto_drafts, "track_user", lambda stores, email: ran.append("track"))
    auto_drafts.run_checks(main.stores, USER)
    assert ran == []
    main.user_settings.finish_setup(USER)
    auto_drafts.run_checks(main.stores, USER)
    assert ran == ["draft", "track"]


def test_after_setup_it_is_never_asked_again(first_run):
    main.user_settings.finish_setup(USER)
    response = first_run.get("/setup", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"
    response = first_run.post("/setup", data=FORM, follow_redirects=False)
    assert response.headers["location"] == "/" and main.user_settings.rules(USER) is None  # nothing changed


def test_setup_needs_sign_in(monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: None)
    response = TestClient(main.app).get("/setup", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/"


class FakeFlow:
    def __init__(self):
        self.credentials = Credentials(token="t", refresh_token="r", client_id="c", client_secret="s",
                                       token_uri="https://oauth2.googleapis.com/token", scopes=main.SCOPES)
        self.credentials._granted_scopes = [*main.REQUIRED_SCOPES, "openid"]

    def fetch_token(self, authorization_response):
        pass


@pytest.mark.parametrize("done, goes_to", [(False, "/setup"), (True, "/")])
def test_sign_in_opens_setup_only_the_first_time(monkeypatch, first_run, done, goes_to):
    if done:
        main.user_settings.finish_setup(USER)
    monkeypatch.setattr(main, "make_flow", lambda **kwargs: FakeFlow())
    monkeypatch.setattr(google_data, "fetch_profile", lambda creds: {"email": USER, "name": "Robin", "picture": None})
    client = TestClient(main.app)
    client.cookies.set("session", session_cookie({"state": "s1", "code_verifier": "v"}))
    response = client.get("/auth/callback?state=s1&code=c", follow_redirects=False)
    assert response.headers["location"] == goes_to


# --- The setup page --------------------------------------------------------------------------------


def test_setup_shows_the_defaults_the_time_zone_and_recurring_events(first_run):
    page = html.unescape(first_run.get("/setup").text)
    assert "Set up Fixture" in page and "Save and start" in page
    assert 'name="mon_start" value="09:00"' in page and 'name="mon_end" value="18:00"' in page
    assert 'name="sat_on" value="1" >' in page  # weekends start unticked
    assert "(America/Chicago)" in page
    assert 'data-keyword="Soccer Practice"' in page and 'data-keyword="CS 181 Lecture"' in page
    assert 'data-keyword="Dentist"' not in page  # once isn't a pattern
    assert 'name="auto_draft" value="on" checked' in page


def test_setup_without_the_drafts_permission_says_fixture_stays_read_only(first_run, monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: login(scopes=main.REQUIRED_SCOPES))
    page = first_run.get("/setup").text
    assert 'name="auto_draft"' not in page and "Fixture stays read-only" in page


def test_setup_works_when_the_calendar_cant_be_read(first_run, monkeypatch):
    def broken(creds, days=14):
        raise HttpError(httplib2.Response({"status": 500}), b"{}")
    monkeypatch.setattr(google_data, "fetch_calendar_context", broken)
    page = first_run.get("/setup").text
    assert "Save and start" in page and 'data-keyword="' not in page


def test_saving_setup_saves_the_rules_starts_auto_drafts_and_opens_the_dashboard(first_run, monkeypatch):
    sent = {}
    monkeypatch.setattr(drafter_client, "validate_rules", lambda rules: sent.update(rules=rules) or VALID)
    response = first_run.post("/setup", data=FORM, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/?notice=setup_done"
    assert sent["rules"]["event_tiers"]["fixed"] == ["Soccer Practice"]
    assert sent["rules"]["weekly_hours"]["tue"] is None
    assert main.user_settings.rules(USER)["rules_version"] == "2.1+5e7a1c00"
    assert main.user_settings.setup_done(USER)
    assert main.user_settings.auto_draft(USER)["active"] is True


def test_unticking_auto_drafts_in_setup_pauses_them(first_run, monkeypatch):
    monkeypatch.setattr(drafter_client, "validate_rules", lambda rules: VALID)
    first_run.post("/setup", data={k: v for k, v in FORM.items() if k != "auto_draft"}, follow_redirects=False)
    state = main.user_settings.auto_draft(USER)
    assert state["enabled"] is False and state["active"] is False and main.user_settings.setup_done(USER)


def test_without_the_drafts_permission_setup_leaves_the_switch_for_later(first_run, monkeypatch):
    monkeypatch.setattr(main, "current_credentials", lambda request: login(scopes=main.REQUIRED_SCOPES))
    main.user_settings.signed_in(USER, gmail_granted=False)
    monkeypatch.setattr(drafter_client, "validate_rules", lambda rules: VALID)
    first_run.post("/setup", data=FORM, follow_redirects=False)
    # Allowing Gmail drafts later (signing in again with it) turns auto-drafting on.
    main.user_settings.signed_in(USER, gmail_granted=True)
    assert main.user_settings.auto_draft(USER)["active"] is True


def test_invalid_setup_is_not_saved_and_shows_every_problem(first_run, monkeypatch):
    monkeypatch.setattr(drafter_client, "validate_rules", lambda rules: {
        "valid": False, "rules": None, "errors": [
            {"field": "weekly_hours.mon", "message": "Monday: the start time must be before the end time."},
            {"field": "buffer_minutes", "message": "Buffer between meetings must be between 0 and 180 minutes."}]})
    response = first_run.post("/setup", data={**FORM, "mon_start": "18:00", "buffer_minutes": "500"})
    assert response.status_code == 422
    page = html.unescape(response.text)
    assert "Nothing was saved yet." in page and "Monday: the start time must be before the end time." in page
    assert '<details class="setup-more" open' in page.replace("\n", " ").replace("  ", " ")  # the error is visible
    assert 'name="buffer_minutes" value="500"' in page  # what the user typed is kept
    assert main.user_settings.rules(USER) is None and not main.user_settings.setup_done(USER)


def test_setup_when_the_drafter_is_down(first_run, monkeypatch):
    def down(*args):
        raise drafter_client.DrafterUnavailable("ConnectError")
    monkeypatch.setattr(drafter_client, "rules_defaults", down)
    monkeypatch.setattr(drafter_client, "validate_rules", down)
    assert "can't load the setup right now" in html.unescape(first_run.get("/setup").text)
    response = first_run.post("/setup", data=FORM)
    assert response.status_code == 503 and "nothing was saved" in html.unescape(response.text)
    assert not main.user_settings.setup_done(USER)


def test_suggestions_are_recurring_titles_that_fit_a_keyword():
    titles = ["Soccer Practice", "soccer  practice", "CS 181 Lecture", "CS 181 Lecture", "CS 181 Lecture",
              "Dentist", "Lunch, with Sam", "Lunch, with Sam", "x" * 41, "x" * 41, "", None, "!!", "!!"]
    assert settings_form.suggest_fixed(titles) == ["CS 181 Lecture", "Soccer Practice"]
    many = [f"Class {i}" for i in range(12) for _ in range(2)]
    assert len(settings_form.suggest_fixed(many)) == settings_form.MAX_SUGGESTIONS


def test_accounts_that_saved_rules_before_setup_existed_count_as_set_up(tmp_path):
    db = tmp_path / "fixture.db"
    old = UserSettings(db)
    old.save_rules("early@example.com", {"buffer_minutes": 0}, "2.0+00000000")
    assert UserSettings(db).setup_done("early@example.com")  # the migration on start-up
    assert not UserSettings(db).setup_done("brand.new@example.com")


# --- Delete my data -----------------------------------------------------------------------------------


@pytest.fixture
def stored(first_run):
    """USER with something in every table Fixture keeps."""
    main.user_settings.finish_setup(USER)
    main.user_settings.save_rules(USER, {"buffer_minutes": 0}, "2.1+00000000")
    main.label_cache.save(USER, "m1", {"label": "none", "needs_response": False, "reason": "r", "model": "f",
                                       "rules_version": "x"})
    main.activity.claim(USER, "m1", "t1")
    main.tracking.save_result(USER, "t1", ["m1"], {"stage": "waiting_on_me"})
    return first_run


def test_delete_my_data_deletes_everything_and_disconnects_google(stored, monkeypatch):
    revoked, forgotten = [], []
    monkeypatch.setattr(google_data, "revoke_access", lambda creds: revoked.append(creds.refresh_token) or True)
    monkeypatch.setattr(main.chat_inputs, "forget", forgotten.append)
    response = stored.post("/settings/delete-account", data={"confirm": "delete"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/?notice=deleted"
    assert revoked == ["refresh"] and forgotten == [USER]  # the chat's in-memory copy goes too
    assert main.store.load_profile(USER) is None and main.user_settings.rules(USER) is None
    assert not main.user_settings.setup_done(USER) and main.user_settings.auto_draft(USER)["enabled"] is False
    assert main.label_cache.load_many(USER, ["m1"], "x") == {}
    assert main.activity.get(USER, "m1") is None and main.tracking.get(USER, "t1") is None
    assert "email" not in stored.cookies.get("session", "")  # signed out


def test_delete_needs_the_box_ticked(stored, monkeypatch):
    monkeypatch.setattr(google_data, "revoke_access", lambda creds: pytest.fail("revoked without confirming"))
    response = stored.post("/settings/delete-account", data={}, follow_redirects=False)
    assert response.headers["location"] == "/settings?notice=delete_unconfirmed#delete"
    assert main.store.load_profile(USER) is not None and main.activity.get(USER, "m1") is not None


def test_when_google_doesnt_confirm_the_user_is_told_where_to_remove_access(stored, monkeypatch):
    monkeypatch.setattr(google_data, "revoke_access", lambda creds: False)
    response = stored.post("/settings/delete-account", data={"confirm": "delete"}, follow_redirects=False)
    assert response.headers["location"] == "/?notice=deleted_keep_access"
    assert main.store.load_profile(USER) is None  # deleted anyway


def test_settings_page_has_delete_my_data(stored):
    page = stored.get("/settings").text
    assert 'action="/settings/delete-account"' in page and 'name="confirm" value="delete" required' in page


class FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


@pytest.mark.parametrize("outcome, expected", [(200, True), (400, False), ("error", False)])
def test_revoke_access_asks_google_and_never_raises(monkeypatch, outcome, expected):
    calls = []

    def post(url, data, timeout, headers):
        calls.append((url, data))
        if outcome == "error":
            raise google_data.requests.ConnectionError("down")
        return FakeResponse(outcome)
    monkeypatch.setattr(google_data.requests, "post", post)
    assert google_data.revoke_access(login()) is expected
    assert calls == [(google_data.REVOKE_URL, {"token": "refresh"})]  # the refresh token revokes the whole grant
    assert google_data.revoke_access(Credentials(token=None)) is False  # nothing to revoke
