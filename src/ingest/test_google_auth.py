"""Tests for google_auth.py and list_events.py, the Google Calendar check.

Nothing here talks to Google or opens a browser: the Google library classes are
swapped for small fakes, and the secrets/ files are redirected to a temp folder.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from google.oauth2.credentials import Credentials

import google_auth
import list_events

CALENDAR_READONLY = "https://www.googleapis.com/auth/calendar.readonly"


# --- Fakes for the Google sign-in library ---


class FakeCredentials:
    """Stands in for google.oauth2.credentials.Credentials."""

    def __init__(self, token="saved-token", valid=True, expired=False, refresh_token="refresh-1", scopes=None):
        self.token = token
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.scopes = [CALENDAR_READONLY] if scopes is None else scopes
        self.refreshed_with = None

    def has_scopes(self, scopes):
        return set(scopes) <= set(self.scopes)

    def refresh(self, request):
        # The real one calls Google; this only marks the token as fresh.
        self.refreshed_with = request
        self.token, self.valid, self.expired = "refreshed-token", True, False

    def to_json(self):
        return json.dumps({"token": self.token, "scopes": self.scopes})


class FakeRequest:
    """Stands in for google.auth.transport.requests.Request (the HTTP transport)."""


@pytest.fixture
def google(tmp_path, monkeypatch):
    """Point google_auth at temp files and fake Google classes; returns what the fakes saw."""
    seen = SimpleNamespace(
        token_file=tmp_path / "token.json",
        credentials_file=tmp_path / "credentials.json",
        saved_login=None,  # what from_authorized_user_file returns
        browser_login=FakeCredentials(token="browser-token"),  # what the sign-in flow returns
        flows=[],  # one entry per browser sign-in
    )
    seen.credentials_file.write_text('{"installed": {}}')  # the OAuth client file; never parsed by the fakes
    monkeypatch.setattr(google_auth, "TOKEN_FILE", seen.token_file)
    monkeypatch.setattr(google_auth, "CREDENTIALS_FILE", seen.credentials_file)

    class FakeCredentialsClass:
        @staticmethod
        def from_authorized_user_file(path):
            assert path == str(seen.token_file)
            return seen.saved_login

    class FakeFlow:
        @staticmethod
        def from_client_secrets_file(path, scopes):
            seen.flows.append({"path": path, "scopes": scopes})
            return FakeFlow()

        def run_local_server(self, port):
            seen.flows[-1]["port"] = port
            return seen.browser_login

    monkeypatch.setattr(google_auth, "Credentials", FakeCredentialsClass)
    monkeypatch.setattr(google_auth, "InstalledAppFlow", FakeFlow)
    monkeypatch.setattr(google_auth, "Request", FakeRequest)
    return seen


def save_login(google, creds):
    """Pretend an earlier run saved this login in token.json."""
    google.token_file.write_text("saved login")
    google.saved_login = creds


# --- google_auth.get_credentials ---


def test_scopes_are_calendar_read_only():
    # Privacy guarantee: the Calendar check can read events but never change them.
    assert google_auth.SCOPES == [CALENDAR_READONLY]


def test_saved_valid_login_is_reused_without_a_browser(google):
    # A good token.json signs in silently and isn't rewritten.
    saved = FakeCredentials()
    save_login(google, saved)
    assert google_auth.get_credentials() is saved
    assert google.flows == []
    assert saved.refreshed_with is None
    assert google.token_file.read_text() == "saved login"


def test_expired_login_is_refreshed_and_saved(google):
    # An expired token with a refresh token is renewed without a browser, and the new one is saved.
    saved = FakeCredentials(valid=False, expired=True)
    save_login(google, saved)
    assert google_auth.get_credentials() is saved
    assert isinstance(saved.refreshed_with, FakeRequest)
    assert google.flows == []
    assert json.loads(google.token_file.read_text())["token"] == "refreshed-token"


def test_expired_login_without_refresh_token_signs_in_again(google):
    # No refresh token means the only way back in is the browser sign-in.
    save_login(google, FakeCredentials(valid=False, expired=True, refresh_token=None))
    assert google_auth.get_credentials() is google.browser_login
    assert len(google.flows) == 1


def test_first_run_signs_in_through_the_browser_and_saves_token(google):
    # No token.json: run the installed-app flow with our client file and read-only scopes, then save the login.
    assert not google.token_file.exists()
    assert google_auth.get_credentials() is google.browser_login
    assert google.flows == [{"path": str(google.credentials_file), "scopes": [CALENDAR_READONLY], "port": 0}]
    assert json.loads(google.token_file.read_text())["token"] == "browser-token"


def test_login_missing_a_scope_signs_in_again(google, capsys):
    # A token made before SCOPES changed is thrown away, even if it is still valid.
    save_login(google, FakeCredentials(scopes=[]))
    assert google_auth.get_credentials() is google.browser_login
    assert "Permissions changed" in capsys.readouterr().out
    assert json.loads(google.token_file.read_text())["token"] == "browser-token"


def test_missing_oauth_client_file_gives_a_clear_error(google):
    # Without secrets/credentials.json, say where to put it instead of failing inside the Google library.
    google.credentials_file.unlink()
    with pytest.raises(FileNotFoundError, match="Download the OAuth client JSON") as error:
        google_auth.get_credentials()
    assert str(google.credentials_file) in str(error.value)
    assert google.flows == []
    assert not google.token_file.exists()


def test_saved_token_round_trips_with_the_real_library(tmp_path, monkeypatch):
    # With the real google-auth Credentials (no network): the token saved after the first
    # sign-in is read back on the next run and used without opening the browser again.
    expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None)  # google-auth uses naive UTC
    first_login = Credentials(
        token="access-token",
        refresh_token="refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="fake-client.apps.googleusercontent.com",
        client_secret="fake-secret",
        scopes=[CALENDAR_READONLY],
        expiry=expiry,
    )
    browser_sign_ins = []

    class FakeFlow:
        @staticmethod
        def from_client_secrets_file(path, scopes):
            browser_sign_ins.append(path)
            return SimpleNamespace(run_local_server=lambda port: first_login)

    (tmp_path / "credentials.json").write_text("{}")
    monkeypatch.setattr(google_auth, "TOKEN_FILE", tmp_path / "token.json")
    monkeypatch.setattr(google_auth, "CREDENTIALS_FILE", tmp_path / "credentials.json")
    monkeypatch.setattr(google_auth, "InstalledAppFlow", FakeFlow)

    assert google_auth.get_credentials() is first_login
    second = google_auth.get_credentials()
    assert len(browser_sign_ins) == 1  # only the first run opened the browser
    assert isinstance(second, Credentials)
    assert second.valid and second.token == "access-token"
    assert second.scopes == [CALENDAR_READONLY]


# --- list_events.main ---


class FakeCalendar:
    """Stands in for the Calendar API client. It only has events().list(), so any write call would fail."""

    def __init__(self, response):
        self.response = response
        self.built_with = None
        self.list_args = None

    def events(self):
        return self

    def list(self, **kwargs):
        self.list_args = kwargs
        return self

    def execute(self):
        return self.response


@pytest.fixture
def calendar(monkeypatch):
    """Returns a function that installs a fake Calendar answering with `response`."""

    def install(response):
        fake = FakeCalendar(response)

        def fake_build(api, version, credentials):
            fake.built_with = (api, version, credentials)
            return fake

        monkeypatch.setattr(list_events, "build", fake_build)
        monkeypatch.setattr(list_events, "get_credentials", lambda: "fake-credentials")
        return fake

    return install


def test_asks_for_the_next_ten_events_on_the_primary_calendar(calendar):
    # The query: primary calendar, from now, recurring events expanded, in start order.
    fake = calendar({"items": []})
    before = datetime.now(timezone.utc)
    list_events.main()
    assert fake.built_with == ("calendar", "v3", "fake-credentials")
    time_min = datetime.fromisoformat(fake.list_args.pop("timeMin"))
    assert before <= time_min <= datetime.now(timezone.utc)
    assert fake.list_args == {"calendarId": "primary", "maxResults": 10, "singleEvents": True, "orderBy": "startTime"}


def test_prints_timed_and_all_day_events(calendar, capsys):
    # Timed events show dateTime, all-day events show date; missing title and attendees get placeholders.
    calendar(
        {
            "items": [
                {
                    "summary": "Coffee chat",
                    "start": {"dateTime": "2026-12-14T10:00:00-05:00"},
                    "end": {"dateTime": "2026-12-14T10:30:00-05:00"},
                    "attendees": [{"email": "dana@college.example"}, {"email": "priya@example.com"}],
                },
                {"start": {"date": "2026-12-15"}, "end": {"date": "2026-12-16"}},
            ]
        }
    )
    list_events.main()
    assert capsys.readouterr().out.splitlines() == [
        "Coffee chat",
        "  Start:     2026-12-14T10:00:00-05:00",
        "  End:       2026-12-14T10:30:00-05:00",
        "  Attendees: dana@college.example, priya@example.com",
        "",
        "(no title)",
        "  Start:     2026-12-15",
        "  End:       2026-12-16",
        "  Attendees: none",
        "",
    ]


@pytest.mark.parametrize("response", [{"items": []}, {}])
def test_says_so_when_there_are_no_upcoming_events(calendar, capsys, response):
    # An empty list, or no "items" key at all, prints one friendly line.
    calendar(response)
    list_events.main()
    assert capsys.readouterr().out == "No upcoming events found.\n"
