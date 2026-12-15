"""Tests for the pages anyone can open (sign-in, About, Privacy, the old /search link) and the shared
top bar. Google is never called: signed-in tests fake the user's data.

The public demo (chat over fictional mailboxes, no sign-in) is gone: the chat is for signed-in
users (test_chat.py)."""

import json
import os
from base64 import b64encode

from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from itsdangerous import TimestampSigner

import google_data
import main

client = TestClient(main.app)


# --- The old search link ----------------------------------------------------------


def test_old_search_links_open_the_chat():
    response = client.get("/search", params={"user_id": "user_02", "q": "x"}, follow_redirects=False)
    assert response.status_code == 308 and response.headers["location"] == "/chat"


# --- Sign-in page and top bar ------------------------------------------------------


def test_sign_in_page_says_what_fixture_does_and_has_no_demo():
    response = client.get("/")  # not signed in, so this is the sign-in page
    assert "Sign in with Google" in response.text
    assert "You send every email yourself." in response.text
    assert "Try the demo" not in response.text and "mode=demo" not in response.text
    assert 'href="/about"' in response.text and 'href="/search"' not in response.text


def test_privacy_page_needs_no_sign_in_and_is_linked():
    """Google's consent screen links to /privacy, so it must load signed out."""
    response = client.get("/privacy")
    assert response.status_code == 200
    assert "never sends email" in response.text
    assert "Limited Use" in response.text
    assert "Delete my data" in response.text
    assert 'href="/privacy"' in client.get("/").text


def test_sign_in_page_says_when_data_was_deleted():
    assert "Everything Fixture stored about you is deleted" in client.get("/?notice=deleted").text
    assert "myaccount.google.com/connections" in client.get("/?notice=deleted_keep_access").text
    assert 'class="notice"' not in client.get("/?notice=unknown").text


def test_dashboard_and_top_bar_when_signed_in(monkeypatch):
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
    assert "Hi, Test." in response.text
    assert 'href="/" aria-current="page">Dashboard' in response.text
    assert 'href="/chat"' in response.text and 'href="/search"' not in response.text
    assert '<a href="/privacy">What it reads and keeps</a>' in response.text

    response = signed_in.get("/about")
    assert email in response.text and "Sign out" in response.text


def test_signed_out_top_bar():
    response = client.get("/about")
    assert ">Dashboard<" not in response.text  # only for signed-in users
    assert ">Sign in<" in response.text
    assert ">Search<" not in response.text


# --- How it works ------------------------------------------------------------------


def test_about_page_explains_the_product_without_the_course_pipeline():
    response = client.get("/about")
    assert response.status_code == 200
    assert "How Fixture works" in response.text
    assert "Draft a checked reply" in response.text and "What Fixture never does" in response.text
    assert "milestone" not in response.text.lower() and "demo" not in response.text.lower()
    assert 'href="/about" aria-current="page">How it works' in response.text


def test_health_answers_without_calling_anything():
    # Kubernetes and the load balancer call /health every few seconds: it must stay trivial.
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_works_signed_out_and_shows_no_user_data():
    response = TestClient(main.app).get("/health")  # a fresh client: no session cookie
    assert response.json() == {"status": "ok"}
    assert "set-cookie" not in response.headers
