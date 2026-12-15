"""Each user's settings, in data/fixture.db: their scheduling rules, the auto-draft switch,
and whether they finished first-run setup.

Rows are keyed by the account (sha256 of the lowercased email, as in
classification_cache.py), never the address.

user_rules: the rules the user saved on the settings page, in the drafter's
rules format (src/drafter/rules.py; documented in the README's Data contract),
exactly as the drafter's POST /rules/validate returned them (canonical form),
plus the rules_version that validation reported. The web app sends them as the
"rules" of every draft request, so the drafter (stateless) follows them and
reports the same rules_version. No row means the drafter's defaults. Kept when
the user signs out (they're settings); "Reset to defaults" deletes them.

auto_draft: whether Fixture stages replies in this user's Gmail.
  enabled        the user's switch (on when they first grant the Gmail draft permission)
  gmail_granted  their login includes the gmail.compose permission
  since          start of the current "on" period (UTC ISO), or NULL when off.
                 Fixture only drafts replies to email that arrived after it, so
                 turning it on (or signing in again) never drafts old email.
  last_check_at  when the background check last ran for this user
The background check runs for a user only when all three are set, a login is stored,
and the user finished setup.

setup_done: when the user finished first-run setup (/setup: they confirmed their hours and
which events can never move). Until then the dashboard sends them to /setup and the
background check does nothing for them, so Fixture never drafts a reply under rules the
user didn't see. It's asked once per account, ever: kept on sign-out and on "Reset to
defaults". Accounts that saved rules before setup existed count as set up.
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from classification_cache import account_key


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class UserSettings:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS user_rules (
                    account       TEXT PRIMARY KEY,  -- account_key(email)
                    rules         TEXT NOT NULL,     -- JSON, the drafter's rules format (canonical)
                    rules_version TEXT NOT NULL,     -- e.g. "2.0+3f9a1c2e", as the drafter reported it
                    updated_at    TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS auto_draft (
                    account       TEXT PRIMARY KEY,
                    enabled       INTEGER NOT NULL,  -- the user's switch
                    gmail_granted INTEGER NOT NULL,  -- the login includes gmail.compose
                    since         TEXT,              -- start of the current "on" period; NULL when off
                    last_check_at TEXT,
                    updated_at    TEXT NOT NULL
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS setup_done (
                    account      TEXT PRIMARY KEY,
                    completed_at TEXT NOT NULL
                )
                """
            )
            # Accounts that saved their rules before first-run setup existed have already set them.
            db.execute("INSERT OR IGNORE INTO setup_done SELECT account, updated_at FROM user_rules")

    @contextmanager
    def _connect(self):
        """A fresh connection per call, so it's safe to use from several threads."""
        db = sqlite3.connect(self.db_path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    # --- Rules ------------------------------------------------------------------------

    def rules(self, email: str) -> dict | None:
        """{"rules": dict, "rules_version", "updated_at"} for this user, or None (the defaults)."""
        with self._connect() as db:
            row = db.execute("SELECT rules, rules_version, updated_at FROM user_rules WHERE account = ?",
                             (account_key(email),)).fetchone()
        if row is None:
            return None
        return {"rules": json.loads(row[0]), "rules_version": row[1], "updated_at": row[2]}

    def save_rules(self, email: str, rules: dict, rules_version: str) -> None:
        """Save rules the drafter validated (its canonical form) and the version it reported."""
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO user_rules VALUES (?, ?, ?, ?)",
                       (account_key(email), json.dumps(rules, sort_keys=True), rules_version, _now()))

    def delete_rules(self, email: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM user_rules WHERE account = ?", (account_key(email),))

    # --- First-run setup -------------------------------------------------------------------

    def setup_done(self, email: str) -> bool:
        """Whether this user finished first-run setup (/setup)."""
        with self._connect() as db:
            return db.execute("SELECT 1 FROM setup_done WHERE account = ?",
                              (account_key(email),)).fetchone() is not None

    def finish_setup(self, email: str) -> None:
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO setup_done VALUES (?, ?)", (account_key(email), _now()))

    def delete_account(self, email: str) -> None:
        """Remove this account's rules, auto-draft switch and setup record ("Delete my data")."""
        with self._connect() as db:
            for table in ("user_rules", "auto_draft", "setup_done"):
                db.execute(f"DELETE FROM {table} WHERE account = ?", (account_key(email),))

    # --- Auto-draft switch --------------------------------------------------------------

    def auto_draft(self, email: str) -> dict:
        """{"enabled", "gmail_granted", "since", "last_check_at", "active"} (all off if there's no row)."""
        with self._connect() as db:
            row = db.execute("SELECT enabled, gmail_granted, since, last_check_at FROM auto_draft WHERE account = ?",
                             (account_key(email),)).fetchone()
        enabled, granted, since, last_check = row if row else (0, 0, None, None)
        return {"enabled": bool(enabled), "gmail_granted": bool(granted), "since": since,
                "last_check_at": last_check, "active": bool(enabled and granted and since)}

    def _write(self, email: str, enabled: bool, granted: bool, since: str | None) -> None:
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO auto_draft (account, enabled, gmail_granted, since, updated_at) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account) DO UPDATE SET enabled = excluded.enabled,
                    gmail_granted = excluded.gmail_granted, since = excluded.since, updated_at = excluded.updated_at
                """,
                (account_key(email), int(enabled), int(granted), since, _now()))

    def signed_in(self, email: str, gmail_granted: bool) -> None:
        """Record a sign-in. Granting the Gmail draft permission turns auto-drafting on (for new email only).

        - not granted: off (nothing can be drafted), the switch is kept for next time
        - granted, first time: on, from now
        - granted, already on: unchanged (e.g. Reconnect while it's running)
        - granted, but the user paused it: stays paused
        """
        state = self.auto_draft(email)
        with self._connect() as db:
            known = db.execute("SELECT 1 FROM auto_draft WHERE account = ?", (account_key(email),)).fetchone()
        if not gmail_granted:
            self._write(email, state["enabled"] if known else True, False, None)
        elif state["active"]:
            return
        elif known and not state["enabled"]:
            self._write(email, False, True, None)
        else:
            self._write(email, True, True, _now())

    def signed_out(self, email: str) -> None:
        """End the current "on" period (sign-out, or the login expired). Signing in again starts a new one."""
        state = self.auto_draft(email)
        self._write(email, state["enabled"], state["gmail_granted"], None)

    def set_enabled(self, email: str, enabled: bool) -> None:
        """The user's switch. Turning it on starts a new period from now: email from while it was off is skipped."""
        state = self.auto_draft(email)
        since = _now() if enabled and state["gmail_granted"] else None
        self._write(email, enabled, state["gmail_granted"], since)

    def checked(self, email: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE auto_draft SET last_check_at = ? WHERE account = ?", (_now(), account_key(email)))
