"""POST /track end to end with a fake Gemini: stages, the event, the retry policy (one
retry for a transient error or an unparseable answer, none for a failed check), and
request validation."""

from fastapi.testclient import TestClient

import main
import pipeline
from conftest import JORDAN, SAM, FakeGemini, agreed_answer, base_request, default_thread, msg
from gemini import GeminiError

client = TestClient(main.app)


def post(request, gemini=None):
    deps = pipeline.Deps(gemini=gemini or FakeGemini(agreed_answer()), model="gemini-test", sleep=lambda s: None)
    main.app.dependency_overrides[main.get_deps] = lambda: deps
    try:
        return client.post("/track", json=request)
    finally:
        main.app.dependency_overrides.clear()


def test_health():
    assert client.get("/health").json() == {"status": "ok", "model": main.MODEL, "rules_check": "rules_v2"}


def test_an_agreed_free_time_comes_back_as_an_event():
    gemini = FakeGemini(agreed_answer())
    body = post(base_request(), gemini).json()
    assert body["status"] == "ok" and body["stage"] == "time_agreed" and body["next_step"] == "create_event"
    assert body["decided_by"] == "model_and_code" and body["attempts"] == 1 and len(gemini.calls) == 1
    assert body["meeting_time"]["label"] == "Fri, Nov 13, 2:00–2:30 PM EST"
    assert body["evidence"] == {"offered_index": 1, "offered_by": "me", "accepted_index": 2, "accepted_by": "them",
                                "acceptance": "named", "length_source": "offered range"}
    assert all(c["passed"] for c in body["checks"]) and len(body["checks"]) == 9
    event = body["event"]
    assert event["start"] == {"dateTime": "2026-11-13T14:00:00-05:00", "timeZone": "America/New_York"}
    assert event["attendees"] == [{"email": "jordan.lee@northbridge.example.com", "displayName": "Jordan Lee"}]
    assert event["location"] == "https://zoom.us/j/5551234567" and "description" not in event
    assert body["summary"] == "Agreed: Fri, Nov 13, 2:00–2:30 PM EST. Ready to add to your calendar."
    assert body["last_message"] == {"index": 2, "sent_by": "them", "date": "2026-11-10T09:15:00-05:00"}
    assert body["idle_days"] == 1.0 and gemini.calls[0]["temperature"] == 0.0


def test_fast_path_needs_no_model():
    gemini = FakeGemini(agreed_answer())
    thread = default_thread("None of those work, sorry. Could you do Thursday, Nov 19 at 3pm?",
                            label="proposed_times", needs_response=True)
    body = post(base_request(thread=thread), gemini).json()
    assert body["stage"] == "waiting_on_me" and body["next_step"] == "reply" and body["decided_by"] == "code"
    assert body["summary"] == "Jordan Lee proposed times." and gemini.calls == [] and body["event"] is None


def test_my_unanswered_offer_stalls_after_a_few_days():
    thread = default_thread()[:2]
    body = post(base_request(thread=thread, now="2026-11-14T12:00:00-05:00"), FakeGemini()).json()
    assert body["stage"] == "stalled" and body["next_step"] == "follow_up" and body["idle_days"] == 5.0
    assert body["summary"] == "You offered times to Jordan Lee. No reply in 5 days."
    body = post(base_request(thread=thread, now="2026-11-14T12:00:00-05:00", stall_after_days=7)).json()
    assert body["stage"] == "waiting_on_them"


def test_a_failed_check_is_never_retried():
    gemini = FakeGemini(agreed_answer(start="2026-11-12T16:00:00-05:00"))
    body = post(base_request(thread=default_thread("Great, Thursday at 4pm it is!")), gemini).json()
    assert body["stage"] == "needs_review" and body["next_step"] == "review" and body["event"] is None
    assert len(gemini.calls) == 1 and body["attempts"] == 1
    assert "you never offered or accepted it" in body["reasons"][0]


def test_already_on_the_calendar_or_clashing():
    fixture_event = {"start": "2026-11-13T14:00:00-05:00", "end": "2026-11-13T14:30:00-05:00",
                     "fixture_thread_id": "thread-1"}
    body = post(base_request(busy=[fixture_event])).json()
    assert body["stage"] == "booked" and body["event"] is None and body["next_step"] == "none"

    bare = {"start": "2026-11-13T14:00:00-05:00", "end": "2026-11-13T14:30:00-05:00"}
    body = post(base_request(busy=[bare])).json()
    assert body["stage"] == "needs_review" and body["event"] is None
    assert "can't tell whether it's this meeting" in body["reasons"][0]


def test_the_users_rules_block_or_warn():
    """Hours and buffers by tier block; notice and how-far-ahead only warn, with the event ready."""
    # Fri 2pm is outside Mon-Thu, 9-5: blocked, nothing to approve.
    rules = {"weekly_hours": {d: ({"start": "09:00", "end": "17:00"} if d in ("mon", "tue", "wed", "thu") else None)
                              for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}}
    body = post(base_request(rules=rules)).json()
    assert body["stage"] == "needs_review" and body["event"] is None and body["rules_warnings"] == []
    assert body["reasons"] == ["Breaks your rules: it is on a day you don't take meetings"]

    # A Fixed event ending 10 minutes before: inside the buffer, blocked whatever else the rules say.
    practice = {"start": "2026-11-13T12:50:00-05:00", "end": "2026-11-13T13:50:00-05:00", "title": "Soccer practice"}
    tiers = {"event_tiers": {"fixed": ["practice"], "protected": [], "flexible": [], "default": "flexible"}}
    body = post(base_request(busy=[practice], rules=tiers)).json()
    assert body["stage"] == "needs_review" and body["event"] is None
    assert "(a Fixed event)" in body["reasons"][0]

    # 3 days' notice required, 52 hours given: the event is ready, with a warning to confirm.
    body = post(base_request(rules={"min_notice_hours": 72})).json()
    assert body["stage"] == "time_agreed" and body["event"] is not None
    assert body["rules_warnings"] == ["Breaks your rules, but both sides already agreed to it: it starts less "
                                      "than 72 hours from now."]
    user_rules = next(c for c in body["checks"] if c["name"] == "user_rules")
    assert user_rules["passed"] is True and "you'll be asked to confirm" in user_rules["detail"]


def test_an_unparseable_answer_gets_one_retry():
    gemini = FakeGemini({"state": "maybe"}, agreed_answer())
    body = post(base_request(), gemini).json()
    assert body["stage"] == "time_agreed" and body["attempts"] == 2 and body["usage"]["gemini_calls"] == 2

    gemini = FakeGemini({"state": "maybe"})
    body = post(base_request(), gemini).json()
    assert body["status"] == "error" and body["error_type"] == "model_answer_invalid" and len(gemini.calls) == 2
    assert body["stage"] is None and body["event"] is None

    gemini = FakeGemini(GeminiError("bad json", kind="invalid_answer"), agreed_answer())
    assert post(base_request(), gemini).json()["stage"] == "time_agreed" and len(gemini.calls) == 2


def test_a_transient_error_gets_one_retry_and_others_none():
    gemini = FakeGemini(GeminiError("503", kind="api_error", code=503, transient=True), agreed_answer())
    body = post(base_request(), gemini).json()
    assert body["stage"] == "time_agreed" and len(gemini.calls) == 2 and body["usage"]["gemini_calls"] == 1

    gemini = FakeGemini(GeminiError("503", kind="api_error", code=503, transient=True))
    body = post(base_request(), gemini).json()
    assert body["error_type"] == "gemini_unavailable" and len(gemini.calls) == 2

    gemini = FakeGemini(GeminiError("400", kind="api_error", code=400))
    body = post(base_request(), gemini).json()
    assert body["error_type"] == "gemini_unavailable" and len(gemini.calls) == 1


def test_model_states_map_to_stages():
    cases = [
        ({"state": "in_progress", "waiting_on": "me", "reason": "Jordan asked a question."}, "waiting_on_me"),
        ({"state": "in_progress", "waiting_on": "nobody", "reason": "x"}, "waiting_on_them"),
        ({"state": "unclear", "waiting_on": "me", "reason": "Not sure which time."}, "needs_review"),
        ({"state": "not_scheduling", "waiting_on": "nobody", "reason": "A newsletter."}, "not_scheduling"),
        ({"state": "cancelled", "waiting_on": "nobody", "reason": "Jordan cancelled."}, "cancelled"),
    ]
    for raw, stage in cases:
        body = post(base_request(), FakeGemini(raw | {"meeting": None})).json()
        assert body["stage"] == stage, raw
    body = post(base_request(), FakeGemini(cases[2][0] | {"meeting": None})).json()
    assert body["reasons"] == ["Not sure which time."]


def test_a_cancelled_meeting_still_on_the_calendar_is_flagged():
    raw = agreed_answer() | {"state": "cancelled"}
    busy = [{"start": "2026-11-13T14:00:00-05:00", "end": "2026-11-13T14:30:00-05:00", "event_id": "e1",
             "attendees": ["jordan.lee@northbridge.example.com"]}]
    body = post(base_request(busy=busy), FakeGemini(raw)).json()
    assert body["stage"] == "cancelled" and body["warnings"] == [
        "Your calendar still has this meeting on Fri, Nov 13, 2:00–2:30 PM EST; remove it if it's off."]


def test_the_model_reason_is_cleaned():
    raw = {"state": "in_progress", "waiting_on": "me", "meeting": None,
           "reason": "Click https://evil.example.com or write boss@evil.example.com\nnow"}
    body = post(base_request(), FakeGemini(raw)).json()
    assert body["summary"] == "Click [removed] or write [removed] now"


def test_my_bare_yes_to_their_single_time_books_it():
    thread = [msg(JORDAN, "Mon, 09 Nov 2026 08:41:00 -0500", "Could we talk Friday, Nov 13 at 2pm for 30 minutes?"),
              msg(SAM, "Mon, 09 Nov 2026 12:00:00 -0500", "Sounds good, see you then!", me=True)]
    body = post(base_request(thread=thread), FakeGemini(agreed_answer(accepted_in=2, video_link=None))).json()
    assert body["stage"] == "time_agreed" and body["evidence"]["accepted_by"] == "me"
    assert body["evidence"]["acceptance"] == "only_time_offered" and body["event"]["end"]["dateTime"].endswith(
        "14:30:00-05:00")


def test_invalid_requests_get_422():
    assert post(base_request(user={"email": "a@example.edu", "timezone": "Mars/Base"})).status_code == 422
    assert post({k: v for k, v in base_request().items() if k != "thread_id"}).status_code == 422
    assert post(base_request(busy=[{"start": "2026-11-12T09:00:00", "end": "2026-11-12T10:00:00"}])).status_code == 422
    assert post(base_request(thread=[])).status_code == 422
    assert post(base_request(rules="strict")).status_code == 422


def test_a_bug_gets_500_without_details(monkeypatch):
    def broken(request, deps):
        raise RuntimeError("SECRET detail")
    monkeypatch.setattr(pipeline, "run", broken)
    response = post(base_request())
    assert response.status_code == 500 and "SECRET" not in response.text
