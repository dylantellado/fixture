"""Tests for the pages anyone can open (sign-in, About, the old /search link), the shared top bar,
and api_client.py. The API is never called: each test replaces api_client's functions with fakes.

The old search page is gone: the chat searches the demo mailboxes now (test_chat.py)."""

import json
import os
import socket
from base64 import b64encode

import pytest
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from itsdangerous import TimestampSigner

import api_client
import google_data
import main

client = TestClient(main.app)

USERS = [
    {"user_id": "user_01", "name": "Priya Shah", "indexed_at": "2026-10-20T01:20:48+00:00"},
    {"user_id": "user_02", "name": "Marcus Bell", "indexed_at": "2026-10-20T01:20:48+00:00"},
]


def raise_(error):
    """A fake API function that always fails with this error."""
    def fake(*args, **kwargs):
        raise error
    return fake


@pytest.fixture
def api(monkeypatch):
    """A fake API with two indexed demo mailboxes."""
    monkeypatch.setattr(api_client, "list_users", lambda: USERS)


# --- The old search link ----------------------------------------------------------


def test_old_search_links_open_the_chat():
    response = client.get("/search", follow_redirects=False)
    assert response.status_code == 308 and response.headers["location"] == "/chat"


def test_old_search_links_keep_the_mailbox():
    response = client.get("/search", params={"user_id": "user_02", "q": "x"}, follow_redirects=False)
    assert response.headers["location"] == "/chat?mode=demo&mailbox=user_02"


def test_old_search_links_drop_a_strange_mailbox():
    response = client.get("/search", params={"user_id": "../etc"}, follow_redirects=False)
    assert response.headers["location"] == "/chat"


# --- Sign-in page and top bar ------------------------------------------------------


def test_sign_in_page_links_to_the_demo_chat():
    response = client.get("/")  # not signed in, so this is the sign-in page
    assert "Sign in with Google" in response.text
    assert 'href="/chat"' in response.text
    assert 'href="/search"' not in response.text


def test_privacy_page_needs_no_sign_in_and_is_linked():
    """Google's consent screen links to /privacy, so it must load signed out."""
    response = client.get("/privacy")
    assert response.status_code == 200
    assert "never sends email" in response.text
    assert "Limited Use" in response.text
    assert 'href="/privacy"' in client.get("/").text


def test_sign_in_page_has_a_try_the_demo_button():
    """Visitors without a test account get a button straight to the demo chat."""
    response = client.get("/")
    assert 'class="demo-btn" href="/chat?mode=demo"' in response.text
    assert "Try the demo" in response.text
    assert "No Google account needed" in response.text


def test_dashboard_and_top_bar_when_signed_in(monkeypatch, api):
    """The signed-in dashboard still renders, and the shared top bar shows the
    account on every page. Google is never called: the user's data is faked."""
    email = "test.user@example.com"
    main.store.save(email, Credentials(token="fake"), name="Test User")  # temporary test database
    monkeypatch.setattr(main, "current_credentials", lambda request: "fake-credentials")
    monkeypatch.setattr(google_data, "fetch_events", lambda creds: {"items": [], "calendars": [], "skipped": []})
    monkeypatch.setattr(google_data, "fetch_emails", lambda creds: [])

    # Sign in by sending the same signed session cookie the app would set.
    signed_in = TestClient(main.app)
    session = b64encode(json.dumps({"email": email}).encode())
    signed_in.cookies.set("session", TimestampSigner(os.environ["SESSION_SECRET"]).sign(session).decode())

    response = signed_in.get("/")
    assert "Welcome, Test." in response.text
    assert 'href="/" aria-current="page">Dashboard' in response.text
    assert 'href="/chat"' in response.text and 'href="/search"' not in response.text

    response = signed_in.get("/about")
    assert email in response.text and "Sign out" in response.text


def test_signed_out_top_bar(api):
    response = client.get("/about")
    assert ">Dashboard<" not in response.text  # only for signed-in users
    assert ">Sign in<" in response.text
    assert ">Search<" not in response.text


# --- How it works ------------------------------------------------------------------


def test_about_page_shows_status_and_mailboxes(api, monkeypatch):
    monkeypatch.setattr(api_client, "is_healthy", lambda: True)
    response = client.get("/about")
    assert response.status_code == 200
    assert "How Fixture works" in response.text
    assert "API and database up" in response.text
    assert "Marcus Bell" in response.text and "user_02" in response.text
    assert 'href="/chat?mode=demo&amp;mailbox=user_02"' in response.text  # each mailbox opens the chat
    assert 'href="/about" aria-current="page">How it works' in response.text


def test_health_answers_without_calling_anything(monkeypatch):
    # Kubernetes and the load balancer call /health every few seconds: it must not reach the api.
    monkeypatch.setattr(api_client, "is_healthy", raise_(AssertionError("called the api")))
    monkeypatch.setattr(api_client, "list_users", raise_(AssertionError("called the api")))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_works_signed_out_and_shows_no_user_data():
    response = TestClient(main.app).get("/health")  # a fresh client: no session cookie
    assert response.json() == {"status": "ok"}
    assert "set-cookie" not in response.headers


def test_about_page_when_api_is_down(monkeypatch):
    monkeypatch.setattr(api_client, "is_healthy", lambda: False)
    response = client.get("/about")
    assert response.status_code == 200
    assert "API unreachable" in response.text


def test_about_page_when_database_is_down(monkeypatch):
    monkeypatch.setattr(api_client, "is_healthy", lambda: True)
    monkeypatch.setattr(api_client, "list_users", raise_(api_client.ApiUnavailable("503")))
    response = client.get("/about")
    assert "Database unreachable" in response.text


# --- api_client ------------------------------------------------------------------


def test_unreachable_api_raises_api_unavailable(monkeypatch):
    with socket.socket() as s:  # find a local port with nothing listening
        s.bind(("localhost", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(api_client, "API_URL", f"http://localhost:{port}")
    with pytest.raises(api_client.ApiUnavailable):
        api_client.list_users()
    assert api_client.is_healthy() is False


def test_format_user():
    user = {"user_id": "user_01", "name": "Priya Shah", "indexed_at": "2026-10-20T02:25:39+00:00"}
    assert api_client.format_user(user)["indexed"] == "Tue, Oct 20, 2026 · 2:25 AM UTC"
    assert api_client.format_user({**user, "indexed_at": ""})["indexed"] == ""
    assert api_client.readable_date("not a date") == "not a date"
