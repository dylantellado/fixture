"""Call Gemini on Vertex AI with function calling (tools).

Same approach as src/drafter/gemini.py and src/tracker/gemini.py (services don't
import from each other): application-default credentials, the client created on
first use, and errors that say what kind of failure it was without any request text.

The difference: this client doesn't ask for JSON. It sends the conversation and
the tool declarations, and returns a Turn: the text the model wrote and/or the
tool calls it asked for. The chat loop (chat.py) runs the tools in code and calls
again. Automatic function calling is off: the SDK never runs anything by itself.

The conversation is kept in a simple form (list of dicts) so tests never need
the SDK's types:
    {"role": "user", "text": "..."}                     the user's message, or our feedback
    {"role": "model", "text": "...", "raw": Content}    a reply the model wrote
    {"role": "model", "calls": [ToolCall], "raw": Content}   the model asked for tools
    {"role": "tool", "results": [(ToolCall, result dict)]}   what the tools returned
"raw" is the model's own Content, sent back unchanged: Gemini 3 needs its
thought signatures back with the tool calls it made.
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from google import genai
from google.genai import errors, types

log = logging.getLogger("chat")

TRANSIENT_CODES = {408, 429, 500, 502, 503, 504}
# A transient error (rate limit, server error, network) is retried with growing waits: 2, 4, 8 s.
# Vertex AI's shared Gemini quota sends short bursts of 429s; one 1.5 s retry wasn't enough at the demo.
RETRY_WAITS = (2, 4, 8)
MAX_ATTEMPTS = len(RETRY_WAITS) + 1
# Most calls take about 2 s, but a few stall for 10-17 s. Give up on a call after 15 s and send it again
# at once (a timeout isn't a rate limit, so there's no wait): the fresh call is usually fast.
CALL_TIMEOUT_MS = 15_000
TEMPERATURE = 0.2


class GeminiError(Exception):
    """Gemini couldn't answer. kind is a short name for logs: no_project, client_error,
    rate_limited, api_error, unreachable."""

    def __init__(self, message: str, kind: str = "error", code: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.code = code


@dataclass
class ToolCall:
    name: str
    args: dict
    id: str | None = None


@dataclass
class Turn:
    """One answer from the model: text, tool calls, or (rarely) neither."""

    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    raw: Any = None  # the model's Content, sent back as is in the next call
    usage: dict = field(default_factory=dict)


def is_transient(error: Exception) -> bool:
    if isinstance(error, errors.APIError):
        return error.code in TRANSIENT_CODES
    return isinstance(error, (httpx.TransportError, ConnectionError, TimeoutError))


def to_contents(history: list[dict]) -> list[types.Content]:
    """Our conversation form -> the SDK's Content list."""
    contents = []
    for item in history:
        if item.get("raw") is not None:
            contents.append(item["raw"])
        elif item["role"] == "tool":
            parts = [types.Part(function_response=types.FunctionResponse(id=call.id, name=call.name, response=result))
                     for call, result in item["results"]]
            contents.append(types.Content(role="user", parts=parts))
        elif item.get("calls"):
            parts = [types.Part(function_call=types.FunctionCall(id=call.id, name=call.name, args=call.args))
                     for call in item["calls"]]
            contents.append(types.Content(role="model", parts=parts))
        else:
            contents.append(types.Content(role=item["role"], parts=[types.Part(text=item["text"])]))
    return contents


def to_turn(response) -> Turn:
    """The SDK's response -> a Turn. Thought summaries are left out of the text."""
    content = response.candidates[0].content if response.candidates else None
    parts = (content.parts if content else None) or []
    text = "".join(p.text for p in parts if p.text and not p.thought).strip()
    calls = [ToolCall(name=p.function_call.name or "", args=dict(p.function_call.args or {}), id=p.function_call.id)
             for p in parts if p.function_call]
    usage = response.usage_metadata
    return Turn(text=text, calls=calls, raw=content, usage={
        "input_tokens": (usage and usage.prompt_token_count) or 0,
        "output_tokens": (usage and usage.candidates_token_count) or 0,
        "thinking_tokens": (usage and usage.thoughts_token_count) or 0,
    })


class GeminiClient:
    """chat(system, history, tools, allow_calls) -> Turn. tools is a list of declarations
    ({"name", "description", "parameters"}); an empty list offers none. allow_calls=False
    keeps them declared but makes the model answer in text."""

    def __init__(self, model: str, project: str | None, location: str, thinking_budget: int | None = None,
                 sleep=time.sleep):
        self.model = model
        self.project = project
        self.location = location
        self.thinking_budget = thinking_budget
        self.sleep = sleep
        self._client = None  # created on first use, so the service starts without credentials

    def client(self) -> genai.Client:
        if self._client is None:
            if not self.project:
                raise GeminiError("GOOGLE_CLOUD_PROJECT is not set", kind="no_project")
            try:
                self._client = genai.Client(vertexai=True, project=self.project, location=self.location,
                                            http_options=types.HttpOptions(timeout=CALL_TIMEOUT_MS))
            except Exception as error:  # e.g. no application-default credentials
                raise GeminiError(f"can't create the Vertex AI client: {type(error).__name__}",
                                  kind="client_error") from error
        return self._client

    def config(self, system: str, tools: list[dict], allow_calls: bool = True) -> types.GenerateContentConfig:
        declarations = [types.FunctionDeclaration(name=t["name"], description=t["description"],
                                                  parameters_json_schema=t["parameters"]) for t in tools]
        return types.GenerateContentConfig(
            system_instruction=system,
            temperature=TEMPERATURE,
            tools=[types.Tool(function_declarations=declarations)] if declarations else None,
            # We run the tools ourselves (chat.py), never the SDK.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            # allow_calls=False: the tools stay declared but the model must answer in text.
            tool_config=(None if allow_calls or not declarations else types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode="NONE"))),
            thinking_config=(types.ThinkingConfig(thinking_budget=self.thinking_budget)
                             if self.thinking_budget is not None else None),
        )

    def chat(self, system: str, history: list[dict], tools: list[dict], allow_calls: bool = True) -> Turn:
        client = self.client()
        config = self.config(system, tools, allow_calls)
        contents = to_contents(history)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = client.models.generate_content(model=self.model, contents=contents, config=config)
                return to_turn(response)
            except Exception as error:
                if attempt < MAX_ATTEMPTS and is_transient(error):
                    code = getattr(error, "code", None)
                    log.warning("gemini attempt %d failed (%s), retrying", attempt, code or type(error).__name__,
                                extra={"fields": {"event": "gemini_retry", "attempts": attempt, "gemini_code": code,
                                                  "error_type": type(error).__name__}})
                    if not isinstance(error, httpx.TimeoutException):
                        self.sleep(RETRY_WAITS[attempt - 1])
                    continue
                raise _as_gemini_error(error) from error
        raise GeminiError("unreachable", kind="unreachable")  # pragma: no cover (the loop always returns or raises)


def _as_gemini_error(error: Exception) -> GeminiError:
    if isinstance(error, errors.APIError):
        if error.code == 429:
            return GeminiError("Gemini is rate limited", kind="rate_limited", code=429)
        return GeminiError(f"Gemini returned an error ({error.code})", kind="api_error", code=error.code)
    return GeminiError(f"couldn't reach Gemini ({type(error).__name__})", kind="unreachable")
