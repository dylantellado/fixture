"""Where each scheduling thread stands, in data/fixture.db (table tracked_threads).

One row per (account, Gmail thread id), written by thread_tracking.py from the
tracker's answers. A row stores ids, the stage, the names of failed checks,
counts, the rules version, and the agreed meeting's time (start, end, and a label
Fixture formatted, e.g. "Thu, Nov 12, 3:30–4:00 PM EST"). Never the email's text,
subject, sender or attendees, the tracker's summary or reasons (they can quote
emails), or the event's title: the dashboard reads those live from Gmail and the
tracker. Rows are kept when the user signs out, so a thread is never booked twice.
"Delete my data" deletes them (delete_account); calendar_writer still refuses to add a
second event for a thread, from the private marker on the event it added.

Booking: event_id is the calendar event Fixture created after the user approved
it. A thread gets at most one Fixture event, ever. claim_booking() takes the
thread with an UPDATE only one caller can win, before anything is written to the
calendar; a claim left by a crash goes stale after BOOKING_TIMEOUT
(calendar_writer.create_event then still refuses if the event was made).
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from classification_cache import account_key

BOOKING_TIMEOUT = timedelta(minutes=10)

FIELDS = ("thread_id", "stage", "waiting_on", "next_step", "last_message_id", "message_count", "meeting_start",
          "meeting_end", "meeting_label", "failed_checks", "rules_warnings", "rules_version", "error_type",
          "attempts", "event_id", "booking", "booking_at", "tracked_at", "created_at", "updated_at")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class TrackingStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_threads (
                    account         TEXT NOT NULL,  -- account_key(email)
                    thread_id       TEXT NOT NULL,  -- Gmail thread id
                    stage           TEXT,           -- the tracker's stage; NULL until it first answers
                    waiting_on      TEXT,           -- me, them, nobody
                    next_step       TEXT,           -- reply, follow_up, create_event, review, none
                    last_message_id TEXT,           -- the newest message when it was last tracked
                    message_count   INTEGER,
                    meeting_start   TEXT,           -- the agreed time (ISO), once checked in code
                    meeting_end     TEXT,
                    meeting_label   TEXT,           -- formatted by Fixture, e.g. "Thu, Nov 12, 3:30–4:00 PM EST"
                    failed_checks   TEXT,           -- check names, comma-separated (never their details)
                    rules_warnings  INTEGER NOT NULL DEFAULT 0,  -- how many rules the agreed time breaks softly
                    rules_version   TEXT,
                    error_type      TEXT,           -- the last failure (tracker_down, google_error, ...)
                    attempts        INTEGER NOT NULL DEFAULT 0,  -- failures in a row
                    event_id        TEXT,           -- the event Fixture created after the user approved it
                    booking         TEXT,           -- NULL, 'creating' (claimed) or 'created'
                    booking_at      TEXT,
                    tracked_at      TEXT,           -- the tracker's last answer
                    created_at      TEXT NOT NULL,
                    updated_at      TEXT NOT NULL,
                    PRIMARY KEY (account, thread_id)
                )
                """
            )

    @contextmanager
    def _connect(self):
        """A fresh connection per call, so it's safe to use from several threads."""
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _rows(self, sql: str, params: tuple) -> list[dict]:
        with self._connect() as db:
            return [dict(zip(FIELDS, row)) for row in db.execute(f"SELECT {', '.join(FIELDS)} {sql}", params)]

    def get(self, email: str, thread_id: str) -> dict | None:
        rows = self._rows("FROM tracked_threads WHERE account = ? AND thread_id = ?", (account_key(email), thread_id))
        return rows[0] if rows else None

    def threads(self, email: str, limit: int = 100) -> list[dict]:
        """This user's tracked threads, most recently changed first."""
        return self._rows("FROM tracked_threads WHERE account = ? ORDER BY updated_at DESC LIMIT ?",
                          (account_key(email), limit))

    def _ensure(self, db, account: str, thread_id: str, now: str) -> None:
        db.execute("INSERT OR IGNORE INTO tracked_threads (account, thread_id, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?)", (account, thread_id, now, now))

    def save_result(self, email: str, thread_id: str, message_ids: list[str], result: dict) -> None:
        """Record the tracker's answer (status "ok") for the thread as it was (message_ids, oldest first)."""
        account, now = account_key(email), _now()
        meeting = result.get("meeting_time") or {}
        failed = [c["name"] for c in result.get("checks", []) if not c.get("passed")]
        with self._connect() as db:
            self._ensure(db, account, thread_id, now)
            db.execute(
                "UPDATE tracked_threads SET stage = ?, waiting_on = ?, next_step = ?, last_message_id = ?, "
                "message_count = ?, meeting_start = ?, meeting_end = ?, meeting_label = ?, failed_checks = ?, "
                "rules_warnings = ?, rules_version = ?, error_type = NULL, attempts = 0, tracked_at = ?, "
                "updated_at = ? WHERE account = ? AND thread_id = ?",
                (result.get("stage"), result.get("waiting_on"), result.get("next_step"),
                 message_ids[-1] if message_ids else None, len(message_ids), meeting.get("start"),
                 meeting.get("end"), meeting.get("label"), ",".join(failed) or None,
                 len(result.get("rules_warnings") or []), result.get("rules_version"), now, now, account, thread_id))

    def save_error(self, email: str, thread_id: str, error_type: str, message_ids: list[str] | None = None) -> None:
        """The tracker (or Gmail, or Calendar) failed: keep the old stage, count the failure.

        message_ids (the thread as it was) are recorded, so the failure is retried by
        attempts (thread_tracking.MAX_ATTEMPTS), not again on every check as a "new message".
        """
        account, now = account_key(email), _now()
        with self._connect() as db:
            self._ensure(db, account, thread_id, now)
            db.execute("UPDATE tracked_threads SET error_type = ?, attempts = attempts + 1, "
                       "last_message_id = COALESCE(?, last_message_id), updated_at = ? "
                       "WHERE account = ? AND thread_id = ?",
                       (error_type, message_ids[-1] if message_ids else None, now, account, thread_id))

    # --- Booking: one Fixture event per thread, ever ----------------------------------------

    def claim_booking(self, email: str, thread_id: str) -> bool:
        """Take the thread for creating its event. False if it has one, or another request is creating it."""
        account, now = account_key(email), _now()
        stale = (datetime.now(timezone.utc) - BOOKING_TIMEOUT).isoformat(timespec="seconds")
        with self._connect() as db:
            claimed = db.execute(
                "UPDATE tracked_threads SET booking = 'creating', booking_at = ?, updated_at = ? "
                "WHERE account = ? AND thread_id = ? AND event_id IS NULL "
                "AND (booking IS NULL OR (booking = 'creating' AND booking_at < ?))",
                (now, now, account, thread_id, stale))
            return bool(claimed.rowcount)

    def release_booking(self, email: str, thread_id: str) -> None:
        """Nothing was created: give the claim back."""
        with self._connect() as db:
            db.execute("UPDATE tracked_threads SET booking = NULL, booking_at = NULL, updated_at = ? "
                       "WHERE account = ? AND thread_id = ? AND booking = 'creating'",
                       (_now(), account_key(email), thread_id))

    def delete_account(self, email: str) -> None:
        """Remove every tracked thread of this account ("Delete my data" on the settings page)."""
        with self._connect() as db:
            db.execute("DELETE FROM tracked_threads WHERE account = ?", (account_key(email),))

    def booked(self, email: str, thread_id: str, event_id: str) -> None:
        """Fixture created (or found) the thread's event: the thread is booked."""
        with self._connect() as db:
            db.execute("UPDATE tracked_threads SET event_id = ?, booking = 'created', stage = 'booked', "
                       "next_step = 'none', updated_at = ? WHERE account = ? AND thread_id = ?",
                       (event_id, _now(), account_key(email), thread_id))
