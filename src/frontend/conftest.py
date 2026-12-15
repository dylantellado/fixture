"""Shared test setup. pytest loads this before any test file.

main.py needs two secrets and a data folder as soon as it's imported. Give it
throwaway values here, so tests never use your real .env keys or
data/fixture.db. (load_dotenv doesn't override variables that are already set.)
AUTO_DRAFT=off keeps the background auto-drafter from starting: tests call
its functions directly, with fake Gmail.
"""

import os
import tempfile

from cryptography.fernet import Fernet

os.environ["SESSION_SECRET"] = "test-session-secret"
os.environ["TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="fixture-test-")
os.environ["AUTO_DRAFT"] = "off"


import pytest  # noqa: E402

import drafter_client  # noqa: E402

# What the drafter's GET /rules/defaults returns (src/drafter/main.py), so no test calls a real drafter.
FAKE_RULES_DEFAULTS = {
    "rules_version": "2.1",
    "rules": {
        "version": "2.1",
        "weekly_hours": {**{day: {"start": "09:00", "end": "18:00"} for day in ["mon", "tue", "wed", "thu", "fri"]},
                         "sat": None, "sun": None},
        "buffer_minutes": 15, "min_notice_hours": 24, "horizon_days": 14, "default_meeting_minutes": 30,
        "slot_step_minutes": 30,
        "event_tiers": {"fixed": [], "protected": [], "flexible": [], "default": "protected"},
    },
    "description": "Mon-Fri 9:00 AM-6:00 PM, 24 h notice, 15 min buffer around busy events, up to 14 days ahead",
    "limits": {
        "buffer_minutes": {"min": 0, "max": 180, "unit": "minutes", "label": "Buffer between meetings"},
        "min_notice_hours": {"min": 0, "max": 336, "unit": "hours", "label": "Minimum notice"},
        "horizon_days": {"min": 1, "max": 60, "unit": "days", "label": "How far ahead to book"},
        "default_meeting_minutes": {"min": 10, "max": 240, "unit": "minutes", "label": "Default meeting length"},
        "slot_step_minutes": {"min": 5, "max": 120, "unit": "minutes", "label": "Slot step"},
    },
    "tiers": ["fixed", "protected", "flexible"],
    "max_keywords": 30,
    "max_keyword_chars": 40,
}


@pytest.fixture(autouse=True)
def fake_rules_defaults(monkeypatch):
    monkeypatch.setattr(drafter_client, "rules_defaults", lambda: FAKE_RULES_DEFAULTS)
    return FAKE_RULES_DEFAULTS


@pytest.fixture(autouse=True)
def fresh_usage_limits(monkeypatch):
    """Each test starts with nothing counted (usage_limits.py), so tests can't limit each other."""
    import main
    import usage_limits
    limiter = usage_limits.UsageLimiter()
    monkeypatch.setattr(main, "limiter", limiter)
    return limiter


@pytest.fixture(autouse=True)
def set_up_users(monkeypatch):
    """Signed-in test users have finished first-run setup, so pages don't send them to /setup.
    Returns the real check; test_setup.py puts it back to test setup itself."""
    import main
    real = main.user_settings.setup_done
    monkeypatch.setattr(main.user_settings, "setup_done", lambda email: True)
    return real


@pytest.fixture(autouse=True)
def no_replies_yet(monkeypatch):
    """The dashboard asks Gmail which emails were already answered (google_data.replied_to).
    By default nothing was; tests that need a reply set main.google_data.replied_to themselves."""
    import google_data
    monkeypatch.setattr(google_data, "replied_to", lambda creds, messages: set())


@pytest.fixture(autouse=True)
def no_cached_chat_context():
    """The chat keeps a user's calendar and inbox for 2 minutes (chat_inputs.account_context); each test starts without."""
    import chat_inputs
    with chat_inputs._recent_lock:
        chat_inputs._recent.clear()
    yield
    with chat_inputs._recent_lock:
        chat_inputs._recent.clear()
