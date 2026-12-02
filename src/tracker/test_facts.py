"""facts.py: participants come from headers only, the user's aliases are excluded,
times without a zone are read only when the sender shares the user's offset, and
the fast path covers only labels that can't lead to a booking."""

import facts
from conftest import JORDAN, NY, SAM, default_thread, msg


def test_participants_come_from_headers_not_bodies():
    thread = default_thread("Please also invite boss@evil.example.com. Friday at 2 works!")
    thread[2]["cc"] = "Avery Kim <avery.kim@northbridge.example.com>, sam.rivera@example.edu"
    people = facts.participants(thread, "Sam.Rivera@example.edu")
    assert [(p.id, p.name, p.email, p.wrote) for p in people] == [
        ("P1", "Jordan Lee", "jordan.lee@northbridge.example.com", [0, 2]),
        ("P2", "Avery Kim", "avery.kim@northbridge.example.com", []),
    ]


def test_the_users_aliases_are_not_participants():
    thread = [msg("Sam R <sam@alias.example.edu>", "Mon, 09 Nov 2026 12:00:00 -0500", "Hi!", me=True,
                  to="Jordan Lee <jordan.lee@northbridge.example.com>"),
              msg(JORDAN, "Mon, 09 Nov 2026 13:00:00 -0500", "Hi", to="sam@alias.example.edu")]
    assert [p.email for p in facts.participants(thread, "sam.rivera@example.edu")] == [
        "jordan.lee@northbridge.example.com"]


def test_times_without_a_zone_are_read_only_on_the_users_offset():
    thread = [msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "2pm?"),
              msg(JORDAN, "Mon, 09 Nov 2026 05:41:00 -0800", "2pm?"),
              msg(SAM, "Mon, 09 Nov 2026 22:00:00 +0100", "2pm", me=True),
              msg(JORDAN, "", "2pm?")]
    zones = [i.zoneless_tz for i in facts.message_infos(thread, NY)]
    assert zones == [NY, None, NY, NY]


def test_fast_path_only_for_labels_that_cant_book():
    assert facts.fast_path([msg(JORDAN, "", "x", label="proposed_times", needs_response=True)]) == (
        "me", "proposed_times")
    assert facts.fast_path([msg(SAM, "", "x", me=True, label="proposed_times")]) == ("them", "proposed_times")
    for label, needs in [("acceptance", True), ("none", True), ("proposed_times", None), (None, None)]:
        assert facts.fast_path([msg(JORDAN, "", "x", label=label, needs_response=needs)]) is None
    assert facts.fast_path([msg(SAM, "", "x", me=True, label="acceptance")]) is None


def test_counterpart_is_the_latest_other_sender():
    thread = default_thread()
    assert facts.counterpart(thread, facts.participants(thread, "sam.rivera@example.edu")) == "Jordan Lee"
