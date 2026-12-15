"""Fixture's background check: stage a checked reply in Gmail for each new email that needs one.

While the web app runs, Watcher checks every signed-in user whose auto-drafting
is on (user_settings.py), every AUTO_DRAFT_INTERVAL_SECONDS (default 180). For
each user, check_user():

  1. Work interrupted mid-way (a row stuck in "working") becomes needs-attention.
  2. Follows up Fixture's drafts waiting in Gmail:
       gone from Gmail     -> "sent" if the user replied in the thread, else "discarded"
       edited by the user  -> "edited": Fixture never touches it again
       untouched, but a newer message arrived in the thread (from anyone)
                           -> Fixture deletes its outdated draft ("replaced"); the newer
                              message is handled below like any new email (a fresh draft
                              if it needs a reply, nothing if it's the user's own reply)
     and marks needs-attention emails the user has since replied to "resolved".
  3. Handles inbox email that arrived since auto-drafting was turned on, oldest
     first, at most MAX_DRAFTS_PER_CHECK drafter calls per check. Each email is
     claimed in activity_store first, so it is handled once, ever:
       - the user's own email, an older message of a thread with newer ones, or
         an email the classifier says needs no reply           -> skipped
       - the thread already has a draft (the user's or Fixture's)
                                                               -> needs attention: Fixture
                                                                  never adds a second draft
       - otherwise the drafter, with the user's saved rules:
           drafted       -> a Gmail draft replying in the thread (reply-all, never sent)
           no_free_time  -> needs attention, with the drafter's reason; nothing in Gmail
           checks failed -> needs attention; nothing in Gmail
       - the classifier, the drafter, Gemini or Gmail down     -> retried on the next
                                                                  check, 3 tries in all
       - the classifier still failing on the last try, and the email has no scheduling
         words (subject and first lines)                       -> skipped, so a receipt that
                                                                  times Gemini out isn't
                                                                  put in front of the user

Nothing runs for a user until they finished first-run setup (/setup, user_settings.py): Fixture
never drafts under rules the user hasn't seen.

After each user's check, track_user() follows their scheduling threads with the
tracker (thread_tracking.py): it saves each thread's stage for the dashboard and
never writes to Google. A meeting is added to the calendar only from the
dashboard, after the user approves it.

Fixture never sends email: gmail_writer.py only creates, reads and deletes its
own untouched drafts. Every draft it creates passed the drafter's checks.
Logs hold an account hash prefix, Gmail ids, statuses and reason codes; never
email text, subjects, addresses or drafts.
"""

import logging
import os
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleRequest
from googleapiclient.errors import HttpError

import classifier_client
import draft_inputs
import drafter_client
import gmail_writer
import google_data
import live_labels
import thread_tracking
from activity_store import MAX_ATTEMPTS, ActivityStore
from labels import LABELS
from classification_cache import ClassificationCache, account_key
from credential_store import CredentialStore
from tracking_store import TrackingStore
from user_settings import UserSettings

log = logging.getLogger("fixture.autodraft")

# The one write permission Fixture asks for: create, read and delete drafts. (It would also allow
# sending, as Google has no drafts-only permission; Fixture never calls send. See gmail_writer.py.)
DRAFT_SCOPE = "https://www.googleapis.com/auth/gmail.compose"

INTERVAL_SECONDS = max(30, int(os.environ.get("AUTO_DRAFT_INTERVAL_SECONDS", "180")))
FIRST_CHECK_SECONDS = 15  # after the app starts, so the other services are up
MAX_DRAFTS_PER_CHECK = 10  # drafter calls per user per check (each is a Gemini call)
MAX_NEW_PER_CHECK = 50  # inbox emails looked at per user per check
MAX_LOOKBACK = timedelta(days=7)  # never older email, even if auto-drafting has been on longer
MAX_FOLLOW_UPS = 20  # needs-attention emails checked for a reply per check

ACTIONS = {
    "offer_times": "Offers {n} time{s} from your calendar.",
    "accept_time": "Accepts a time they proposed.",
    "confirm_meeting": "Confirms a meeting on your calendar.",
    "answer_question": "Answers their question.",
    "ask_question": "Asks them to confirm the details.",
}


@dataclass
class Stores:
    """Everything the check reads and writes, all in data/fixture.db. Tests pass their own."""

    credentials: CredentialStore
    settings: UserSettings
    activity: ActivityStore
    labels: ClassificationCache
    tracking: TrackingStore | None = None  # None: no thread tracking (the auto-draft tests run without it)


def can_draft(creds) -> bool:
    """True if this login includes the Gmail draft permission (logins are saved with their granted scopes)."""
    return DRAFT_SCOPE in (getattr(creds, "scopes", None) or [])


def account_tag(email: str) -> str:
    """For logs: the first 8 characters of the account hash, never the address."""
    return account_key(email)[:8]


def load_credentials(stores: Stores, email: str):
    """The user's Google login, refreshed if needed, or None.

    A login that expired or was revoked is deleted, as the web app does, and
    auto-drafting stops until the user signs in again.
    """
    creds = stores.credentials.load(email)
    if creds is None:
        return None
    if not creds.valid and creds.refresh_token:
        try:
            creds.refresh(GoogleRequest())
        except RefreshError:
            stores.credentials.delete(email)
            stores.settings.signed_out(email)
            log.info("auto-draft login expired account=%s", account_tag(email))
            return None
        stores.credentials.save(email, creds)
    return creds if creds.valid else None


_user_locks: dict[str, threading.Lock] = {}
_user_locks_guard = threading.Lock()


def _lock_for(email: str) -> threading.Lock:
    with _user_locks_guard:
        return _user_locks.setdefault(email.lower(), threading.Lock())


def check_all(stores: Stores) -> None:
    """One check for every signed-in user who finished setup: auto-drafts, then thread tracking.
    One failure never stops the rest."""
    for email in stores.credentials.emails():
        run_checks(stores, email)


def run_checks(stores: Stores, email: str) -> None:
    """Auto-drafts, then thread tracking, for one user; nothing until they finished first-run setup."""
    if not stores.settings.setup_done(email):
        return
    for job, name in ((check_user, "auto-draft"), (track_user, "tracking")):
        try:
            job(stores, email)
        except Exception as error:  # the type only: messages could carry details
            log.warning("%s check failed account=%s error=%s", name, account_tag(email), type(error).__name__)


def track_user(stores: Stores, email: str) -> dict | None:
    """Follow this user's scheduling threads (thread_tracking.py). Never writes to Google.

    Runs for every signed-in user, with or without the Gmail draft permission. Returns
    {"tracked", "failed"}, or None if tracking is off, there's no valid login, or a
    check for this user is already running.
    """
    if stores.tracking is None:
        return None
    lock = _lock_for(email)
    if not lock.acquire(blocking=False):
        return None
    try:
        creds = load_credentials(stores, email)
        if creds is None:
            return None
        return thread_tracking.track_threads(stores, creds, email)
    finally:
        lock.release()


def check_user(stores: Stores, email: str) -> dict | None:
    """Follow up waiting drafts and handle new email for one user. Returns {status: count}, or
    None if auto-drafting isn't active for them (or a check for them is already running)."""
    lock = _lock_for(email)
    if not lock.acquire(blocking=False):
        return None
    try:
        state = stores.settings.auto_draft(email)
        if not state["active"]:
            return None
        creds = load_credentials(stores, email)
        if creds is None or not can_draft(creds):
            return None
        started = time.perf_counter()
        stores.activity.interrupted(email)
        follow_up(stores, creds, email)
        counts = handle_new(stores, creds, email, datetime.fromisoformat(state["since"]))
        stores.settings.checked(email)
        log.info("auto-draft check account=%s counts=%s ms=%d", account_tag(email), counts,
                 (time.perf_counter() - started) * 1000)
        return counts
    finally:
        lock.release()


def newer_messages(messages: list[dict], message_id: str) -> list[dict]:
    """The messages after message_id in the thread (none if it isn't there)."""
    ids = [m["id"] for m in messages]
    return messages[ids.index(message_id) + 1:] if message_id in ids else []


def _record(stores: Stores, email: str, message_id: str, status: str, code: str, reason: str, **fields) -> str:
    stores.activity.finish(email, message_id, status, code, reason, **fields)
    log.info("auto-draft account=%s message_id=%s status=%s reason=%s", account_tag(email), message_id, status, code)
    return status


# --- 2. Follow-ups ---------------------------------------------------------------------------


def follow_up(stores: Stores, creds, email: str) -> None:
    for row in stores.activity.with_status(email, ("drafted",)):
        try:
            follow_up_draft(stores, creds, email, row)
        except HttpError as error:
            log.warning("auto-draft follow-up failed account=%s message_id=%s google_status=%s",
                        account_tag(email), row["message_id"], error.resp.status)
    for row in stores.activity.with_status(email, ("needs_attention",), MAX_FOLLOW_UPS):
        try:
            messages, _ = google_data.fetch_thread_and_drafts(creds, row["thread_id"])
        except HttpError:
            continue
        if any(m["sent"] for m in newer_messages(messages, row["message_id"])):
            _record(stores, email, row["message_id"], "resolved", "you_replied", "You replied in this thread.")


def follow_up_draft(stores: Stores, creds, email: str, row: dict) -> str:
    """What happened to one of Fixture's drafts since the last check. Returns the status recorded or kept."""
    message_id = row["message_id"]
    try:
        messages, _ = google_data.fetch_thread_and_drafts(creds, row["thread_id"])
    except HttpError as error:
        if error.resp.status == 404:
            return _record(stores, email, message_id, "discarded", "thread_gone", "The thread is no longer in Gmail.")
        raise
    newer = newer_messages(messages, message_id)
    replied = any(m["sent"] for m in newer)
    draft = (row["gmail_draft_id"], row["draft_message_id"], row["draft_fingerprint"])
    state = gmail_writer.draft_state(creds, *draft)
    if state == "gone":
        if replied:
            return _record(stores, email, message_id, "sent", "you_replied",
                           "Fixture's draft is gone and you replied in this thread.")
        return _record(stores, email, message_id, "discarded", "draft_gone",
                       "You deleted Fixture's draft without replying.")
    if state == "edited":
        return _record(stores, email, message_id, "edited", "edited",
                       "You edited Fixture's draft, so Fixture won't touch it again.")
    if not newer:
        return "drafted"  # still waiting for the user
    if not gmail_writer.delete_untouched_draft(creds, *draft):
        return _record(stores, email, message_id, "edited", "edited",
                       "You edited Fixture's draft, so Fixture won't touch it again.")
    if replied:
        return _record(stores, email, message_id, "replaced", "you_replied",
                       "You replied yourself, so Fixture removed its draft.")
    return _record(stores, email, message_id, "replaced", "newer_message",
                   "A newer message arrived in this thread, so Fixture removed its outdated draft.")


# --- 3. New email ------------------------------------------------------------------------------


def handle_new(stores: Stores, creds, email: str, since: datetime) -> dict:
    """Handle inbox email that arrived after `since`, oldest first. Returns {status: count}."""
    after = max(since, datetime.now(timezone.utc) - MAX_LOOKBACK)
    listing = google_data.fetch_inbox_since(creds, after, MAX_NEW_PER_CHECK)
    done = stores.activity.handled(email, [m["id"] for m in listing])
    profile = stores.credentials.load_profile(email) or {}
    # load_profile falls back to the address when Google gave no name; don't sign a draft with it.
    user = {"name": profile.get("name") if profile.get("name") != email else "", "email": email}
    user_rules = (stores.settings.rules(email) or {}).get("rules")
    counts: Counter = Counter()
    drafter_calls = 0
    for item in reversed(listing):  # Gmail lists newest first
        if item["id"] in done:
            continue
        if drafter_calls >= MAX_DRAFTS_PER_CHECK:
            break  # the rest wait for the next check
        if not stores.activity.claim(email, item["id"], item["thread_id"]):
            continue  # another check took it
        try:
            status, called = handle_email(stores, creds, email, user, user_rules, item, since)
        except Exception as error:  # never leave a row "working"; try again next time
            log.warning("auto-draft failed account=%s message_id=%s error=%s", account_tag(email), item["id"],
                        type(error).__name__)
            status, called = stores.activity.retry_later(
                email, item["id"], "unexpected_error", "Something went wrong while Fixture handled this email."), True
        counts[status] += 1
        drafter_calls += called
    return dict(counts)


def last_try(stores: Stores, email: str, message_id: str) -> bool:
    """Is this the email's last try before it would go to "needs attention"? (claim() counts tries.)"""
    row = stores.activity.get(email, message_id)
    return row is not None and row["attempts"] >= MAX_ATTEMPTS


# How much of a body the keyword check reads: the part a person sees first. A receipt's footer
# ("Schedule a ride", "call us") shouldn't make it look like a scheduling email.
KEYWORD_CHECK_CHARS = 600


def looks_like_scheduling(message: dict) -> bool:
    """The dashboard's keyword match (google_data.SCHEDULING_KEYWORDS) on the subject and the
    start of the body: the fallback when the classifier can't label an email."""
    text = f"{message.get('subject', '')} {(message.get('body') or '')[:KEYWORD_CHECK_CHARS]}"
    return google_data.find_scheduling_keyword(text) is not None


def classify(stores: Stores, creds, email: str, message_id: str, thread_id: str) -> dict:
    """The classifier's label for this email: the dashboard's cached one if current, else a new call."""
    version = classifier_client.health()["rules_version"]
    cached = stores.labels.load_many(email, [message_id], version).get(message_id)
    return cached or live_labels.classify_one(creds, message_id, thread_id, stores.labels, email)


def drafted_reason(result: dict) -> str:
    template = ACTIONS.get(result.get("action"), "Drafted a reply.")
    n = len(result.get("offered_times") or [])
    return template.format(n=n, s="" if n == 1 else "s") + " Waiting in your Gmail drafts for you to review and send."


def no_free_time_reason(result: dict) -> str:
    reason = next((w for w in result.get("warnings", []) if w.startswith("No free")), "No free time fits your rules.")
    if result.get("move_suggestions"):
        reason += " Open Draft reply to see events you could move."
    return reason


def handle_email(stores: Stores, creds, email: str, user: dict, user_rules: dict | None, item: dict,
                 since: datetime) -> tuple[str, bool]:
    """Handle one claimed email. Returns (status recorded, whether the drafter was called)."""
    message_id, thread_id = item["id"], item["thread_id"]

    def done(status: str, code: str, reason: str, called: bool = False, **fields) -> tuple[str, bool]:
        return _record(stores, email, message_id, status, code, reason, **fields), called

    def later(code: str, reason: str, called: bool = False) -> tuple[str, bool]:
        status = stores.activity.retry_later(email, message_id, code, reason)
        log.info("auto-draft account=%s message_id=%s status=%s reason=%s", account_tag(email), message_id,
                 status, code)
        return status, called

    try:
        messages, drafts = google_data.fetch_thread_and_drafts(creds, thread_id)
    except HttpError as error:
        if error.resp.status == 404:
            return done("skipped", "gone", "The email is no longer in Gmail.")
        return later("gmail_error", "Couldn't read this thread in Gmail.")
    target = next((m for m in messages if m["id"] == message_id), None)
    if target is None:
        return done("skipped", "gone", "The email is no longer in Gmail.")
    if target["sent"] or target["address"] == email.lower():
        return done("skipped", "own_email", "You sent this email.")
    if target.get("received_ms") and target["received_ms"] < since.timestamp() * 1000:
        return done("skipped", "before_on", "It arrived before auto-drafting was turned on.")
    if newer_messages(messages, message_id):
        return done("skipped", "newer_message", "A newer message came in after it; Fixture replies to the newest.")

    try:
        label = classify(stores, creds, email, message_id, thread_id)
    except Exception:  # classifier down, Gmail error: classify_one logs the type
        if last_try(stores, email, message_id) and not looks_like_scheduling(target):
            # Some emails (long receipts, newsletters) time Gemini out every time. Rather than
            # asking the user about each one, leave alone what doesn't even mention scheduling.
            return done("skipped", "unlabeled_not_scheduling",
                        f"Fixture couldn't label this email after {MAX_ATTEMPTS} tries, and it doesn't mention "
                        "scheduling, so it left it alone.")
        return later("classifier_down", "The classifier couldn't be reached.")
    if not label["needs_response"]:
        name = LABELS.get(label["label"], label["label"]).lower()
        return done("skipped", "no_reply_needed", f"No reply needed (labeled {name}).")
    if drafts:
        return done("needs_attention", "has_draft",
                    "This thread already has a draft, so Fixture didn't add another. Check it in Gmail.")

    try:
        result, _, _ = draft_inputs.request_draft(creds, stores.labels, user, messages, message_id, thread_id,
                                                  user_rules, classification=label)
    except drafter_client.DrafterUnavailable:
        return later("drafter_down", "The drafter service couldn't be reached.", True)
    except HttpError:
        return later("google_error", "Couldn't read your Gmail or Calendar.", True)
    status, version = result.get("status"), result.get("rules_version")

    if status == "drafted" and result.get("draft_text", "").strip():
        # Drafting takes a few seconds: look at the thread again right before writing to Gmail.
        try:
            latest, drafts_now = google_data.fetch_thread_and_drafts(creds, thread_id)
        except HttpError:
            return later("gmail_error", "Couldn't read this thread in Gmail.", True)
        if drafts_now:
            return done("needs_attention", "has_draft",
                        "This thread already has a draft, so Fixture didn't add another. Check it in Gmail.", True,
                        rules_version=version)
        if newer_messages(latest, message_id):
            return done("skipped", "newer_message", "A newer message came in while Fixture was drafting.", True)
        try:
            created = gmail_writer.create_reply_draft(creds, thread_id, target, email, result["draft_text"])
        except HttpError as error:
            if error.resp.status == 403:
                return done("needs_attention", "no_permission",
                            "Gmail didn't let Fixture create a draft. Reconnect Gmail drafts on the dashboard.", True)
            return later("gmail_error", "Gmail didn't accept the draft.", True)
        return done("drafted", "drafted", drafted_reason(result), True, rules_version=version,
                    gmail_draft_id=created["draft_id"], draft_message_id=created["message_id"],
                    draft_fingerprint=created["fingerprint"])
    if status == "no_reply_needed":
        return done("skipped", "no_reply_needed", "No reply needed.", True, rules_version=version)
    if status == "no_free_time":
        return done("needs_attention", "no_free_time", no_free_time_reason(result), True, rules_version=version)
    if result.get("error_type") in ("gemini_unavailable", "classifier_unavailable"):
        return later(result["error_type"], "Gemini couldn't be reached.", True)
    failed = [c["name"] for c in result.get("checks", []) if not c.get("passed")]
    if result.get("error_type") == "checks_failed" and failed:
        return done("needs_attention", "checks_failed",
                    f"Fixture couldn't write a reply that passes every check (failed: {', '.join(failed)}), "
                    "so nothing was put in Gmail.", True, rules_version=version)
    return done("needs_attention", "draft_error", "Fixture couldn't draft a reply, so nothing was put in Gmail.",
                True, rules_version=version)


# --- The background thread -----------------------------------------------------------------


class Watcher:
    """Runs check_all() every `interval` seconds on a daemon thread, while the web app runs."""

    def __init__(self, stores: Stores, interval: int = INTERVAL_SECONDS):
        self.stores = stores
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="auto-drafts", daemon=True)
        self._thread.start()
        log.info("auto-draft watcher started interval_s=%d", self.interval)

    def _loop(self) -> None:
        if self._stop.wait(FIRST_CHECK_SECONDS):
            return
        while True:
            check_all(self.stores)
            if self._stop.wait(self.interval):
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def check_now(self, email: str, wait: float = 0) -> bool:
        """Run one user's check right away (the dashboard's "Check now") on its own thread, and wait up
        to `wait` seconds for it. Returns True if it finished in time; if not, it keeps running."""
        job = threading.Thread(target=self._check_one, args=(email,), name="auto-drafts-now", daemon=True)
        job.start()
        job.join(timeout=wait)
        return not job.is_alive()

    def _check_one(self, email: str) -> None:
        run_checks(self.stores, email)
