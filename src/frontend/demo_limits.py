"""Rate limits for the public demo chat (demo mode needs no sign-in, so anyone with the link can use it).

Three limits, each set by an environment variable (the ConfigMap fixture-config on GKE):
  DEMO_CHAT_PER_MINUTE       questions one visitor may ask in any 60 seconds (default 10)
  DEMO_CHAT_PER_DAY          questions one visitor may ask per UTC day (default 100)
  DEMO_GEMINI_CALLS_PER_DAY  Gemini calls the demo may make per UTC day, all visitors together
                             (default 2,000; the chat service reports how many each answer used)

A visitor is an IP address. The per-visitor counts live in memory: the web app runs as one replica,
and a restart only forgets who asked. The daily Gemini budget lives in data/fixture.db (table
demo_usage: one row per UTC day, counts only, never a question or an address), so a restart doesn't
reset it. Signed-in (account) chat isn't limited here: only listed test users can sign in.

Which address is the visitor's: behind Google's load balancer, the connection comes from the load
balancer, and uvicorn's --proxy-headers uses the leftmost X-Forwarded-For entry, which the browser
can set to anything. Google appends "<client ip>, <load balancer ip>" to that header, so on GKE
FORWARDED_CLIENT_INDEX=2 takes the 2nd entry from the right. With 0 (the default, for running
locally without a proxy) the visitor is the connection's own address.
"""

import math
import os
import sqlite3
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

# What an answer is charged when the chat service doesn't say how many Gemini calls it made (an
# error, or an older chat service). A typical answer makes 2: pick a tool, then answer.
UNKNOWN_GEMINI_CALLS = 3
# Forget visitors whose last question is older than a minute once this many are remembered.
MAX_VISITORS = 10_000


@dataclass(frozen=True)
class Limits:
    per_minute: int = 10
    per_day: int = 100
    gemini_calls_per_day: int = 2000
    forwarded_client_index: int = 0

    @classmethod
    def from_env(cls, env=os.environ) -> "Limits":
        def number(name: str, default: int) -> int:
            value = env.get(name, "").strip()
            if not value:
                return default
            if not value.isdigit():
                raise ValueError(f"{name} must be a whole number, got {value!r}")
            return int(value)
        return cls(per_minute=number("DEMO_CHAT_PER_MINUTE", cls.per_minute),
                   per_day=number("DEMO_CHAT_PER_DAY", cls.per_day),
                   gemini_calls_per_day=number("DEMO_GEMINI_CALLS_PER_DAY", cls.gemini_calls_per_day),
                   forwarded_client_index=number("FORWARDED_CLIENT_INDEX", cls.forwarded_client_index))


@dataclass(frozen=True)
class Refusal:
    code: str         # rate_minute, rate_day or demo_budget
    message: str      # shown on the chat page
    retry_after: int  # seconds, for the Retry-After header


def visitor_address(headers, client_host: str | None, forwarded_client_index: int) -> str:
    """The visitor's IP address: see the module docstring."""
    if forwarded_client_index > 0:
        hosts = [h.strip() for h in headers.get("x-forwarded-for", "").split(",") if h.strip()]
        if len(hosts) >= forwarded_client_index:
            return hosts[-forwarded_client_index]
    return client_host or "unknown"


def _seconds_to_midnight(now: float) -> int:
    today = datetime.fromtimestamp(now, timezone.utc).date()
    midnight = datetime(today.year, today.month, today.day, tzinfo=timezone.utc) + timedelta(days=1)
    return max(1, math.ceil(midnight.timestamp() - now))


class DemoLimiter:
    def __init__(self, db_path: Path, limits: Limits, clock=time.time):
        self.db_path = Path(db_path)
        self.limits = limits
        self._clock = clock
        self._lock = threading.Lock()
        self._recent: dict[str, deque[float]] = {}  # visitor -> times of their questions in the last minute
        self._day = ""
        self._today: dict[str, int] = {}            # visitor -> questions today (UTC)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS demo_usage (
                    day           TEXT PRIMARY KEY,           -- UTC date, YYYY-MM-DD
                    questions     INTEGER NOT NULL DEFAULT 0, -- demo questions sent to the chat service
                    gemini_calls  INTEGER NOT NULL DEFAULT 0  -- Gemini calls those answers made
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

    @staticmethod
    def _date(now: float) -> str:
        return datetime.fromtimestamp(now, timezone.utc).date().isoformat()

    def usage(self, day: str | None = None) -> dict:
        """{"questions", "gemini_calls"} for a UTC day (default today)."""
        day = day or self._date(self._clock())
        with self._connect() as db:
            row = db.execute("SELECT questions, gemini_calls FROM demo_usage WHERE day = ?", (day,)).fetchone()
        return {"questions": row[0], "gemini_calls": row[1]} if row else {"questions": 0, "gemini_calls": 0}

    def admit(self, visitor: str) -> Refusal | None:
        """Count one demo question from this visitor, or say why it's refused (a refusal isn't counted)."""
        now = self._clock()
        day = self._date(now)
        with self._lock:
            if day != self._day:  # a new UTC day: every visitor starts again
                self._day, self._today = day, {}
            if self.usage(day)["gemini_calls"] >= self.limits.gemini_calls_per_day:
                return Refusal("demo_budget",
                               "The demo has answered all the questions it can for today. Thanks for trying "
                               "Fixture! Please come back tomorrow.", _seconds_to_midnight(now))
            recent = self._recent.setdefault(visitor, deque())
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if len(recent) >= self.limits.per_minute:
                return Refusal("rate_minute",
                               f"You're asking faster than the demo allows ({self.limits.per_minute} questions a "
                               "minute). Wait a moment, then try again.",
                               max(1, math.ceil(recent[0] + 60 - now)))
            if self._today.get(visitor, 0) >= self.limits.per_day:
                return Refusal("rate_day",
                               f"You've asked the demo its {self.limits.per_day} questions for today. Thanks for "
                               "trying Fixture! Come back tomorrow for more.", _seconds_to_midnight(now))
            recent.append(now)
            self._today[visitor] = self._today.get(visitor, 0) + 1
            if len(self._recent) > MAX_VISITORS:
                self._recent = {v: times for v, times in self._recent.items() if times and times[-1] > now - 60}
        return None

    def charge(self, gemini_calls) -> None:
        """Add one answered (or failed) demo question and the Gemini calls it made to today's total."""
        if not isinstance(gemini_calls, int) or isinstance(gemini_calls, bool) or gemini_calls < 0:
            gemini_calls = UNKNOWN_GEMINI_CALLS
        day = self._date(self._clock())
        with self._connect() as db:
            db.execute(
                """
                INSERT INTO demo_usage (day, questions, gemini_calls) VALUES (?, 1, ?)
                ON CONFLICT(day) DO UPDATE SET questions = questions + 1,
                                               gemini_calls = gemini_calls + excluded.gemini_calls
                """,
                (day, gemini_calls),
            )
