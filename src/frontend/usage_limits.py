"""Per-account limits on the clicks that call Gemini: chat questions, Draft reply and thread reviews.

Anyone with a Google account can sign in, so one account (or a script using its
session) mustn't be able to run up the Gemini bill or slow Fixture down for everyone.
Each action has two limits per account: how many in any 60 seconds, and how many per
UTC day. The background check isn't limited here: it has its own cap per check
(auto_drafts.MAX_DRAFTS_PER_CHECK).

Counts live in memory, keyed by account_key(email) (a hash, never the address). The web
app runs as one replica, so that's every request; a restart only forgets the counts.
"""

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from classification_cache import account_key


@dataclass(frozen=True)
class Limit:
    per_minute: int
    per_day: int
    noun: str  # what the messages call one use, plural ("questions")


# Generous for a person, tight for a script. Each use makes one to a few Gemini calls.
LIMITS = {
    "chat": Limit(per_minute=10, per_day=200, noun="questions"),
    "draft": Limit(per_minute=5, per_day=100, noun="drafts"),
    "review": Limit(per_minute=10, per_day=200, noun="thread checks"),
}


@dataclass(frozen=True)
class Refusal:
    code: str         # rate_minute or rate_day
    message: str      # shown to the user
    retry_after: int  # seconds, for the Retry-After header


def _seconds_to_midnight(now: float) -> int:
    today = datetime.fromtimestamp(now, timezone.utc).date()
    midnight = datetime(today.year, today.month, today.day, tzinfo=timezone.utc) + timedelta(days=1)
    return max(1, math.ceil(midnight.timestamp() - now))


class UsageLimiter:
    def __init__(self, limits: dict[str, Limit] = LIMITS, clock=time.time):
        self.limits = limits
        self._clock = clock
        self._lock = threading.Lock()
        self._recent: dict[tuple[str, str], deque[float]] = {}  # (action, account) -> times in the last minute
        self._day = ""
        self._today: dict[tuple[str, str], int] = {}            # (action, account) -> uses today (UTC)

    def admit(self, email: str, action: str) -> Refusal | None:
        """Count one use of `action` by this account, or say why it's refused (a refusal isn't counted)."""
        limit = self.limits[action]
        key = (action, account_key(email))
        now = self._clock()
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        with self._lock:
            if day != self._day:  # a new UTC day: everyone starts again
                self._day, self._today = day, {}
                self._recent = {k: times for k, times in self._recent.items() if times and times[-1] > now - 60}
            recent = self._recent.setdefault(key, deque())
            while recent and recent[0] <= now - 60:
                recent.popleft()
            if len(recent) >= limit.per_minute:
                return Refusal("rate_minute",
                               f"That's more than {limit.per_minute} {limit.noun} a minute. Wait a moment, "
                               "then try again.", max(1, math.ceil(recent[0] + 60 - now)))
            if self._today.get(key, 0) >= limit.per_day:
                return Refusal("rate_day",
                               f"You've reached today's limit of {limit.per_day} {limit.noun}. It resets at "
                               "midnight UTC.", _seconds_to_midnight(now))
            recent.append(now)
            self._today[key] = self._today.get(key, 0) + 1
        return None
