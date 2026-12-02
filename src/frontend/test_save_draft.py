"""Putting a checked reply in Gmail drafts (POST /api/draft-reply/save), as the draft tab does.

Google is faked; nothing here reaches Gmail. The route must put exactly the panel's text into a
draft in the email's thread, never add a second draft to a thread, never reply to an outdated
email, and record the draft so the background check treats it like one of its own.
"""

import json
import os
from base64 import b64encode
from types import SimpleNamespace

import httplib2
import pytest
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError
from itsdangerous import TimestampSigner

import auto_drafts
import google_data
import gmail_writer
import main

USER = "save.user@example.com"
TEXT = "Hi Dana, Thursday at 2:00 PM works for me. Thanks, Sam"


def message(message_id, sender="Dana Lee <dana@school.example>"):
    return {"id": message_id, "from": sender, "to": USER, "cc": "", "subject": "Coffee chat", "date": "",
            "body": "Could we meet this week?", "message_id_header": f"<{message_id}@mail.example>",
            "references": ""}


def http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


@pytest.fixture
def gmail(monkeypatch):
    """A fake thread with one email and no drafts; records drafts created."""
    state = {"messages": [message("m1")], "drafts": [], "created": [], "error": None}

    def fetch(creds, thread_id):
        return state["messages"], state["drafts"]

    def create(creds, thread_id, target, user_email, text):
        if state["error"]:
            raise state["error"]
        state["created"].append({"thread_id": thread_id, "target": target["id"], "user": user_email, "text": text})
        return {"draft_id": f"d{len(state['created'])}", "message_id": "dm1",
                "fingerprint": gmail_writer.fingerprint(text)}

    monkeypatch.setattr(google_data, "fetch_thread_and_drafts", fetch)
    monkeypatch.setattr(gmail_writer, "create_reply_draft", create)
    return state


def browser(monkeypatch, scopes=(auto_drafts.DRAFT_SCOPE,)):
    """A signed-in browser whose login has these scopes (credentials faked)."""
    monkeypatch.setattr(main, "current_credentials", lambda request: SimpleNamespace(scopes=list(scopes)))
    client = TestClient(main.app)
    session = b64encode(json.dumps({"email": USER}).encode())
    client.cookies.set("session", TimestampSigner(os.environ["SESSION_SECRET"]).sign(session).decode())
    return client


def save(client, message_id="m1", text=TEXT):
    return client.post("/api/draft-reply/save", json={"message_id": message_id, "thread_id": "thread1", "text": text})


def test_saves_the_panels_text_as_a_reply_in_the_thread(gmail, monkeypatch):
    response = save(browser(monkeypatch))
    assert response.status_code == 200
    assert response.json()["saved"] is True
    assert "#all/thread1" in response.json()["gmail_url"]
    assert gmail["created"] == [{"thread_id": "thread1", "target": "m1", "user": USER, "text": TEXT}]


def test_a_saved_draft_is_recorded_so_the_background_check_skips_the_email(gmail, monkeypatch):
    gmail["messages"] = [message("m8")]
    save(browser(monkeypatch), message_id="m8")
    row = main.activity.get(USER, "m8")
    assert row["status"] == "drafted" and row["reason_code"] == "saved_by_you"
    assert row["draft_fingerprint"] == gmail_writer.fingerprint(TEXT)
    assert main.activity.claim(USER, "m8", "thread1") is False  # never drafted again


def test_the_users_edited_text_is_what_gets_saved(gmail, monkeypatch):
    gmail["messages"] = [message("m2")]
    save(browser(monkeypatch), message_id="m2", text="My own words instead.")
    assert gmail["created"][0]["text"] == "My own words instead."


def test_never_adds_a_second_draft_to_a_thread(gmail, monkeypatch):
    gmail["messages"], gmail["drafts"] = [message("m3")], ["existing-draft"]
    response = save(browser(monkeypatch), message_id="m3")
    assert response.status_code == 409 and response.json()["code"] == "has_draft"
    assert "#all/thread1" in response.json()["gmail_url"]  # the draft tab opens the existing draft
    assert gmail["created"] == []


def test_refuses_when_a_newer_message_arrived(gmail, monkeypatch):
    gmail["messages"] = [message("m4"), message("m5")]
    response = save(browser(monkeypatch), message_id="m4")
    assert response.status_code == 409 and response.json()["code"] == "newer_message"
    assert gmail["created"] == []


def test_email_no_longer_in_the_thread(gmail, monkeypatch):
    response = save(browser(monkeypatch), message_id="gone1")
    assert response.status_code == 404
    assert gmail["created"] == []


def test_needs_the_gmail_drafts_permission(gmail, monkeypatch):
    response = save(browser(monkeypatch, scopes=()))
    assert response.status_code == 403 and response.json()["code"] == "no_permission"
    assert gmail["created"] == []


def test_gmail_refusing_the_draft_is_a_permission_error(gmail, monkeypatch):
    gmail["messages"], gmail["error"] = [message("m6")], http_error(403)
    response = save(browser(monkeypatch), message_id="m6")
    assert response.status_code == 403 and response.json()["code"] == "no_permission"


def test_other_gmail_errors_are_friendly(gmail, monkeypatch):
    gmail["messages"], gmail["error"] = [message("m7")], http_error(500)
    response = save(browser(monkeypatch), message_id="m7")
    assert response.status_code == 502 and "Traceback" not in response.text


def test_signed_out_users_cant_save(gmail):
    response = save(TestClient(main.app))
    assert response.status_code == 401
    assert gmail["created"] == []


@pytest.mark.parametrize("body", [
    {"message_id": "m1", "thread_id": "thread1", "text": ""},
    {"message_id": "m1", "thread_id": "thread1", "text": "x" * 10_001},
    {"message_id": "../m1", "thread_id": "thread1", "text": TEXT},
])
def test_invalid_input_is_rejected(gmail, monkeypatch, body):
    response = browser(monkeypatch).post("/api/draft-reply/save", json=body)
    assert response.status_code == 422
    assert gmail["created"] == []
