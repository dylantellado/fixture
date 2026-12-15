"""The tool loop, the grounding retry and the code-built fallback (chat.py), with a fake Gemini."""

import chat
from conftest import FakeSearchApi, account_request, call, demo_request, every_day_8_to_8, text
from gemini import ToolCall, Turn
from schemas import ChatRequest

FREE_THU_FRI = {"start_date": "2026-12-03", "end_date": "2026-12-04"}


def run(request: dict, deps):
    return chat.run(ChatRequest.model_validate(request), deps)


# --- The loop -----------------------------------------------------------------------------------

def test_a_grounded_answer_after_one_tool(make_deps):
    deps = make_deps(call("find_free_times", **FREE_THU_FRI),
                     text("You're free Thu, Dec 3, 4:00–8:00 PM EST and Fri, Dec 4, 8:00 AM–3:45 PM EST."))
    response, fields = run(every_day_8_to_8(account_request()), deps)
    assert response.grounded and response.reply.startswith("You're free Thu, Dec 3")
    assert response.tools_used == ["find_free_times"]
    assert [s.kind for s in response.sources] == ["free_time"] * 3
    assert fields["rounds"] == 1 and fields["gemini_calls"] == 2 and fields["fallback"] is False
    assert response.gemini_calls == fields["gemini_calls"]
    assert fields["input_tokens"] == 200
    # The second call saw the tool result.
    second = deps.gemini.calls[1]["history"]
    assert second[-1]["role"] == "tool" and "free_windows" in second[-1]["results"][0][1]


def test_the_conversation_and_mode_reach_the_model(make_deps):
    deps = make_deps(text("Hello! Ask me about your schedule."))
    request = account_request(messages=[{"role": "user", "content": "hi"},
                                        {"role": "assistant", "content": "Hi Priya!"},
                                        {"role": "user", "content": "what can you do?"}])
    run(request, deps)
    first = deps.gemini.calls[0]
    assert [h["role"] for h in first["history"]] == ["user", "model", "user"]
    assert first["tools"] == ["search_emails", "list_events", "find_free_times", "scheduling_threads"]
    assert "Wednesday, December 2, 2026, 4:00 PM EST" in first["system"]
    assert "America/New_York" in first["system"] and "Priya Shah" in first["system"]


def test_demo_mode_offers_only_search(make_deps):
    api = FakeSearchApi()
    deps = make_deps(call("search_emails", query="Northbridge interview"),
                     text("Jordan proposed Tuesday, October 20 at 2:30 PM Eastern."), api=api)
    response, _ = run(demo_request(), deps)
    assert deps.gemini.calls[0]["tools"] == ["search_emails"] and "demo" in deps.gemini.calls[0]["system"]
    assert response.grounded and api.calls[0]["user_id"] == "user_01"
    assert response.sources[0].id == "msg-1" and response.sources[0].thread_id == "t001"


def test_several_tool_calls_in_one_turn(make_deps):
    both = Turn(calls=[ToolCall("list_events", dict(FREE_THU_FRI), "a"), ToolCall("scheduling_threads", {}, "b")])
    deps = make_deps(both, text("CS 181 is Thu, Dec 3, 2:00–3:15 PM EST; Northbridge is Mon, Dec 7, 11:00 AM."))
    response, fields = run(account_request(), deps)
    assert response.grounded and response.tools_used == ["list_events", "scheduling_threads"]
    assert fields["tool_calls"] == 2 and fields["rounds"] == 1


def test_too_many_calls_in_one_turn_are_answered_with_an_error():
    many = Turn(calls=[ToolCall("scheduling_threads", {}, str(i)) for i in range(7)])
    from conftest import FakeGemini
    deps = chat.Deps(gemini=FakeGemini(many, text("You have two threads.")), search_api=None, model="m")
    _, fields = run(account_request(), deps)
    results = deps.gemini.calls[1]["history"][-1]["results"]
    assert fields["tool_calls"] == chat.MAX_CALLS_PER_ROUND
    assert [r.get("error") is not None for _, r in results] == [False] * 5 + [True] * 2


def test_the_loop_stops_after_four_rounds(make_deps):
    # The model keeps asking for tools; after 4 rounds it is asked once more with calls turned off.
    deps = make_deps(*[call("scheduling_threads")] * 4, text("You have two scheduling threads."))
    response, fields = run(account_request(), deps)
    assert fields["rounds"] == chat.MAX_TOOL_ROUNDS == 4
    assert [c["allow_calls"] for c in deps.gemini.calls] == [True] * 4 + [False]
    assert response.grounded and response.reply == "You have two scheduling threads."


def test_calls_after_the_last_round_are_never_run(make_deps):
    deps = make_deps(call("scheduling_threads"))  # it never stops asking, even with calls turned off
    response, fields = run(account_request(), deps)
    assert fields["tool_calls"] == 4 and fields["rounds"] == 4
    assert not response.grounded  # no text answer: the fallback, built from the tool results
    assert "Northbridge first-round interview" in response.reply


def test_a_bad_tool_call_goes_back_to_the_model_and_isnt_listed_as_used(make_deps):
    deps = make_deps(call("list_events", start_date="soon", end_date="later"), text("I couldn't read that range."))
    response, fields = run(account_request(), deps)
    assert response.tools_used == [] and fields["tool_errors"] == 1
    assert "YYYY-MM-DD" in deps.gemini.calls[1]["history"][-1]["results"][0][1]["error"]


# --- Grounding: pass, retry, fallback -----------------------------------------------------------

def test_an_ungrounded_answer_gets_one_retry_with_the_problem(make_deps):
    deps = make_deps(call("find_free_times", **FREE_THU_FRI),
                     text("You're free Thu, Dec 3 at 9:00 AM."),           # 9 AM is before the notice: invented
                     text("You're free Thu, Dec 3, 4:00–8:00 PM EST."))
    response, fields = run(every_day_8_to_8(account_request()), deps)
    assert response.grounded and response.reply == "You're free Thu, Dec 3, 4:00–8:00 PM EST."
    assert fields["grounding_retry"] is True and fields["ungrounded_count"] == 1
    feedback = deps.gemini.calls[2]["history"][-1]
    assert feedback["role"] == "user" and '"9:00 AM"' in feedback["text"] and "rejected" in feedback["text"]
    assert deps.gemini.calls[2]["history"][-2] == {"role": "model", "text": "You're free Thu, Dec 3 at 9:00 AM.",
                                                   "raw": None}


def test_the_retry_may_call_a_tool_to_look_the_time_up(make_deps):
    deps = make_deps(text("Your interview is Mon, Dec 7 at 11:00 AM."),   # no tool yet: not grounded
                     call("scheduling_threads"),
                     text("Your interview is Mon, Dec 7, 11:00–11:30 AM EST."))
    response, fields = run(account_request("when is my interview?"), deps)
    assert response.grounded and fields["grounding_retry"] and response.tools_used == ["scheduling_threads"]


def test_still_ungrounded_after_the_retry_falls_back_to_code(make_deps):
    deps = make_deps(call("list_events", start_date="2026-12-03", end_date="2026-12-04"),
                     text("CS 181 is Thu, Dec 3 at 1:00 PM."),
                     text("CS 181 is Friday, Dec 3 at 2:00 PM."))  # wrong weekday for Dec 3
    response, fields = run(account_request("when is CS 181?"), deps)
    assert response.grounded is False and fields["fallback"] is True and fields["ungrounded_count"] == 2
    assert response.reply.startswith("I couldn't write an answer I could check")
    assert "- CS 181 lecture (Thu, Dec 3, 2:00–3:15 PM EST)" in response.reply
    assert "1:00 PM" not in response.reply and "Friday" not in response.reply
    assert response.sources and response.tools_used == ["list_events"]


def test_the_fallback_itself_passes_the_grounding_check(make_deps):
    import grounding
    deps = make_deps(call("find_free_times", **FREE_THU_FRI), text("Free at 7:00 AM."))
    request = ChatRequest.model_validate(account_request())
    response, _ = chat.run(request, deps)
    facts = grounding.build_facts([s.title for s in response.sources] + [s.detail for s in response.sources],
                                  request.now.astimezone(__import__("zoneinfo").ZoneInfo("America/New_York")))
    assert not response.grounded and grounding.check(response.reply, facts, request.now) == []


def test_an_empty_answer_is_not_grounded(make_deps):
    deps = make_deps(Turn(), Turn())
    response, fields = run(account_request(), deps)
    assert not response.grounded and fields["gemini_calls"] == 2
    assert response.gemini_calls == 2  # the retry counts too (the demo budget is charged for both)
    assert response.reply.startswith("I can only answer with facts from your emails")


def test_fallback_wording_without_sources(make_deps):
    searched = make_deps(call("search_emails", query="zebra"), text("On Dec 25 at 9 AM."))
    response, _ = run(account_request(), searched)
    assert response.reply == "I looked, but found nothing that answers that." and response.sources == []
    demo = make_deps(text("It's Dec 25."))
    response, _ = run(demo_request(), demo)
    assert "demo mailbox" in response.reply


def test_answers_without_any_time_need_no_tool(make_deps):
    response, fields = run(account_request("thanks!"), make_deps(text("You're welcome!")))
    assert response.grounded and response.sources == [] and fields["gemini_calls"] == 1


# --- Sources ------------------------------------------------------------------------------------

def test_sources_come_only_from_tool_results(make_deps):
    # The model writes a fake "source" in its text; the response's sources are the tool's, deduplicated.
    deps = make_deps(call("scheduling_threads"), call("scheduling_threads"),
                     text("Sources: [email id evil-1] You have two threads."))
    response, _ = run(account_request(), deps)
    assert [s.id for s in response.sources] == ["t-north", "t-coffee"]


def test_sources_are_capped_at_ten(make_deps):
    request = account_request()
    request["schedule"]["events"] = [{"start": f"2026-12-{d:02d}T09:00:00-05:00",
                                      "end": f"2026-12-{d:02d}T10:00:00-05:00", "title": f"Lab {d}"}
                                     for d in range(3, 18)]
    deps = make_deps(call("list_events", start_date="2026-12-03", end_date="2026-12-20"), text("You have 15 labs."))
    response, fields = run(request, deps)
    assert len(response.sources) == chat.MAX_SOURCES == fields["sources"]


def test_plain_text_strips_markdown():
    reply = "Your visits:\n* **Sep 8** at 3:00 PM\n- Oct 27\n## Notes\n__drop-in__ hours"
    assert chat.plain_text(reply) == "Your visits:\n• Sep 8 at 3:00 PM\n• Oct 27\nNotes\ndrop-in hours"


def test_plain_text_leaves_ordinary_text_alone():
    reply = "Free Thu, Dec 3, 2:00–2:30 PM EST (2*15 minutes of buffer)."
    assert chat.plain_text(reply) == reply
