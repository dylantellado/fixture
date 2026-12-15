"""Calls to the Fixture chat service (src/chat), which answers questions about a
schedule with tools that code runs (README.md, Data contract → Chat).

All HTTP calls to the chat service live here, so tests can replace them with fakes.
The conversation, emails and events go out in the request body only; they are
never logged here.
"""

import os

import httpx

# Where the chat service runs. Docker sets CHAT_URL=http://chat:8005.
CHAT_URL = os.environ.get("CHAT_URL", "http://localhost:8005")

# Up to 2 tool rounds of Gemini, a grounding retry, and maybe an api search: allow two minutes.
CHAT_TIMEOUT = 120


class ChatUnavailable(Exception):
    """The chat service couldn't be reached, or it (or Gemini, or the api behind it) is down (5xx)."""


class ChatBusy(ChatUnavailable):
    """Gemini is rate limited for now (the chat service sent 503 with Retry-After): try again shortly."""


class ChatError(Exception):
    """The chat service refused the request (e.g. 422: it didn't match the contract)."""

    def __init__(self, status_code: int):
        super().__init__(f"chat service returned {status_code}")
        self.status_code = status_code


def chat(payload: dict) -> dict:
    """POST /chat. Returns {"reply", "sources", "tools_used", "grounded"}.

    Raises ChatBusy (Gemini rate limited; a kind of ChatUnavailable), ChatUnavailable (can't connect, timed out, 5xx, not JSON) or ChatError (other errors).
    """
    try:
        response = httpx.post(f"{CHAT_URL}/chat", json=payload, timeout=CHAT_TIMEOUT)
    except httpx.HTTPError as e:
        raise ChatUnavailable(type(e).__name__) from e
    if response.status_code == 503 and response.headers.get("retry-after"):
        raise ChatBusy("chat model is rate limited")
    if response.status_code >= 500:
        raise ChatUnavailable(f"chat service returned {response.status_code}")
    if response.status_code != 200:
        raise ChatError(response.status_code)
    try:
        return response.json()
    except ValueError as e:
        raise ChatUnavailable("chat answer is not JSON") from e
