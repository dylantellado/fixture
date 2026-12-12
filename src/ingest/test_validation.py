"""Tests for validation.py and the fake-corpus rules in validate.py."""

import copy

import pytest

from validate import generated_corpus_errors
from validation import parse_timestamp, validate_thread

USERS = {"user_01", "user_02"}

GOOD_THREAD = {
    "user_id": "user_01",
    "thread_id": "t001",
    "subject": "Advising appointment",
    "participants": [
        "Priya Shah <priya.shah@example.com>",
        "Dana Whitfield <dana.whitfield@careers.college.example>",
    ],
    "messages": [
        {
            "sender": "Priya Shah <priya.shah@example.com>",
            "recipients": ["Dana Whitfield <dana.whitfield@careers.college.example>"],
            "timestamp": "Thu, 03 Sep 2026 10:02:00 -0400",
            "body": "Hi Dana, could I book an appointment?",
            "label": "new_request",
        },
        {
            "sender": "Dana Whitfield <dana.whitfield@careers.college.example>",
            "recipients": ["Priya Shah <priya.shah@example.com>"],
            "timestamp": "Thu, 03 Sep 2026 14:30:00 -0400",
            "body": "Tue Sep 8 at 3:00 or 3:30?\n\nDana Whitfield\n(617) 555-0142",
            "label": "proposed_times",
        },
    ],
}


def thread_with(**changes):
    """A copy of GOOD_THREAD with some top-level fields changed."""
    thread = copy.deepcopy(GOOD_THREAD)
    thread.update(changes)
    return thread


def test_good_thread_has_no_errors():
    assert validate_thread(GOOD_THREAD, USERS) == []
    assert generated_corpus_errors(GOOD_THREAD) == ([], [])


def test_parse_timestamp_keeps_offset():
    parsed = parse_timestamp("Tue, 13 Oct 2026 09:12:00 -0400")
    assert parsed.isoformat() == "2026-10-13T09:12:00-04:00"


def test_missing_field():
    thread = copy.deepcopy(GOOD_THREAD)
    del thread["subject"]
    assert any("missing field 'subject'" in e for e in validate_thread(thread, USERS))


def test_unknown_and_badly_formatted_user_id():
    assert any("unknown user_id" in e for e in validate_thread(thread_with(user_id="user_99"), USERS))
    assert any("lowercase" in e for e in validate_thread(thread_with(user_id="User-01"), USERS))


def test_message_user_id_must_match_thread():
    thread = copy.deepcopy(GOOD_THREAD)
    thread["messages"][1]["user_id"] = "user_02"
    assert any("differs from the thread's" in e for e in validate_thread(thread, USERS))


def test_bad_label_and_timestamp():
    thread = copy.deepcopy(GOOD_THREAD)
    thread["messages"][0]["label"] = "meeting"
    thread["messages"][1]["timestamp"] = "next tuesday"
    errors = validate_thread(thread, USERS)
    assert any("label 'meeting'" in e for e in errors)
    assert any("unparseable timestamp" in e for e in errors)


def test_messages_out_of_order():
    thread = copy.deepcopy(GOOD_THREAD)
    thread["messages"][1]["timestamp"] = "Thu, 03 Sep 2026 09:00:00 -0400"
    assert any("earlier than the message before" in e for e in validate_thread(thread, USERS))


def test_sender_must_be_a_participant():
    thread = copy.deepcopy(GOOD_THREAD)
    thread["messages"][1]["sender"] = "Someone Else <someone@college.example>"
    assert any("not in participants" in e for e in validate_thread(thread, USERS))


def test_corpus_rules_catch_real_domain_and_wrong_weekday():
    thread = copy.deepcopy(GOOD_THREAD)
    thread["participants"][1] = "Dana Whitfield <dana@mail.test>"
    thread["messages"][0]["timestamp"] = "Fri, 03 Sep 2026 10:02:00 -0400"  # Sep 3 is a Thursday
    errors, _warnings = generated_corpus_errors(thread)
    assert any("not a fictional" in e for e in errors)
    assert any("wrong weekday" in e for e in errors)


def test_corpus_rules_warn_on_real_looking_phone():
    thread = copy.deepcopy(GOOD_THREAD)
    thread["messages"][1]["body"] = "Call me at (617) 495-1000."
    _errors, warnings = generated_corpus_errors(thread)
    assert warnings


# --- More contract checks: each is a real invalid record that must be rejected ---


def first_message_with(**changes):
    """A copy of GOOD_THREAD whose first message has some fields changed."""
    thread = copy.deepcopy(GOOD_THREAD)
    thread["messages"][0].update(changes)
    return thread


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"sender": "priya.shah@example.com"}, "sender 'priya.shah@example.com' is not 'Name <address>'"),
        ({"recipients": "Dana Whitfield <dana.whitfield@careers.college.example>"}, "recipients must be a list"),
        ({"recipients": ["Dana Whitfield"]}, "recipient 'Dana Whitfield' is not 'Name <address>'"),
        ({"recipients": [42]}, "recipient 42 is not 'Name <address>'"),
        ({"body": "   "}, "body must be non-empty text"),
        ({"body": None}, "body must be non-empty text"),
        ({"timestamp": "Thu, 03 Sep 2026 10:02:00 -0000"}, "timestamp has no time zone"),
    ],
)
def test_bad_message_fields_are_rejected(changes, expected):
    errors = validate_thread(first_message_with(**changes), USERS)
    assert any(e.startswith("user_01/t001 msg 0: ") and expected in e for e in errors), errors


def test_timestamp_without_time_zone_is_rejected():
    # "-0000" means "zone unknown"; without a zone we can't order messages or compute free time.
    with pytest.raises(ValueError, match="no time zone"):
        parse_timestamp("Thu, 03 Sep 2026 10:02:00 -0000")


def test_message_missing_a_field_reports_only_that():
    # A message without a body gets one clear error, not a cascade of follow-on ones.
    thread = copy.deepcopy(GOOD_THREAD)
    del thread["messages"][0]["body"]
    assert validate_thread(thread, USERS) == ["user_01/t001 msg 0: missing field 'body'"]


def test_message_that_is_not_an_object_is_rejected():
    thread = thread_with(messages=["Hi Dana, could I book an appointment?"])
    assert validate_thread(thread, USERS) == ["user_01/t001 msg 0: message is not a JSON object"]


def test_record_that_is_not_an_object_is_rejected():
    # A JSONL line can hold any JSON value; only objects are threads.
    assert validate_thread(["user_01", "t001"], USERS) == ["record is not a JSON object"]


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"thread_id": "  "}, "thread_id must be a non-empty string"),
        ({"thread_id": 7}, "thread_id must be a non-empty string"),
        ({"subject": None}, "subject must be a string"),
        ({"participants": "Priya Shah <priya.shah@example.com>"}, "participants must be a list of 'Name <address>'"),
        ({"participants": ["priya.shah@example.com"]}, "participants must be a list of 'Name <address>'"),
    ],
)
def test_bad_thread_fields_are_rejected(changes, expected):
    errors = validate_thread(thread_with(**changes), USERS)
    assert any(expected in e for e in errors), errors


@pytest.mark.parametrize("messages", [[], "Hi Dana"])
def test_thread_needs_a_non_empty_message_list(messages):
    # A thread with no messages has nothing to index, so it is rejected outright.
    assert validate_thread(thread_with(messages=messages), USERS) == ["user_01/t001: messages must be a non-empty list"]


# --- More fake-corpus rules (validate.py --generated) ---


@pytest.mark.parametrize(
    "timestamp, expected",
    [
        ("Thu, 3 Sep 2026 10:02:00 -0400", "is not 'Ddd, DD Mon YYYY HH:MM:SS +HHMM'"),
        ("2026-09-03T10:02:00-04:00", "is not 'Ddd, DD Mon YYYY HH:MM:SS +HHMM'"),
        ("Thu, 03 Sep 2026 14:02:00 +0000", "offset +0000 is not one the plan uses"),
        ("Mon, 31 Aug 2026 10:02:00 -0400", "sent outside Sep 1 to Oct 18, 2026"),
        ("Tue, 20 Oct 2026 10:02:00 -0400", "sent outside Sep 1 to Oct 18, 2026"),
    ],
)
def test_corpus_rules_check_timestamps(timestamp, expected):
    thread = first_message_with(timestamp=timestamp)
    thread["messages"] = thread["messages"][:1]  # keep message order valid whatever the date
    errors, _warnings = generated_corpus_errors(thread)
    assert any(e.startswith("user_01/t001 msg 0: ") and expected in e for e in errors), errors


def test_corpus_rules_check_thread_id_format():
    errors, _warnings = generated_corpus_errors(thread_with(thread_id="thread-1"))
    assert errors == ["user_01/thread-1: thread_id should look like t001"]


def test_corpus_rules_check_addresses_in_the_body():
    # Addresses written in the text must be fictional too; .example ones are fine.
    thread = first_message_with(body="Write to dana@college.example or Dana.W@Gmail.com.")
    errors, _warnings = generated_corpus_errors(thread)
    assert errors == ["user_01/t001 msg 0: body address 'Dana.W@Gmail.com' is not fictional"]
