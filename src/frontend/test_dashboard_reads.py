"""The dashboard's Google reads (google_data.fetch_events and fetch_emails), with Google faked.

Both read in parallel now (each calendar and each email in its own thread), so these tests check
what must not change: the order shown, which calendars are skipped, and that errors still surface.
"""

import threading
import time

import httplib2
import pytest
from googleapiclient.errors import HttpError

import google_data


class Call:
    """Stands in for a googleapiclient request: .execute() returns the result or raises."""

    def __init__(self, result):
        self.result = result

    def execute(self):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def http_error(status=500):
    return HttpError(httplib2.Response({"status": status}), b"{}")


class FakeGmail:
    def __init__(self, ids, broken=()):
        self.ids, self.broken = ids, set(broken)
        self.active, self.most_at_once, self.lock = 0, 0, threading.Lock()

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **kwargs):
        return Call({"messages": [{"id": i} for i in self.ids]})

    def get(self, userId, id, **kwargs):
        if id in self.broken:
            return Call(http_error())
        with self.lock:  # count how many reads run at the same time
            self.active += 1
            self.most_at_once = max(self.most_at_once, self.active)
        time.sleep(0.02)
        with self.lock:
            self.active -= 1
        headers = [{"name": "From", "value": f"Sender {id} <{id}@mail.example>"}, {"name": "Subject", "value": id}]
        return Call({"id": id, "threadId": f"t-{id}", "snippet": "", "internalDate": "1764000000000",
                     "labelIds": ["INBOX"], "payload": {"headers": headers}})


class FakeCalendar:
    def __init__(self, calendars, events, broken=()):
        self.calendars, self.events_by_id, self.broken = calendars, events, set(broken)

    def calendarList(self):
        return self

    def events(self):
        return self

    def list(self, calendarId=None, **kwargs):
        if calendarId is None:  # calendarList().list()
            return Call({"items": self.calendars})
        if calendarId in self.broken:
            return Call(http_error(403))
        return Call({"items": self.events_by_id.get(calendarId, [])})


def event(event_id, start):
    return {"id": event_id, "iCalUID": event_id, "summary": event_id,
            "start": {"dateTime": start}, "end": {"dateTime": start}}


@pytest.fixture
def fake_build(monkeypatch):
    services = {}
    monkeypatch.setattr(google_data, "build", lambda name, version, credentials=None: services[name])
    return services


def test_emails_keep_gmails_newest_first_order(fake_build):
    ids = [f"m{i:02d}" for i in range(20)]
    gmail = fake_build["gmail"] = FakeGmail(ids)
    emails = google_data.fetch_emails("creds")
    assert [e["id"] for e in emails] == ids
    assert gmail.most_at_once > 1  # read in parallel, not one after another


def test_emails_are_ordered_by_when_gmail_received_them(fake_build):
    """Gmail's list isn't strictly in time order; the dashboard is."""
    gmail = fake_build["gmail"] = FakeGmail(["late", "early", "middle"])
    received = {"late": "1764000300000", "early": "1764000100000", "middle": "1764000200000"}
    original_get = gmail.get

    def get(userId, id, **kwargs):
        message = original_get(userId, id, **kwargs).result
        return Call({**message, "internalDate": received[id]})

    gmail.get = get
    assert [e["id"] for e in google_data.fetch_emails("creds")] == ["late", "middle", "early"]


def test_an_unreadable_email_still_shows_the_gmail_error(fake_build):
    fake_build["gmail"] = FakeGmail(["m1", "m2"], broken={"m2"})
    with pytest.raises(HttpError):
        google_data.fetch_emails("creds")


def test_events_merge_calendars_in_time_order_and_skip_unreadable_ones(fake_build):
    calendars = [
        {"id": "primary", "primary": True, "selected": True, "timeZone": "America/New_York"},
        {"id": "club", "summary": "Club", "selected": True},
        {"id": "team", "summary": "Team", "selected": True},  # can't be read
        {"id": "busy", "summary": "Busy only", "selected": True, "accessRole": "freeBusyReader"},
        {"id": "hidden", "summary": "Hidden", "selected": False},
    ]
    events = {"primary": [event("lecture", "2030-01-02T10:00:00+00:00")],
              "club": [event("meeting", "2030-01-01T18:00:00+00:00")]}
    fake_build["calendar"] = FakeCalendar(calendars, events, broken={"team"})
    result = google_data.fetch_events("creds")
    assert [e["title"] for e in result["items"]] == ["meeting", "lecture"]
    assert [c["name"] for c in result["calendars"]] == ["Primary", "Club"]
    assert result["skipped"] == ["Team", "Busy only"]
    assert result["timezone"] == "America/New_York"  # the primary calendar's, for the email dates


# conftest.py fakes replied_to for every test; this is the real one, kept at import time.
REAL_REPLIED_TO = google_data.replied_to


class FakeThreads:
    """threads().get(format="minimal"): each thread's messages with their labels and dates."""

    def __init__(self, threads, broken=()):
        self.threads, self.broken = threads, set(broken)

    def users(self):
        return self

    def get(self, userId, id, format):
        assert format == "minimal"  # never the text
        return Call(http_error(404) if id in self.broken else {"messages": self.threads[id]})


def msg(message_id, when, *labels):
    return {"id": message_id, "internalDate": str(when), "labelIds": list(labels)}


def test_replied_to_finds_emails_you_answered_later(fake_build):
    gmail = FakeThreads({
        "t1": [msg("a", 100, "INBOX"), msg("me1", 200, "SENT")],          # you replied after a
        "t2": [msg("b", 100, "INBOX"), msg("d", 300, "DRAFT")],           # only a draft: not a reply
        "t3": [msg("me0", 50, "SENT"), msg("c", 100, "INBOX")],           # you wrote first, then they did
        "t4": [msg("e", 100, "INBOX"), msg("f", 200, "INBOX"), msg("me2", 300, "SENT")],
    }, broken={"t5"})
    fake_build["gmail"] = type("G", (), {"users": lambda self: type("U", (), {"threads": lambda s: gmail})()})()
    asked = [{"id": "a", "thread_id": "t1"}, {"id": "b", "thread_id": "t2"}, {"id": "c", "thread_id": "t3"},
             {"id": "e", "thread_id": "t4"}, {"id": "f", "thread_id": "t4"}, {"id": "g", "thread_id": "t5"}]
    assert REAL_REPLIED_TO("creds", asked) == {"a", "e", "f"}
    assert REAL_REPLIED_TO("creds", []) == set()
