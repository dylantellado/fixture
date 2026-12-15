"""Tests for usage_limits.py: per-account limits on chat questions, Draft reply and thread reviews."""

from datetime import datetime, timezone

import usage_limits
from usage_limits import Limit, UsageLimiter

ANA, BEN = "ana@example.com", "ben@example.com"
NOON = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


def limiter(clock, per_minute=2, per_day=5):
    return UsageLimiter({"chat": Limit(per_minute, per_day, "questions"), "draft": Limit(1, 1, "drafts")}, clock)


def test_the_minute_limit_frees_up_after_a_minute():
    clock = Clock(NOON)
    limits = limiter(clock)
    assert limits.admit(ANA, "chat") is None and limits.admit(ANA, "chat") is None
    refusal = limits.admit(ANA, "chat")
    assert refusal.code == "rate_minute" and refusal.retry_after == 60
    assert "more than 2 questions a minute" in refusal.message
    clock.now += 60
    assert limits.admit(ANA, "chat") is None  # the first two are older than a minute now


def test_the_daily_limit_resets_at_midnight_utc():
    clock = Clock(NOON)
    limits = limiter(clock, per_minute=99, per_day=2)
    assert limits.admit(ANA, "chat") is None and limits.admit(ANA, "chat") is None
    refusal = limits.admit(ANA, "chat")
    assert refusal.code == "rate_day" and refusal.retry_after == 12 * 3600  # noon to midnight
    clock.now += 12 * 3600  # midnight UTC: a new day
    assert limits.admit(ANA, "chat") is None


def test_accounts_and_actions_are_counted_separately():
    limits = limiter(Clock(NOON))
    assert limits.admit(ANA, "draft") is None
    assert limits.admit(ANA, "draft").code == "rate_minute"
    assert limits.admit(BEN, "draft") is None              # another account
    assert limits.admit(ANA, "chat") is None               # another action
    assert limits.admit(ANA.upper(), "draft") is not None  # the same account in any case


def test_counts_are_keyed_by_a_hash_never_the_address():
    limits = limiter(Clock(NOON))
    limits.admit(ANA, "chat")
    assert ANA not in repr(limits._recent) and ANA not in repr(limits._today)


def test_a_refusal_is_not_counted():
    clock = Clock(NOON)
    limits = limiter(clock, per_minute=1, per_day=2)
    limits.admit(ANA, "chat")
    assert limits.admit(ANA, "chat").code == "rate_minute"  # refused...
    clock.now += 60
    assert limits.admit(ANA, "chat") is None  # ...so this is only the second today


def test_the_real_limits_cover_every_action_main_uses():
    assert set(usage_limits.LIMITS) == {"chat", "draft", "review"}
