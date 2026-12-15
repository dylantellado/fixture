"""Tests for auto_drafts.py, the background check that stages checked replies in Gmail.

A fake Gmail (threads, inbox, drafts), a fake classifier and a fake drafter stand in
for Google and the other services; every email is made up. gmail_writer.py runs for
real against the fake Gmail drafts, so creating, reading back and deleting drafts is
exercised end to end. Covered: one draft per email (also with checks running at
once), the skip and needs-attention cases, retries, what happens to Fixture's
draft when the user edits, sends or deletes it or a newer message arrives, that
the user's rules go with every request, and that no email text is kept or logged.
"""

import base64
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from types import SimpleNamespace

import httplib2
import pytest
from cryptography.fernet import Fernet
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError

import activity_store
import auto_drafts
import classifier_client
import drafter_client
import gmail_writer
import google_data
import live_labels
from activity_store import ActivityStore
from classification_cache import ClassificationCache
from credential_store import CredentialStore
from user_settings import UserSettings

USER = "sam.rivera@example.com"
JORDAN = "Jordan Lee <jordan@example.com>"
DRAFT_TEXT = "Hi Jordan,\n\nWould Tuesday, Nov 10, 10:00-10:30 AM work for you?\n\nBest,\nSam"


def http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


def drafted(text=DRAFT_TEXT, version="2.0"):
    return {"status": "drafted", "draft_text": text, "action": "offer_times",
            "offered_times": [{"start": "2026-11-10T10:00:00-05:00", "end": "2026-11-10T10:30:00-05:00",
                               "label": "Tue, Nov 10, 10:00-10:30 AM EST"}],
            "checks": [{"name": "offered_times_allowed", "passed": True, "detail": "ok"}],
            "warnings": [], "rules_version": version, "move_suggestions": []}


class World:
    """A fake Gmail account, classifier and drafter for USER."""

    def __init__(self, since: datetime):
        self.since = since
        self.threads: dict[str, list[dict]] = {}
        self.drafts: dict[str, dict] = {}  # draft id -> {"thread_id", "message_id", "text"}
        self.labels: dict[str, dict] = {}
        self.payloads: list[dict] = []
        self.respond = lambda payload: drafted()
        self.classifier_down = False
        self.create_error: Exception | None = None
        self._n = 0

    def _next(self, prefix):
        self._n += 1
        return f"{prefix}{self._n}"

    # --- Changing the mailbox ------------------------------------------------------------

    def receive(self, thread_id, message_id, sender=JORDAN, minutes=1, sent=False, body="Could we meet next week?",
                subject="Coffee chat?", needs_response=True, label="new_request"):
        """A message arrives `minutes` after auto-drafting was turned on (negative: before)."""
        when = self.since + timedelta(minutes=minutes)
        name, address = (sender.split(" <")[0], sender.split("<")[1].rstrip(">")) if "<" in sender else ("", sender)
        self.threads.setdefault(thread_id, []).append({
            "id": message_id, "from": sender, "sender_name": name, "address": address.lower(), "to": USER,
            "date": when.strftime("%a, %d %b %Y %H:%M:%S +0000"), "subject": subject, "body": body, "sent": sent,
            "received_ms": int(when.timestamp() * 1000),
            "reply_headers": {"message_id": f"<{message_id}@mail.example.com>", "references": "", "reply_to": "",
                              "to": USER, "cc": ""},
        })
        self.labels[message_id] = {"label": label, "needs_response": needs_response, "reason": "r", "model": "m",
                                   "rules_version": "1.5"}

    def user_replies(self, thread_id, minutes=5):
        self.receive(thread_id, self._next("sent"), sender=f"Sam Rivera <{USER}>", minutes=minutes, sent=True,
                     needs_response=False, label="none")

    def user_edits(self, draft_id, text="Hi Jordan, Thursday is better for me. Sam"):
        """Gmail gives an edited draft a new message id."""
        self.drafts[draft_id].update(text=text, message_id=self._next("dm"))

    def user_drafts(self, thread_id):
        draft_id = self._next("userdraft")
        self.drafts[draft_id] = {"thread_id": thread_id, "message_id": self._next("dm"), "text": "my own draft"}

    def fixture_drafts(self):
        return [d for d in self.drafts.values() if d.get("by_fixture")]

    # --- Fakes of google_data, gmail_writer's Gmail client, the classifier and the drafter ---

    def fetch_thread_and_drafts(self, creds, thread_id):
        if thread_id not in self.threads:
            raise http_error(404)
        drafts = [d["message_id"] for d in self.drafts.values() if d["thread_id"] == thread_id]
        return [dict(m) for m in self.threads[thread_id]], drafts

    def fetch_inbox_since(self, creds, after, limit=50):
        inbox = [(m["received_ms"], m["id"], t) for t, ms in self.threads.items() for m in ms if not m["sent"]]
        return [{"id": i, "thread_id": t} for _, i, t in sorted(inbox, reverse=True)][:limit]

    def gmail_service(self, *args, **kwargs):
        world = self

        class Drafts:
            def create(self, userId, body):
                if world.create_error:
                    raise world.create_error
                raw = message_from_bytes(base64.urlsafe_b64decode(body["message"]["raw"]), policy=policy.default)
                draft_id, message_id = world._next("d"), world._next("dm")
                world.drafts[draft_id] = {"thread_id": body["message"]["threadId"], "message_id": message_id,
                                          "text": raw.get_content(), "to": raw["To"], "by_fixture": True}
                return SimpleNamespace(execute=lambda: {"id": draft_id, "message": {"id": message_id}})

            def get(self, userId, id, format):
                def run():
                    if id not in world.drafts:
                        raise http_error(404)
                    d = world.drafts[id]
                    data = base64.urlsafe_b64encode(d["text"].encode()).decode()
                    return {"id": id, "message": {"id": d["message_id"],
                                                  "payload": {"mimeType": "text/plain", "body": {"data": data}}}}
                return SimpleNamespace(execute=run)

            def delete(self, userId, id):
                return SimpleNamespace(execute=lambda: world.drafts.pop(id))

        return SimpleNamespace(users=lambda: SimpleNamespace(drafts=lambda: Drafts()))

    def classify_one(self, creds, message_id, thread_id, cache, email):
        if self.classifier_down:
            raise RuntimeError("classifier down")
        return self.labels[message_id]

    def draft(self, payload):
        self.payloads.append(payload)
        return self.respond(payload)


@pytest.fixture
def stores(tmp_path):
    db = tmp_path / "fixture.db"
    return auto_drafts.Stores(credentials=CredentialStore(db, Fernet.generate_key()), settings=UserSettings(db),
                              activity=ActivityStore(db), labels=ClassificationCache(db))


def login(scopes=(auto_drafts.DRAFT_SCOPE,), expired=False):
    return Credentials(token="fake-token", refresh_token="fake-refresh", client_id="c", client_secret="s",
                       token_uri="https://oauth2.googleapis.com/token", scopes=list(scopes),
                       # naive UTC, as google-auth keeps it; a stored login without one counts as expired
                       expiry=datetime(2000, 1, 1) if expired else datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1))


@pytest.fixture
def world(stores, monkeypatch):
    """USER signed in with the Gmail draft permission, auto-drafting on, an empty mailbox."""
    stores.credentials.save(USER, login(), name="Sam Rivera")
    stores.settings.signed_in(USER, gmail_granted=True)
    w = World(datetime.fromisoformat(stores.settings.auto_draft(USER)["since"]))
    monkeypatch.setattr(google_data, "fetch_thread_and_drafts", w.fetch_thread_and_drafts)
    monkeypatch.setattr(google_data, "fetch_inbox_since", w.fetch_inbox_since)
    monkeypatch.setattr(google_data, "fetch_calendar_context", lambda creds, days: {
        "busy": [], "events": [], "busy_from": "", "busy_until": "2026-11-23T15:00:00+00:00",
        "timezone": "America/New_York", "calendars": 1, "unreadable": []})
    monkeypatch.setattr(google_data, "fetch_past_messages", lambda *args: [])
    monkeypatch.setattr(gmail_writer, "build", w.gmail_service)
    monkeypatch.setattr(classifier_client, "health", lambda: {"status": "ok", "model": "m", "rules_version": "1.5"})
    monkeypatch.setattr(live_labels, "classify_one", w.classify_one)
    monkeypatch.setattr(drafter_client, "draft", w.draft)
    return w


def check(stores):
    return auto_drafts.check_user(stores, USER)


def row(stores, message_id):
    return stores.activity.get(USER, message_id)


# --- One checked draft per email, never two ---------------------------------------------------


def test_an_email_that_needs_a_reply_gets_one_draft_in_its_thread(stores, world):
    world.receive("t1", "m1")
    assert check(stores) == {"drafted": 1}
    [draft] = world.drafts.values()
    assert draft["thread_id"] == "t1" and draft["text"].strip() == DRAFT_TEXT and draft["to"] == JORDAN
    saved = row(stores, "m1")
    assert saved["status"] == "drafted" and saved["rules_version"] == "2.0"
    assert saved["draft_fingerprint"] == gmail_writer.fingerprint(DRAFT_TEXT)
    [payload] = world.payloads
    assert payload["message_id"] == "m1" and payload["classification"]["needs_response"] is True
    assert "rules" not in payload  # no saved rules: the drafter's defaults
    assert stores.settings.auto_draft(USER)["last_check_at"]


def test_checking_again_never_drafts_the_same_email_twice(stores, world):
    world.receive("t1", "m1")
    check(stores)
    assert check(stores) == {} and check(stores) == {}
    assert len(world.drafts) == 1 and len(world.payloads) == 1


def test_checks_running_at_once_draft_once(stores, world):
    world.receive("t1", "m1")
    world.respond = lambda payload: (time.sleep(0.2), drafted())[1]
    since = world.since
    creds = stores.credentials.load(USER)
    start = threading.Barrier(4)

    def run():
        start.wait()
        auto_drafts.handle_new(stores, creds, USER, since)  # past the per-user lock: the database claim decides

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(world.drafts) == 1 and len(world.payloads) == 1


def test_a_check_already_running_for_the_user_is_not_doubled(stores, world):
    world.receive("t1", "m1")
    world.respond = lambda payload: (time.sleep(0.3), drafted())[1]
    results = []
    threads = [threading.Thread(target=lambda: results.append(check(stores))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results, key=str) == [None, None, {"drafted": 1}] and len(world.drafts) == 1


def test_the_users_saved_rules_go_with_every_request(stores, world):
    rules = {"buffer_minutes": 0, "event_tiers": {"fixed": ["practice"], "protected": [], "flexible": ["gym"],
                                                  "default": "protected"}}
    stores.settings.save_rules(USER, rules, "2.0+0badf00d")
    world.respond = lambda payload: drafted(version="2.0+0badf00d")
    world.receive("t1", "m1")
    check(stores)
    assert world.payloads[0]["rules"] == rules
    assert row(stores, "m1")["rules_version"] == "2.0+0badf00d"  # which rules the draft followed


def test_at_most_max_drafts_per_check(stores, world, monkeypatch):
    monkeypatch.setattr(auto_drafts, "MAX_DRAFTS_PER_CHECK", 2)
    for i in range(3):
        world.receive(f"t{i}", f"m{i}", minutes=i + 1)
    assert check(stores) == {"drafted": 2}
    assert check(stores) == {"drafted": 1}  # the rest on the next check, oldest first
    assert len(world.drafts) == 3


# --- Skipped: no draft needed ----------------------------------------------------------------


def test_emails_that_need_no_draft_are_skipped_with_a_reason(stores, world):
    world.receive("t1", "early", minutes=-5)  # before auto-drafting was on
    world.receive("t2", "fyi", needs_response=False, label="none")
    world.receive("t3", "older", minutes=1)
    world.receive("t3", "newer", minutes=2)  # same thread: only the newest gets a reply
    world.receive("t4", "mine", sender=f"Sam <{USER}>")  # the user's own email in the inbox
    assert check(stores) == {"skipped": 4, "drafted": 1}
    reasons = {m: row(stores, m)["reason_code"] for m in ("early", "fyi", "older", "mine")}
    assert reasons == {"early": "before_on", "fyi": "no_reply_needed", "older": "newer_message", "mine": "own_email"}
    assert row(stores, "fyi")["reason"] == "No reply needed (labeled not scheduling)."
    assert [d["thread_id"] for d in world.drafts.values()] == ["t3"]
    assert [p["message_id"] for p in world.payloads] == ["newer"]  # the drafter is called only when needed


def test_an_email_gone_from_gmail_is_skipped(stores, world, monkeypatch):
    world.receive("t1", "m1")
    monkeypatch.setattr(google_data, "fetch_thread_and_drafts", lambda creds, t: (_ for _ in ()).throw(
        http_error(404)))
    check(stores)
    assert row(stores, "m1")["status"] == "skipped" and world.drafts == {}


# --- Needs your attention: nothing in Gmail ---------------------------------------------------


def test_no_free_time_puts_nothing_in_gmail(stores, world):
    world.respond = lambda payload: {
        "status": "no_free_time", "draft_text": "", "rules_version": "2.0", "checks": [],
        "warnings": ["No free 30-minute time in the next 14 days fits your rules (8:00 AM-8:00 PM every day)."],
        "move_suggestions": [{"tier": "flexible", "title": "Gym", "start": "s", "end": "e", "label": "l",
                              "needs_approval": False, "opens": []}]}
    world.receive("t1", "m1")
    assert check(stores) == {"needs_attention": 1}
    saved = row(stores, "m1")
    assert saved["reason_code"] == "no_free_time" and saved["reason"].startswith("No free 30-minute time")
    assert "events you could move" in saved["reason"]
    assert world.drafts == {}


def test_a_draft_that_failed_its_checks_never_reaches_gmail(stores, world):
    world.respond = lambda payload: {
        "status": "error", "error_type": "checks_failed", "error": "x", "draft_text": "UNCHECKED", "rules_version": "2.0",
        "checks": [{"name": "offered_times_allowed", "passed": False, "detail": "busy"},
                   {"name": "answer_well_formed", "passed": True, "detail": "ok"}], "warnings": []}
    world.receive("t1", "m1")
    check(stores)
    saved = row(stores, "m1")
    assert saved["status"] == "needs_attention" and "offered_times_allowed" in saved["reason"]
    assert world.drafts == {}


def test_drafted_without_text_is_not_put_in_gmail(stores, world):
    world.respond = lambda payload: drafted(text="  ")
    world.receive("t1", "m1")
    check(stores)
    assert row(stores, "m1")["reason_code"] == "draft_error" and world.drafts == {}


def test_a_thread_that_already_has_a_draft_never_gets_a_second(stores, world):
    world.receive("t1", "m1")
    world.user_drafts("t1")
    check(stores)
    assert row(stores, "m1")["reason_code"] == "has_draft" and world.payloads == []
    assert len(world.drafts) == 1 and world.fixture_drafts() == []


def test_a_draft_the_user_starts_while_fixture_drafts_wins(stores, world):
    def user_starts_a_draft(payload):
        world.user_drafts("t1")
        return drafted()

    world.respond = user_starts_a_draft
    world.receive("t1", "m1")
    check(stores)
    assert row(stores, "m1")["reason_code"] == "has_draft" and world.fixture_drafts() == []


def test_a_message_arriving_while_fixture_drafts_is_handled_next(stores, world):
    def jordan_writes_again(payload):
        world.receive("t1", "m2", minutes=2, body="Actually, mornings only.")
        return drafted()

    world.respond = jordan_writes_again
    world.receive("t1", "m1")
    check(stores)
    assert row(stores, "m1")["reason_code"] == "newer_message" and world.drafts == {}
    world.respond = lambda payload: drafted()
    check(stores)
    assert row(stores, "m2")["status"] == "drafted" and len(world.drafts) == 1


def test_no_permission_from_gmail_needs_attention(stores, world):
    world.create_error = http_error(403)
    world.receive("t1", "m1")
    check(stores)
    assert row(stores, "m1")["reason_code"] == "no_permission"


# --- Retries --------------------------------------------------------------------------------


def test_a_drafter_that_is_down_is_retried_then_needs_attention(stores, world):
    def down(payload):
        world.payloads.append(payload)
        raise drafter_client.DrafterUnavailable("ConnectError")

    world.respond = down
    world.receive("t1", "m1")
    for attempt in range(1, activity_store.MAX_ATTEMPTS):
        assert check(stores) == {"retry": 1}
    assert check(stores) == {"needs_attention": 1}
    assert check(stores) == {}  # never tried again
    assert row(stores, "m1")["reason_code"] == "drafter_down" and world.drafts == {}
    assert len(world.payloads) == activity_store.MAX_ATTEMPTS * 2  # world.draft also records each call


def test_a_classifier_that_is_down_is_retried_and_then_drafts(stores, world):
    world.classifier_down = True
    world.receive("t1", "m1")
    assert check(stores) == {"retry": 1}
    world.classifier_down = False
    assert check(stores) == {"drafted": 1}
    assert row(stores, "m1")["attempts"] == 2


def test_an_email_the_classifier_never_labels_is_left_alone_if_it_isnt_about_scheduling(stores, world):
    """A long receipt can time Gemini out every time; it mustn't end up in "Needs you"."""
    world.classifier_down = True
    world.receive("t1", "receipt", subject="Your Monday evening trip with Uber",
                  body="Thanks for riding, Sam. Total $23.45. " + "x" * 700 + " Schedule a ride ahead of time.")
    for attempt in range(1, activity_store.MAX_ATTEMPTS):
        assert check(stores) == {"retry": 1}
    assert check(stores) == {"skipped": 1}  # the last try: no scheduling words up front
    assert row(stores, "receipt")["reason_code"] == "unlabeled_not_scheduling"
    assert world.drafts == {} and world.payloads == []


def test_an_unlabeled_email_that_mentions_scheduling_still_asks_the_user(stores, world):
    world.classifier_down = True
    world.receive("t1", "m1", subject="Quick question", body="Are you available for a call on Friday?")
    for attempt in range(1, activity_store.MAX_ATTEMPTS):
        assert check(stores) == {"retry": 1}
    assert check(stores) == {"needs_attention": 1}
    assert row(stores, "m1")["reason_code"] == "classifier_down"


def test_gemini_unavailable_is_retried(stores, world):
    world.respond = lambda payload: {"status": "error", "error_type": "gemini_unavailable", "rules_version": "2.0",
                                     "checks": [], "warnings": []}
    world.receive("t1", "m1")
    assert check(stores) == {"retry": 1} and world.drafts == {}


def test_an_unexpected_error_never_leaves_the_email_stuck(stores, world, monkeypatch):
    monkeypatch.setattr(auto_drafts, "handle_email", lambda *args: 1 / 0)
    world.receive("t1", "m1")
    assert check(stores) == {"retry": 1}
    assert row(stores, "m1")["reason_code"] == "unexpected_error"


# --- What happens to Fixture's draft afterwards -----------------------------------------------


def drafted_once(stores, world):
    world.receive("t1", "m1")
    check(stores)
    [draft_id] = world.drafts
    return draft_id


def test_an_untouched_draft_waits(stores, world):
    draft_id = drafted_once(stores, world)
    check(stores)
    assert row(stores, "m1")["status"] == "drafted" and draft_id in world.drafts


def test_a_newer_message_replaces_fixtures_untouched_draft(stores, world):
    old = drafted_once(stores, world)
    world.receive("t1", "m2", minutes=10, body="Actually, could we do Thursday instead?")
    assert check(stores) == {"drafted": 1}
    assert old not in world.drafts  # the outdated draft is deleted...
    assert row(stores, "m1")["status"] == "replaced" and row(stores, "m1")["reason_code"] == "newer_message"
    [new] = world.drafts.values()  # ...and the newer message gets its own, so one draft per thread
    assert new["thread_id"] == "t1" and row(stores, "m2")["status"] == "drafted"


def test_a_draft_the_user_edited_is_never_touched(stores, world):
    draft_id = drafted_once(stores, world)
    world.user_edits(draft_id)
    world.receive("t1", "m2", minutes=10)
    check(stores)
    assert world.drafts[draft_id]["text"] == "Hi Jordan, Thursday is better for me. Sam"  # kept as the user left it
    assert row(stores, "m1")["status"] == "edited"
    assert row(stores, "m2")["reason_code"] == "has_draft" and len(world.drafts) == 1  # no second draft
    check(stores)
    assert draft_id in world.drafts


def test_a_sent_draft_is_recorded_as_sent(stores, world):
    draft_id = drafted_once(stores, world)
    world.drafts.pop(draft_id)  # the user sent it: the draft becomes a sent message
    world.user_replies("t1")
    assert check(stores) == {}  # the user's own sent reply isn't handled
    assert row(stores, "m1")["status"] == "sent"


def test_a_deleted_draft_is_recorded_as_discarded(stores, world):
    draft_id = drafted_once(stores, world)
    world.drafts.pop(draft_id)
    check(stores)
    assert row(stores, "m1")["status"] == "discarded"


def test_replying_without_the_draft_removes_it(stores, world):
    draft_id = drafted_once(stores, world)
    world.user_replies("t1")  # the user wrote their own reply instead
    check(stores)
    assert draft_id not in world.drafts and row(stores, "m1")["reason_code"] == "you_replied"


def test_a_needs_attention_email_the_user_answered_is_resolved(stores, world):
    world.respond = lambda payload: {"status": "no_free_time", "rules_version": "2.0", "warnings": [],
                                     "checks": [], "move_suggestions": []}
    world.receive("t1", "m1")
    check(stores)
    world.user_replies("t1")
    check(stores)
    assert row(stores, "m1")["status"] == "resolved"


# --- Who gets checked -------------------------------------------------------------------------


def test_nothing_happens_when_auto_drafting_is_paused(stores, world):
    world.receive("t1", "m1")
    stores.settings.set_enabled(USER, False)
    assert check(stores) is None and world.payloads == [] and row(stores, "m1") is None


def test_nothing_happens_without_the_gmail_draft_permission(stores, world):
    stores.credentials.save(USER, login(scopes=["https://www.googleapis.com/auth/gmail.readonly"]))
    world.receive("t1", "m1")
    assert check(stores) is None and world.payloads == []


def test_an_expired_login_stops_auto_drafting(stores, world, monkeypatch):
    stores.credentials.save(USER, login(expired=True))

    def refresh(self, request):
        raise RefreshError("invalid_grant")

    monkeypatch.setattr(Credentials, "refresh", refresh)
    world.receive("t1", "m1")
    assert check(stores) is None
    assert stores.credentials.load(USER) is None and stores.settings.auto_draft(USER)["active"] is False


def test_check_all_covers_every_signed_in_user_and_survives_failures(stores, world, monkeypatch):
    stores.credentials.save("other@example.com", login())
    stores.credentials.save("new@example.com", login())  # signed in, but hasn't finished first-run setup
    for email in (USER, "other@example.com"):
        stores.settings.finish_setup(email)
    seen = []

    def fake_check(stores_, email):
        seen.append(email)
        if email == USER:
            raise RuntimeError("boom")

    monkeypatch.setattr(auto_drafts, "check_user", fake_check)
    auto_drafts.check_all(stores)
    assert seen == ["other@example.com", USER]  # nothing runs for new@ until they finish setup


def test_the_watcher_runs_checks_in_the_background(stores, monkeypatch):
    ran = threading.Event()
    monkeypatch.setattr(auto_drafts, "FIRST_CHECK_SECONDS", 0)
    monkeypatch.setattr(auto_drafts, "check_all", lambda s: ran.set())
    watcher = auto_drafts.Watcher(stores, interval=3600)
    watcher.start()
    try:
        assert ran.wait(2)
    finally:
        watcher.stop()


# --- Privacy ----------------------------------------------------------------------------------


def test_no_email_text_or_address_is_kept_or_logged(stores, world, caplog, tmp_path):
    marker = "SECRET-" + uuid.uuid4().hex
    world.respond = lambda payload: drafted(text=f"Hi {marker}, Tuesday at 10 works.")
    world.receive("t1", "m1", sender=f"{marker} <{marker.lower()}@example.com>", subject=marker, body=marker)
    world.receive("t2", "m2", needs_response=False, label="none", body=marker)
    with caplog.at_level(logging.DEBUG):
        check(stores)
    assert row(stores, "m1")["status"] == "drafted"
    assert "auto-draft account=" in caplog.text
    for secret in (marker, marker.lower(), USER):
        assert secret not in caplog.text
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        for table in ("auto_drafts", "auto_draft", "user_rules"):
            rows = str(db.execute(f"SELECT * FROM {table}").fetchall())
            assert marker not in rows and marker.lower() not in rows and USER not in rows
