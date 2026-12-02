"""Tests for calendar_writer.py, the only code that writes to Google Calendar.

A fake Calendar service records every call; nothing reaches Google. Covered: the
event is created with no guests and sendUpdates="none", one event per thread
(Fixture's marker), the permission check, and a scan proving no other web app
file writes to Calendar and nothing anywhere updates, moves or deletes events.
"""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import calendar_writer

APP_DIR = Path(__file__).parent

EVENT = {
    "summary": "Sam / Jordan",
    "start": {"dateTime": "2026-11-12T15:30:00-05:00", "timeZone": "America/New_York"},
    "end": {"dateTime": "2026-11-12T16:00:00-05:00", "timeZone": "America/New_York"},
    "location": "Zoom",
    "description": "Phone: 555-0100",
    "attendees": [{"email": "jordan@example.com", "displayName": "Jordan Lee"}, {"email": "kim@example.com"}],
    "extendedProperties": {"private": {"fixtureThreadId": "thread-1"}},
}


class FakeCalendar:
    """events().list and events().insert, recorded. existing: events already on the calendar."""

    def __init__(self, existing=None):
        self.existing = existing or []
        self.inserted, self.listed = [], []

    def events(self):
        return self

    def list(self, **kwargs):
        self.listed.append(kwargs)
        marker = kwargs["privateExtendedProperty"].split("=", 1)[1]
        items = [e for e in self.existing if calendar_writer.thread_marker(e) == marker]
        return SimpleNamespace(execute=lambda: {"items": items})

    def insert(self, **kwargs):
        self.inserted.append(kwargs)
        return SimpleNamespace(execute=lambda: {"id": "new-event", "htmlLink": "https://calendar.google.com/e"})


@pytest.fixture
def calendar(monkeypatch):
    fake = FakeCalendar()
    monkeypatch.setattr(calendar_writer, "build", lambda *args, **kwargs: fake)
    return fake


def creds(*scopes):
    return SimpleNamespace(scopes=list(scopes))


def test_the_event_is_created_with_no_guests_and_no_notifications(calendar):
    created = calendar_writer.create_event(creds(), EVENT, "thread-1")
    assert created == {"event_id": "new-event", "html_link": "https://calendar.google.com/e"}
    [call] = calendar.inserted
    assert call["calendarId"] == "primary" and call["sendUpdates"] == "none"
    body = call["body"]
    for field in calendar_writer.GUEST_FIELDS:
        assert field not in body  # no one is invited, so no one gets the event
    # Who it's with is in the description, which only the user sees; the marker stays.
    assert body["description"].splitlines() == [
        "Phone: 555-0100", "With: Jordan Lee <jordan@example.com>, kim@example.com",
        "Added by Fixture after you approved it. No one was invited or notified."]
    assert calendar_writer.thread_marker(body) == "thread-1"
    assert body["start"] == EVENT["start"] and body["summary"] == EVENT["summary"]
    assert EVENT["attendees"]  # the tracker's event isn't changed in place


def test_guest_fields_from_anywhere_are_removed():
    event = {**EVENT, "guestsCanInviteOthers": True, "guestsCanModify": True, "conferenceData": {"x": 1},
             "organizer": {"email": "jordan@example.com"}, "creator": {"email": "jordan@example.com"}}
    body = calendar_writer.private_event(event)
    assert not set(calendar_writer.GUEST_FIELDS) & set(body)


def test_a_thread_never_gets_a_second_event(calendar):
    calendar.existing = [{"id": "earlier", "status": "confirmed",
                          "extendedProperties": {"private": {"fixtureThreadId": "thread-1"}}}]
    with pytest.raises(calendar_writer.AlreadyBooked) as raised:
        calendar_writer.create_event(creds(), EVENT, "thread-1")
    assert raised.value.event_id == "earlier"
    assert calendar.inserted == []
    assert calendar.listed[0]["privateExtendedProperty"] == "fixtureThreadId=thread-1"


def test_a_cancelled_event_doesnt_count(calendar):
    calendar.existing = [{"id": "old", "status": "cancelled",
                          "extendedProperties": {"private": {"fixtureThreadId": "thread-1"}}}]
    calendar_writer.create_event(creds(), EVENT, "thread-1")
    assert len(calendar.inserted) == 1


def test_an_event_for_another_thread_is_refused(calendar):
    with pytest.raises(ValueError):
        calendar_writer.create_event(creds(), EVENT, "thread-2")
    no_marker = {k: v for k, v in EVENT.items() if k != "extendedProperties"}
    with pytest.raises(ValueError):
        calendar_writer.create_event(creds(), no_marker, "thread-1")
    assert calendar.inserted == []


def test_booking_needs_the_owned_events_permission():
    assert calendar_writer.EVENTS_SCOPE == "https://www.googleapis.com/auth/calendar.events.owned"
    assert calendar_writer.can_book(creds(calendar_writer.EVENTS_SCOPE))
    assert not calendar_writer.can_book(creds("https://www.googleapis.com/auth/calendar.readonly"))
    assert not calendar_writer.can_book(SimpleNamespace(scopes=None))
    assert not calendar_writer.can_book("fake-credentials")


# --- Nothing else writes to Calendar ------------------------------------------------------------


def app_files():
    """Every Python and JavaScript file of the web app (not its virtual environment or tests)."""
    return [p for p in list(APP_DIR.glob("*.py")) + list(APP_DIR.glob("static/*.js"))
            if not p.name.startswith("test_")]


def test_only_calendar_writer_creates_events_and_nothing_changes_or_deletes_them():
    insert = re.compile(r"events\(\)\s*\.\s*insert\s*\(")
    other_write = re.compile(r"\.\s*(update|patch|delete|move|quickAdd|import_|watch)\s*\(")
    files = app_files()
    assert any(p.name == "calendar_writer.py" for p in files)
    for path in files:
        text = path.read_text()
        if path.name != "calendar_writer.py":
            assert not insert.search(text), f"{path.name} creates calendar events"
            continue
        assert len(insert.findall(text)) == 1
        assert not other_write.search(text), "calendar_writer.py must only create events"
    # Its one insert sends no updates and creates the event without guests.
    text = (APP_DIR / "calendar_writer.py").read_text()
    call = text[text.index("events().insert("):]
    call = call[:call.index(".execute()")]
    assert 'sendUpdates="none"' in call and "body=private_event(event)" in call
