"""agreement.check_agreement: a time counts as agreed only when the emails show one side
offering it and the other identifying it, with nothing changed since."""

from conftest import FRIDAY_2PM, JORDAN, SAM, default_thread, msg, run_agreement


def checks(result) -> dict:
    return {c.name: c.passed for c in result.checks}


def details(result) -> str:
    return " | ".join(c.detail for c in result.checks)


def test_they_accept_one_of_my_times_by_name():
    result = run_agreement(default_thread(), FRIDAY_2PM, 2)
    assert result.passed
    assert (result.meeting.start.isoformat(), result.meeting.minutes) == ("2026-11-13T19:00:00+00:00", 30)
    assert result.evidence == {"offered_index": 1, "offered_by": "me", "accepted_index": 2, "accepted_by": "them",
                               "acceptance": "named"}
    assert result.length_source == "offered range"
    assert "You offered Fri, Nov 13, 2:00–2:30 PM EST in your email of Mon, Nov 9." in details(result)


def test_a_bare_yes_counts_only_when_one_time_was_offered():
    vague = run_agreement(default_thread("Sounds good, thanks!"), FRIDAY_2PM, 2)
    assert not vague.passed and checks(vague)["acceptance_identifies_time"] is False
    assert "offered 3 times" in details(vague)

    thread = default_thread("Sounds good, thanks!")
    thread[1]["body"] = "Hi Jordan, would Fri, Nov 13, 2:00–2:30 PM EST work?\n\nSam"
    single = run_agreement(thread, FRIDAY_2PM, 2)
    assert single.passed and single.evidence["acceptance"] == "only_time_offered"


def test_the_same_rule_applies_to_my_own_bare_yes():
    their_offer = msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "Could we talk Friday, Nov 13 at 2pm?")
    one = [their_offer, msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", "Sounds good, see you then!", me=True)]
    result = run_agreement(one, FRIDAY_2PM, 1)
    assert result.passed
    assert result.evidence == {"offered_index": 0, "offered_by": "them", "accepted_index": 1,
                                    "accepted_by": "me", "acceptance": "only_time_offered"}

    two = [msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "Could we talk Friday, Nov 13 at 2pm or Monday at 11am?"),
           one[1]]
    result = run_agreement(two, FRIDAY_2PM, 1)
    assert not result.passed and "offered 2 times" in details(result)


def test_a_time_only_they_wrote_is_never_agreed():
    result = run_agreement(default_thread("Great, Thursday at 4pm it is. See you then!"),
                           "2026-11-12T16:00:00-05:00", 2)
    assert not result.passed and checks(result) == {"time_offered": False}
    assert "appears only in Jordan Lee's emails; you never offered or accepted it" in details(result)


def test_an_acceptance_that_names_another_time_is_not_agreement():
    # The model claims Friday was agreed, but the reply names Thursday at 4.
    result = run_agreement(default_thread("Thursday at 4pm works for me!"), FRIDAY_2PM, 2)
    assert not result.passed and checks(result)["acceptance_identifies_time"] is False
    assert "“Thursday at 4pm”" in details(result)


def test_a_partial_name_that_fits_two_offers_is_ambiguous():
    thread = default_thread("Friday works!")
    thread[1]["body"] = "Hi Jordan,\n- Fri, Nov 13, 10:00–10:30 AM EST\n- Fri, Nov 13, 2:00–2:30 PM EST\nSam"
    result = run_agreement(thread, FRIDAY_2PM, 2)
    assert not result.passed and "could mean more than one" in details(result)
    thread[2]["body"] = "Friday at 2 works!"
    assert run_agreement(thread, FRIDAY_2PM, 2).passed


def test_their_time_zone_is_read_when_they_write_one():
    reply = msg(JORDAN, "Tue, 10 Nov 2026 06:15:00 -0800", "Friday 11am PT works for me.")
    thread = default_thread()[:2] + [reply]
    assert run_agreement(thread, FRIDAY_2PM, 2).passed


def test_a_clock_time_without_a_zone_from_another_offset_never_counts():
    london = msg("Priya Shah <priya@example.co.uk>", "Mon, 09 Nov 2026 15:00:00 +0000",
                 "Could we speak on Thursday at 2pm?", to=SAM)
    mine = msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", "Thursday at 2pm works!", me=True,
               to="Priya Shah <priya@example.co.uk>")
    result = run_agreement([london, mine], "2026-11-12T14:00:00-05:00", 1)
    assert not result.passed and checks(result) == {"time_offered": False}
    assert "without a time zone" in details(result) and "UTC+00:00" in details(result)


def test_a_time_inside_their_window_needs_my_named_time():
    window = msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "I'm free Thursday, Nov 12, 1-4pm for a call.")
    named = msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", "Thursday at 2pm works for me.", me=True)
    result = run_agreement([window, named], "2026-11-12T14:00:00-05:00", 1)
    assert result.passed and result.meeting.minutes == 30 and result.length_source == "default"

    bare = msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", "Sounds good!", me=True)
    result = run_agreement([window, bare], "2026-11-12T14:00:00-05:00", 1)
    assert not result.passed and "window" in details(result)


def test_a_later_email_with_another_time_reopens_it():
    thread = default_thread() + [msg(JORDAN, "Tue, 10 Nov 2026 16:00:00 -0500",
                                     "Sorry, something came up. Could we do Monday at 3pm instead?")]
    result = run_agreement(thread, FRIDAY_2PM, 2)
    assert not result.passed and checks(result)["nothing_changed_after"] is False
    assert "“Monday at 3pm”" in details(result)

    thread[-1] = msg(JORDAN, "Tue, 10 Nov 2026 16:00:00 -0500", "Need to move our call.", label="reschedule")
    assert "labeled reschedule" in details(run_agreement(thread, FRIDAY_2PM, 2))

    thread[-1] = msg(JORDAN, "Tue, 10 Nov 2026 16:00:00 -0500", "Looking forward to Friday!")
    assert run_agreement(thread, FRIDAY_2PM, 2).passed


def test_a_bare_weekday_means_the_coming_one():
    thread = default_thread("Friday at 2 works!")
    # Sam's bare "Friday at 2pm" (written Mon Nov 9) means Nov 13, never the Friday after next.
    thread[1]["body"] = "Would Friday at 2pm work?\nSam"
    assert run_agreement(thread, FRIDAY_2PM, 2).passed
    assert not run_agreement(thread, "2026-11-20T14:00:00-05:00", 2).passed
    # With both Fridays offered, "Friday at 2" could be either.
    thread[1]["body"] = "Would Friday at 2pm work? Or the next Friday, Nov 20, at 2pm?\nSam"
    for start in (FRIDAY_2PM, "2026-11-20T14:00:00-05:00"):
        result = run_agreement(thread, start, 2)
        assert not result.passed and "could mean more than one" in details(result)


def test_an_acceptance_day_agrees_with_the_date_the_offer_pinned():
    offer = msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "Could you do Wednesday, Nov 18 at 4pm?")
    yes = msg(SAM, "Tue, 10 Nov 2026 12:00:00 -0500", "Wednesday works for me!", me=True)
    result = run_agreement([offer, yes], "2026-11-18T16:00:00-05:00", 1)
    assert result.passed and result.evidence["acceptance"] == "named"
    no = msg(SAM, "Tue, 10 Nov 2026 12:00:00 -0500", "Thursday works for me!", me=True)
    assert not run_agreement([offer, no], "2026-11-18T16:00:00-05:00", 1).passed


def test_meeting_length_comes_from_the_offer_or_the_thread():
    asked = msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "Could we find 45 minutes to talk?")
    offer = msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", "How about Friday, Nov 13 at 2pm?", me=True)
    yes = msg(JORDAN, "Tue, 10 Nov 2026 09:15:00 -0500", "Perfect.")
    result = run_agreement([asked, offer, yes], FRIDAY_2PM, 2)
    assert result.passed and result.meeting.minutes == 45 and result.length_source == "email"

    result = run_agreement([offer, yes], FRIDAY_2PM, 1, default_minutes=20)
    assert result.passed and result.meeting.minutes == 20 and result.length_source == "default"


def test_the_offer_must_come_from_the_other_side():
    # The model says Sam accepted in message 2 (Sam's own offer): no earlier offer from Jordan.
    result = run_agreement(default_thread(), FRIDAY_2PM, 1)
    assert not result.passed and checks(result) == {"time_offered": False}


def test_an_email_without_a_date_only_counts_explicit_dates():
    thread = default_thread("Friday at 2 works!")
    thread[1]["date"] = ""
    thread[1]["body"] = "Would Friday at 2pm work?\nSam"
    assert not run_agreement(thread, FRIDAY_2PM, 2).passed
    thread[1]["body"] = "Would Fri, Nov 13 at 2pm work?\nSam"
    assert run_agreement(thread, FRIDAY_2PM, 2).passed


def test_an_unclear_zone_never_names_a_time_but_doesnt_block_one_it_could_mean():
    offer = msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500",
                "- Thu, Nov 12, 4:00–4:30 PM EST\n- Fri, Nov 13, 1:00–1:30 PM EST", me=True)
    seattle = "Tue, 10 Nov 2026 07:00:00 -0800"
    both = msg(JORDAN, seattle, "Thursday at 1pm PT works for me (4pm your time).")
    assert run_agreement([offer, both], "2026-11-12T16:00:00-05:00", 1).passed

    # "1pm" with no zone from Seattle could be 1pm EST (Friday's slot) or 1pm PT (4pm EST, Thursday's).
    offer["body"] = "- Thu, Nov 12, 4:00–4:30 PM EST\n- Thu, Nov 12, 1:00–1:30 PM EST"
    unclear = msg(JORDAN, seattle, "Thursday at 1pm works for me.")
    result = run_agreement([offer, unclear], "2026-11-12T16:00:00-05:00", 1)
    assert not result.passed and "could mean more than one" in details(result)
