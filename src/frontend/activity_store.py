"""What the auto-drafter did with each email, in data/fixture.db (table auto_drafts).

One row per (account, Gmail message id), so no email is ever handled twice: a
row is claimed (status "working") before any work starts, with an INSERT that
only one caller can win, even if two copies of the web app share the file.

A row stores ids, a status, a short reason Fixture wrote itself, the rules
version and times. Never the email's text, subject or sender, and never the
draft: only a sha256 fingerprint of the draft text, to tell later whether the
user edited it. The dashboard reads subjects and senders live from Gmail.
Rows are kept when the user signs out, so nothing is drafted twice after
signing in again. "Delete my data" on the settings page deletes them (delete_account).

Statuses:
  working          being handled right now
  retry            a service was down; tried again on the next check (MAX_ATTEMPTS in all)
  drafted          a checked reply is waiting in Gmail drafts, untouched
  skipped          no draft needed (no reply needed, the user's own email, a newer message...)
  needs_attention  the user should look (no free time, checks failed, already a draft...)
  edited           the user changed Fixture's draft; Fixture never touches it again
  sent             Fixture's draft is gone and the user replied in the thread
  discarded        Fixture's draft is gone and the user didn't reply
  replaced         a newer message came in, so Fixture deleted its untouched, outdated draft
  resolved         a needs-attention email the user has since replied to
  dismissed        a needs-attention email the user dismissed on the dashboard
"""

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from classification_cache import account_key

MAX_ATTEMPTS = 3  # for retries after a service was down
WORKING_TIMEOUT = timedelta(minutes=15)  # a "working" row older than this was interrupted

FIELDS = ("message_id", "thread_id", "status", "reason_code", "reason", "gmail_draft_id", "draft_message_id",
          "draft_fingerprint", "rules_version", "attempts", "created_at", "updated_at")
# Shown in "Fixture activity" on the dashboard (not working/retry, which are in progress).
SHOWN = ("drafted", "skipped", "needs_attention", "edited", "sent", "discarded", "replaced", "resolved", "dismissed")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ActivityStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS auto_drafts (
                    account           TEXT NOT NULL,  -- account_key(email)
                    message_id        TEXT NOT NULL,  -- Gmail message id of the email
                    thread_id         TEXT NOT NULL,
                    status            TEXT NOT NULL,  -- see the module docstring
                    reason_code       TEXT,           -- short code, e.g. no_free_time (logged)
                    reason            TEXT,           -- one line for the user, written by Fixture (never email text)
                    gmail_draft_id    TEXT,
                    draft_message_id  TEXT,
                    draft_fingerprint TEXT,           -- sha256 of the draft text, to detect edits
                    rules_version     TEXT,           -- the rules the draft followed
                    attempts          INTEGER NOT NULL DEFAULT 0,
                    created_at        TEXT NOT NULL,
                    updated_at        TEXT NOT NULL,
                    PRIMARY KEY (account, message_id)
                )
                """
            )

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _rows(self, sql: str, params: tuple) -> list[dict]:
        with self._connect() as db:
            return [dict(zip(FIELDS, row)) for row in db.execute(f"SELECT {', '.join(FIELDS)} {sql}", params)]

    def claim(self, email: str, message_id: str, thread_id: str) -> bool:
        """Take this email for handling. False if it was already handled (or is being handled).

        New emails are inserted; an email waiting to be retried is taken back.
        Only one caller can win either way.
        """
        account, now = account_key(email), _now()
        with self._connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO auto_drafts (account, message_id, thread_id, status, attempts, created_at, "
                "updated_at) VALUES (?, ?, ?, 'working', 1, ?, ?)", (account, message_id, thread_id, now, now))
            if inserted.rowcount:
                return True
            retried = db.execute(
                "UPDATE auto_drafts SET status = 'working', attempts = attempts + 1, updated_at = ? "
                "WHERE account = ? AND message_id = ? AND status = 'retry'", (now, account, message_id))
            return bool(retried.rowcount)

    def finish(self, email: str, message_id: str, status: str, reason_code: str, reason: str, **fields) -> None:
        """Record the outcome. fields: gmail_draft_id, draft_message_id, draft_fingerprint, rules_version."""
        allowed = {"gmail_draft_id", "draft_message_id", "draft_fingerprint", "rules_version"}
        extra = {k: v for k, v in fields.items() if k in allowed}
        sets = ", ".join([f"{k} = ?" for k in extra] + ["status = ?", "reason_code = ?", "reason = ?", "updated_at = ?"])
        with self._connect() as db:
            db.execute(f"UPDATE auto_drafts SET {sets} WHERE account = ? AND message_id = ?",
                       (*extra.values(), status, reason_code, reason, _now(), account_key(email), message_id))

    def retry_later(self, email: str, message_id: str, reason_code: str, reason: str) -> str:
        """A service was down: try again on the next check, up to MAX_ATTEMPTS, then ask the user.

        Returns the status recorded ("retry" or "needs_attention").
        """
        row = self.get(email, message_id)
        if row and row["attempts"] >= MAX_ATTEMPTS:
            self.finish(email, message_id, "needs_attention", reason_code,
                        f"{reason} Fixture tried {MAX_ATTEMPTS} times and stopped.")
            return "needs_attention"
        self.finish(email, message_id, "retry", reason_code, reason)
        return "retry"

    def get(self, email: str, message_id: str) -> dict | None:
        rows = self._rows("FROM auto_drafts WHERE account = ? AND message_id = ?", (account_key(email), message_id))
        return rows[0] if rows else None

    def handled(self, email: str, message_ids: list[str]) -> set[str]:
        """Which of these ids already have a row that isn't waiting to be retried."""
        if not message_ids:
            return set()
        marks = ",".join("?" * len(message_ids))
        with self._connect() as db:
            rows = db.execute(f"SELECT message_id FROM auto_drafts WHERE account = ? AND status != 'retry' "
                              f"AND message_id IN ({marks})", (account_key(email), *message_ids)).fetchall()
        return {row[0] for row in rows}

    def with_status(self, email: str, statuses: tuple[str, ...], limit: int = 50) -> list[dict]:
        marks = ",".join("?" * len(statuses))
        return self._rows(f"FROM auto_drafts WHERE account = ? AND status IN ({marks}) ORDER BY updated_at DESC "
                          f"LIMIT ?", (account_key(email), *statuses, limit))

    def updated_since(self, email: str, since: datetime, limit: int = 200) -> list[dict]:
        """Rows changed since `since` (any status), newest first. thread_tracking.py looks here for
        threads to start tracking: scheduling emails the auto-drafter saw, and drafts the user sent."""
        return self._rows("FROM auto_drafts WHERE account = ? AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?",
                          (account_key(email), since.isoformat(timespec="seconds"), limit))

    def recent(self, email: str, limit: int = 20) -> list[dict]:
        """The latest outcomes, newest first, for "Fixture activity"."""
        return self.with_status(email, SHOWN, limit)

    def interrupted(self, email: str) -> int:
        """Rows stuck in "working" (the app stopped mid-way) become needs_attention. Returns how many.

        Never retried automatically: Fixture can't tell whether a draft was made.
        """
        cutoff = (datetime.now(timezone.utc) - WORKING_TIMEOUT).isoformat(timespec="seconds")
        with self._connect() as db:
            changed = db.execute(
                "UPDATE auto_drafts SET status = 'needs_attention', reason_code = 'interrupted', reason = ?, "
                "updated_at = ? WHERE account = ? AND status = 'working' AND updated_at < ?",
                ("Fixture was interrupted while handling this email. Check the thread in Gmail.", _now(),
                 account_key(email), cutoff))
            return changed.rowcount

    def dismiss(self, email: str, message_id: str) -> bool:
        """The user dismissed a needs-attention email. True if there was one."""
        with self._connect() as db:
            changed = db.execute(
                "UPDATE auto_drafts SET status = 'dismissed', reason_code = 'dismissed', updated_at = ? "
                "WHERE account = ? AND message_id = ? AND status = 'needs_attention'",
                (_now(), account_key(email), message_id))
            return bool(changed.rowcount)

    def delete_account(self, email: str) -> None:
        """Remove every row for this account ("Delete my data" on the settings page)."""
        with self._connect() as db:
            db.execute("DELETE FROM auto_drafts WHERE account = ?", (account_key(email),))

    def counts_since(self, email: str, since: datetime) -> dict[str, int]:
        """{status: count} of outcomes recorded since `since`."""
        with self._connect() as db:
            rows = db.execute("SELECT status, COUNT(*) FROM auto_drafts WHERE account = ? AND updated_at >= ? "
                              "GROUP BY status", (account_key(email), since.isoformat(timespec="seconds"))).fetchall()
        return dict(rows)
