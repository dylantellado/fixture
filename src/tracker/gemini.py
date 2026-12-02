"""Call Gemini on Vertex AI for structured JSON.

Same approach as src/drafter/gemini.py (services don't import from each other):
application-default credentials, the client created on first use, and errors
that say what kind of failure it was without any request text. One difference:
this client makes exactly one call. The pipeline decides on the one retry the
tracker allows (a transient API error or an unparseable answer), so the total
is never more than two calls per thread.
"""

import json

import httpx
from google import genai
from google.genai import errors, types

TRANSIENT_CODES = {408, 429, 500, 502, 503, 504}
CALL_TIMEOUT_MS = 45_000


class GeminiError(Exception):
    """Gemini couldn't give a valid answer. kind is a short name for logs and the response:
    no_project, client_error, rate_limited, api_error, unreachable, invalid_answer.
    transient: a retry may succeed (rate limits, server errors, network)."""

    def __init__(self, message: str, kind: str = "error", code: int | None = None, transient: bool = False):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.transient = transient


class GeminiClient:
    """generate_json(system, user, schema, temperature) -> (answer dict, usage dict)."""

    def __init__(self, model: str, project: str | None, location: str, thinking_budget: int | None = None):
        self.model = model
        self.project = project
        self.location = location
        self.thinking_budget = thinking_budget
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

    def generate_json(self, system: str, user: str, schema: dict, temperature: float) -> tuple[dict, dict]:
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
            response_mime_type="application/json",
            response_schema=schema,
            thinking_config=(types.ThinkingConfig(thinking_budget=self.thinking_budget)
                             if self.thinking_budget is not None else None),
        )
        client = self.client()
        try:
            response = client.models.generate_content(model=self.model, contents=user, config=config)
        except errors.APIError as error:
            transient = error.code in TRANSIENT_CODES
            if error.code == 429:
                raise GeminiError("Gemini is rate limited", kind="rate_limited", code=429, transient=True) from error
            raise GeminiError(f"Gemini returned an error ({error.code})", kind="api_error", code=error.code,
                              transient=transient) from error
        except (httpx.TransportError, ConnectionError, TimeoutError) as error:
            raise GeminiError(f"couldn't reach Gemini ({type(error).__name__})", kind="unreachable",
                              transient=True) from error
        except Exception as error:
            raise GeminiError(f"couldn't reach Gemini ({type(error).__name__})", kind="unreachable") from error

        try:
            answer = json.loads(response.text or "")
            if not isinstance(answer, dict):
                raise ValueError("answer is not a JSON object")
        except (ValueError, TypeError) as error:
            raise GeminiError("Gemini's answer was not valid JSON", kind="invalid_answer") from error

        usage = response.usage_metadata
        return answer, {
            "input_tokens": (usage and usage.prompt_token_count) or 0,
            "output_tokens": (usage and usage.candidates_token_count) or 0,
            "thinking_tokens": (usage and usage.thoughts_token_count) or 0,
        }
