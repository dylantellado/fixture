"""Tests for gmail_writer.py, the only code that writes to Gmail, and for the promise that
Fixture never sends email. Gmail is always a fake; every address is made up."""

import base64
import re
from email import message_from_bytes, policy
from pathlib import Path
from types import SimpleNamespace

import httplib2
import pytest
from googleapiclient.errors import HttpError

import auto_drafts
import calendar_writer
import gmail_writer
import main

USER = "sam.rivera@example.com"
APP_DIR = Path(__file__).parent


def http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


def target(**headers):
    """An email to reply to, shaped like google_data.format_thread_message()."""
    reply_headers = {"message_id": "<abc@mail.example.com>", "references": "<first@mail.example.com>",
                     "reply_to": "", "to": USER, "cc": ""}
    reply_headers.update(headers)
    return {"id": "m1", "from": "Jordan Lee <jordan@example.com>", "subject": "Coffee chat?",
            "reply_headers": reply_headers}


# --- Building the reply ---------------------------------------------------------------------


def test_reply_goes_to_the_sender_and_copies_everyone_else_but_the_user():
    to, cc = gmail_writer.reply_recipients(
        target(to=f"Sam <{USER}>, Alex <alex@example.com>", cc="jordan@example.com, Riley <riley@example.com>"), USER)
    assert to == ["Jordan Lee <jordan@example.com>"]
    assert cc == ["Alex <alex@example.com>", "Riley <riley@example.com>"]  # the user and the sender not repeated


def test_reply_to_header_wins_and_the_users_address_is_matched_in_any_case():
    to, cc = gmail_writer.reply_recipients(target(reply_to="Scheduling <sched@example.com>",
                                                  to="SAM.RIVERA@EXAMPLE.COM"), USER)
    assert to == ["Scheduling <sched@example.com>"] and cc == []


@pytest.mark.parametrize("subject, expected", [
    ("Coffee chat?", "Re: Coffee chat?"),
    ("Re: Coffee chat?", "Re: Coffee chat?"),
    ("RE: Coffee chat?", "RE: Coffee chat?"),
    ("", "Re:"),
])
def test_reply_subject(subject, expected):
    assert gmail_writer.reply_subject(subject) == expected


def test_reply_threads_with_in_reply_to_and_references():
    message = gmail_writer.build_reply(target(), USER, "Hi Jordan,\nTuesday at 10 works.\nSam")
    assert message["In-Reply-To"] == "<abc@mail.example.com>"
    assert message["References"] == "<first@mail.example.com> <abc@mail.example.com>"
    assert message["Subject"] == "Re: Coffee chat?" and message["To"] == "Jordan Lee <jordan@example.com>"
    assert message.get_content().strip() == "Hi Jordan,\nTuesday at 10 works.\nSam"


def test_fingerprint_ignores_line_endings_and_trailing_spaces_only():
    base = gmail_writer.fingerprint("Hi Jordan,\nTuesday works.\nSam")
    assert gmail_writer.fingerprint("Hi Jordan,  \r\nTuesday works.\r\nSam\n") == base
    assert gmail_writer.fingerprint("Hi Jordan,\nWednesday works.\nSam") != base


# --- Gmail calls ----------------------------------------------------------------------------


class FakeDrafts:
    """users().drafts() of a fake Gmail: create, get, delete. No send."""

    def __init__(self):
        self.store, self.created, self.deleted = {}, [], []

    def create(self, userId, body):
        self.created.append(body)
        raw = base64.urlsafe_b64decode(body["message"]["raw"])
        text = message_from_bytes(raw, policy=policy.default).get_content()
        draft_id = f"d{len(self.created)}"
        self.store[draft_id] = {"message_id": f"dm{len(self.created)}", "text": text}
        return SimpleNamespace(execute=lambda: {"id": draft_id, "message": {"id": self.store[draft_id]["message_id"]}})

    def get(self, userId, id, format):
        def run():
            if id not in self.store:
                raise http_error(404)
            draft = self.store[id]
            data = base64.urlsafe_b64encode(draft["text"].encode()).decode()
            return {"id": id, "message": {"id": draft["message_id"],
                                          "payload": {"mimeType": "text/plain", "body": {"data": data}}}}
        return SimpleNamespace(execute=run)

    def delete(self, userId, id):
        def run():
            self.deleted.append(id)
            self.store.pop(id)
        return SimpleNamespace(execute=run)


@pytest.fixture
def gmail(monkeypatch):
    drafts = FakeDrafts()
    service = SimpleNamespace(users=lambda: SimpleNamespace(drafts=lambda: drafts))
    monkeypatch.setattr(gmail_writer, "build", lambda *args, **kwargs: service)
    return drafts


TEXT = "Hi Jordan,\n\nWould Tuesday, Nov 10 at 10:00 AM work?\n\nSam"


def test_create_reply_draft_puts_the_reply_in_the_thread(gmail):
    created = gmail_writer.create_reply_draft("creds", "thread-1", target(), USER, TEXT)
    [body] = gmail.created
    assert body["message"]["threadId"] == "thread-1"
    raw = message_from_bytes(base64.urlsafe_b64decode(body["message"]["raw"]), policy=policy.default)
    assert raw["In-Reply-To"] == "<abc@mail.example.com>" and raw["To"] == "Jordan Lee <jordan@example.com>"
    assert created == {"draft_id": "d1", "message_id": "dm1", "fingerprint": gmail_writer.fingerprint(TEXT)}


def test_draft_state_untouched_edited_gone(gmail):
    created = gmail_writer.create_reply_draft("creds", "thread-1", target(), USER, TEXT)
    ids = (created["draft_id"], created["message_id"], created["fingerprint"])
    assert gmail_writer.draft_state("creds", *ids) == "untouched"

    gmail.store["d1"]["text"] = TEXT.replace("Tuesday", "Wednesday")  # the user changed the text
    assert gmail_writer.draft_state("creds", *ids) == "edited"

    gmail.store["d1"] = {"message_id": "dm-new", "text": TEXT}  # Gmail re-saved it under a new message id
    assert gmail_writer.draft_state("creds", *ids) == "edited"

    gmail.store.clear()  # sent or deleted
    assert gmail_writer.draft_state("creds", *ids) == "gone"


def test_draft_state_raises_other_gmail_errors(gmail, monkeypatch):
    monkeypatch.setattr(gmail, "get", lambda **kw: SimpleNamespace(execute=lambda: (_ for _ in ()).throw(
        http_error(500))))
    with pytest.raises(HttpError):
        gmail_writer.draft_state("creds", "d1", "dm1", "fp")


def test_only_untouched_drafts_are_deleted(gmail):
    created = gmail_writer.create_reply_draft("creds", "thread-1", target(), USER, TEXT)
    ids = (created["draft_id"], created["message_id"], created["fingerprint"])
    gmail.store["d1"]["text"] = TEXT + "\nPS: see you there"
    assert gmail_writer.delete_untouched_draft("creds", *ids) is False and gmail.deleted == []
    gmail.store["d1"]["text"] = TEXT
    assert gmail_writer.delete_untouched_draft("creds", *ids) is True and gmail.deleted == ["d1"]


# --- Fixture never sends email and never asks for more than it needs ------------------------


def app_files():
    """Every Python and JavaScript file of the web app (not its virtual environment)."""
    return [p for p in list(APP_DIR.glob("*.py")) + list(APP_DIR.glob("static/*.js"))
            if p.name != Path(__file__).name]


def test_nothing_in_the_web_app_calls_send():
    # Calendar writes have their own scan in test_calendar_writer.py (only that module, insert only).
    send_call = re.compile(r"\.send\s*\(")
    files = app_files()
    assert any(p.name == "gmail_writer.py" for p in files) and any(p.name == "draft.js" for p in files)
    for path in files:
        assert not send_call.search(path.read_text()), f"{path.name} calls a send method"


def test_the_only_write_permissions_are_drafts_and_owned_calendar_events():
    assert set(main.SCOPES) == {
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/calendar.readonly",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",  # drafts; Fixture never sends
        "https://www.googleapis.com/auth/calendar.events.owned",  # approved events only; no guests
    }
    # Both are optional: without them Fixture stays read-only.
    assert auto_drafts.DRAFT_SCOPE not in main.REQUIRED_SCOPES
    assert calendar_writer.EVENTS_SCOPE not in main.REQUIRED_SCOPES
    assert main.OPTIONAL_SCOPES == {auto_drafts.DRAFT_SCOPE, calendar_writer.EVENTS_SCOPE}
