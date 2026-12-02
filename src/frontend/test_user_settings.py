"""Tests for user_settings.py: each user's saved rules and the auto-draft switch."""

import sqlite3

import pytest

from user_settings import UserSettings

USER = "sam.rivera@example.com"


@pytest.fixture
def settings(tmp_path):
    return UserSettings(tmp_path / "fixture.db")


def test_rules_are_saved_per_user_and_keyed_by_a_hash(settings, tmp_path):
    assert settings.rules(USER) is None  # no row: the drafter's defaults
    rules = {"buffer_minutes": 0, "event_tiers": {"fixed": ["practice"], "protected": [], "flexible": [],
                                                  "default": "protected"}}
    settings.save_rules(USER, rules, "2.0+1a2b3c4d")
    saved = settings.rules(USER.upper())  # the same account in any case
    assert saved["rules"] == rules and saved["rules_version"] == "2.0+1a2b3c4d" and saved["updated_at"]
    assert settings.rules("someone.else@example.com") is None
    with sqlite3.connect(tmp_path / "fixture.db") as db:
        assert USER not in str(db.execute("SELECT * FROM user_rules").fetchall())
    settings.delete_rules(USER)
    assert settings.rules(USER) is None


def test_auto_draft_is_off_until_the_gmail_permission_is_granted(settings):
    assert settings.auto_draft(USER)["active"] is False
    settings.signed_in(USER, gmail_granted=False)
    state = settings.auto_draft(USER)
    assert state["enabled"] is True and state["gmail_granted"] is False and state["active"] is False
    settings.signed_in(USER, gmail_granted=True)
    state = settings.auto_draft(USER)
    assert state["active"] is True and state["since"]


def test_signing_in_again_keeps_a_running_period(settings):
    settings.signed_in(USER, gmail_granted=True)
    since = settings.auto_draft(USER)["since"]
    settings.signed_in(USER, gmail_granted=True)  # e.g. Reconnect
    assert settings.auto_draft(USER)["since"] == since


def test_a_paused_user_stays_paused_after_signing_in(settings):
    settings.signed_in(USER, gmail_granted=True)
    settings.set_enabled(USER, False)
    settings.signed_in(USER, gmail_granted=True)
    state = settings.auto_draft(USER)
    assert state["enabled"] is False and state["active"] is False and state["since"] is None


def test_signing_out_ends_the_period_and_signing_in_starts_a_new_one(settings):
    settings.signed_in(USER, gmail_granted=True)
    settings.signed_out(USER)
    state = settings.auto_draft(USER)
    assert state["active"] is False and state["since"] is None and state["enabled"] is True
    settings.signed_in(USER, gmail_granted=True)
    assert settings.auto_draft(USER)["active"] is True


def test_turning_on_without_the_permission_does_not_activate(settings):
    settings.signed_in(USER, gmail_granted=False)
    settings.set_enabled(USER, True)
    assert settings.auto_draft(USER)["active"] is False


def test_turning_on_again_starts_a_new_period(settings):
    settings.signed_in(USER, gmail_granted=True)
    settings.set_enabled(USER, False)
    assert settings.auto_draft(USER)["since"] is None
    settings.set_enabled(USER, True)
    state = settings.auto_draft(USER)
    assert state["active"] is True and state["since"]


def test_checked_records_the_last_check(settings):
    settings.signed_in(USER, gmail_granted=True)
    assert settings.auto_draft(USER)["last_check_at"] is None
    settings.checked(USER)
    assert settings.auto_draft(USER)["last_check_at"]
