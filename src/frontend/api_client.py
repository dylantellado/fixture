"""Calls to the Fixture API (src/api): its health and the indexed demo mailboxes.

The chat service searches the API itself; the web app only lists mailboxes (chat and /about).

All HTTP calls to the API live here, so main.py never deals with httpx and
tests can replace these functions with fakes.
"""

import os
from datetime import datetime

import httpx

# Where the API runs. Docker sets API_URL=http://api:8000.
API_URL = os.environ.get("API_URL", "http://localhost:8000")

# Seconds to wait for the API.
USERS_TIMEOUT = 5

# The six labels from the Data contract, with readable names (dashboard labels, auto-drafts, tracking).
LABELS = {
    "new_request": "New request",
    "proposed_times": "Proposed times",
    "acceptance": "Acceptance",
    "reschedule": "Reschedule",
    "assistant_handoff": "Assistant handoff",
    "none": "Not scheduling",
}


class ApiUnavailable(Exception):
    """The API (or the database behind it) couldn't be reached."""


class UnknownUser(Exception):
    """The API doesn't know this user_id (400)."""


class ApiError(Exception):
    """Any other error response from the API."""


def _request(method: str, path: str, timeout: float, **kwargs) -> httpx.Response:
    """Send one request to the API, turning failures into the exceptions above."""
    try:
        response = httpx.request(method, f"{API_URL}{path}", timeout=timeout, **kwargs)
    except httpx.HTTPError as e:  # couldn't connect, timed out, ...
        raise ApiUnavailable(str(e)) from e
    if response.status_code == 400:
        raise UnknownUser()
    if response.status_code >= 500:  # e.g. 503 when ChromaDB is down
        raise ApiUnavailable(f"API returned {response.status_code}")
    if response.status_code != 200:
        raise ApiError(f"API returned {response.status_code}")
    return response


def list_users() -> list[dict]:
    """GET /users: the demo users that have indexed messages."""
    return _request("GET", "/users", USERS_TIMEOUT).json()


def is_healthy() -> bool:
    """GET /health: is the API up? (It doesn't check ChromaDB; list_users does.)"""
    try:
        return _request("GET", "/health", USERS_TIMEOUT).json().get("status") == "ok"
    except (ApiUnavailable, ApiError, UnknownUser):
        return False


# --- Formatting for the page ---


def readable_date(timestamp: str) -> str:
    """'2026-10-13T09:12:00-04:00' -> 'Tue, Oct 13, 2026 · 9:12 AM', in the message's own time zone."""
    try:
        when = datetime.fromisoformat(timestamp)
    except ValueError:
        return timestamp  # show it as-is rather than fail
    return f"{when:%a}, {when:%b} {when.day}, {when.year} · {when.hour % 12 or 12}:{when:%M} {when:%p}"


def format_user(user: dict) -> dict:
    """Add a readable 'indexed' time to a user from GET /users.

    rag records indexed_at in UTC, so the time is labeled UTC.
    """
    indexed_at = user.get("indexed_at", "")
    return {**user, "indexed": f"{readable_date(indexed_at)} UTC" if indexed_at else ""}
