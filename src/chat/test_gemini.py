"""The Gemini client (gemini.py) without the network: conversion to and from the SDK's
types, the config, retries and error kinds."""

import httpx
import pytest
from google.genai import errors, types

import gemini
from gemini import MAX_ATTEMPTS, RETRY_WAITS, GeminiClient, GeminiError, ToolCall, to_contents, to_turn
from tools import DECLARATIONS


def response(parts, usage=None):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=parts))],
        usage_metadata=usage or types.GenerateContentResponseUsageMetadata(
            prompt_token_count=10, candidates_token_count=3, thoughts_token_count=2))


def test_to_turn_reads_text_and_calls_and_skips_thoughts():
    turn = to_turn(response([types.Part(text="thinking...", thought=True), types.Part(text="Hello"),
                             types.Part(function_call=types.FunctionCall(id="1", name="list_events",
                                                                         args={"start_date": "2026-12-03"}))]))
    assert turn.text == "Hello" and turn.calls == [ToolCall("list_events", {"start_date": "2026-12-03"}, "1")]
    assert turn.usage == {"input_tokens": 10, "output_tokens": 3, "thinking_tokens": 2}
    assert turn.raw.role == "model"
    empty = to_turn(types.GenerateContentResponse(candidates=[]))
    assert empty.text == "" and empty.calls == [] and empty.usage["input_tokens"] == 0


def test_to_contents_builds_each_kind_of_turn():
    raw = types.Content(role="model", parts=[types.Part(text="kept as is")])
    call = ToolCall("scheduling_threads", {}, "c1")
    contents = to_contents([
        {"role": "user", "text": "hi"},
        {"role": "model", "text": "hello"},
        {"role": "model", "calls": [call], "raw": None},
        {"role": "tool", "results": [(call, {"count": 0})]},
        {"role": "model", "text": "x", "raw": raw},
    ])
    assert [c.role for c in contents] == ["user", "model", "model", "user", "model"]
    assert contents[2].parts[0].function_call.name == "scheduling_threads"
    assert contents[3].parts[0].function_response.response == {"count": 0}
    assert contents[3].parts[0].function_response.id == "c1"
    assert contents[4] is raw


def test_config_declares_tools_and_can_turn_calls_off():
    client = GeminiClient("m", "p", "global", thinking_budget=64)
    config = client.config("system", [DECLARATIONS["list_events"]])
    assert config.tools[0].function_declarations[0].name == "list_events"
    assert config.automatic_function_calling.disable is True and config.tool_config is None
    assert config.thinking_config.thinking_budget == 64
    off = client.config("system", [DECLARATIONS["list_events"]], allow_calls=False)
    assert off.tool_config.function_calling_config.mode == "NONE"
    assert GeminiClient("m", "p", "global").config("s", []).tools is None


class FakeModels:
    def __init__(self, *script):
        self.script = list(script)
        self.calls = 0

    def generate_content(self, model, contents, config):
        item = self.script[self.calls]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        return item


def client_with(*script):
    client = GeminiClient("m", "p", "global", sleep=lambda s: None)
    client._client = type("C", (), {"models": FakeModels(*script)})()
    return client


def api_error(code):
    return errors.APIError(code, {"error": {"message": "x", "status": "X"}})


def test_chat_returns_a_turn():
    turn = client_with(response([types.Part(text="ok")])).chat("s", [{"role": "user", "text": "hi"}], [])
    assert turn.text == "ok"


def test_a_transient_error_is_retried_with_growing_waits():
    client = client_with(api_error(429), api_error(503), response([types.Part(text="ok")]))
    waits = []
    client.sleep = waits.append
    assert client.chat("s", [{"role": "user", "text": "hi"}], []).text == "ok"
    assert waits == [2, 4]
    failing = [httpx.ConnectError("x")] * MAX_ATTEMPTS
    client = client_with(*failing)
    with pytest.raises(GeminiError) as raised:
        client.chat("s", [{"role": "user", "text": "hi"}], [])
    assert raised.value.kind == "unreachable"
    assert client._client.models.calls == MAX_ATTEMPTS == len(RETRY_WAITS) + 1


def test_a_timeout_is_retried_at_once():
    client = client_with(httpx.ReadTimeout("slow"), response([types.Part(text="ok")]))
    waits = []
    client.sleep = waits.append
    assert client.chat("s", [{"role": "user", "text": "hi"}], []).text == "ok"
    assert waits == []  # no wait after a timeout: only rate limits and server errors back off
    assert gemini.CALL_TIMEOUT_MS == 15_000


@pytest.mark.parametrize("error, kind", [(api_error(429), "rate_limited"), (api_error(400), "api_error"),
                                         (ValueError("x"), "unreachable")])
def test_error_kinds(error, kind):
    with pytest.raises(GeminiError) as raised:
        client_with(*[error] * MAX_ATTEMPTS).chat("s", [{"role": "user", "text": "hi"}], [])
    assert raised.value.kind == kind


def test_no_project_and_client_errors(monkeypatch):
    with pytest.raises(GeminiError) as raised:
        GeminiClient("m", None, "global").client()
    assert raised.value.kind == "no_project"

    def broken(**kwargs):
        raise RuntimeError("no credentials")
    monkeypatch.setattr(gemini.genai, "Client", broken)
    with pytest.raises(GeminiError) as raised:
        GeminiClient("m", "p", "global").client()
    assert raised.value.kind == "client_error"
