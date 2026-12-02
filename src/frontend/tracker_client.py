"""Calls to the Fixture tracker (src/tracker), which says where one scheduling thread
stands and, when both sides agreed on a time, returns a ready-to-create event.

All HTTP calls to the tracker live here, so tests can replace them with fakes.
The tracker never writes to Gmail or Calendar; the web app creates an event only
after the user approves it (calendar_writer.py). Email text goes out in the
request body only; it is never logged here.
"""

import os

import httpx

# Where the tracker runs. Docker sets TRACKER_URL=http://tracker:8004.
TRACKER_URL = os.environ.get("TRACKER_URL", "http://localhost:8004")

# One Gemini call, maybe a retry (45 s each at worst): allow two and a half minutes.
TRACK_TIMEOUT = 150
HEALTH_TIMEOUT = 5


class TrackerUnavailable(Exception):
    """The tracker couldn't be reached or answered with an HTTP error."""


def track(payload: dict) -> dict:
    """POST /track. Returns the tracker's response (it has a "status"). Raises TrackerUnavailable."""
    try:
        response = httpx.post(f"{TRACKER_URL}/track", json=payload, timeout=TRACK_TIMEOUT)
    except httpx.HTTPError as e:
        raise TrackerUnavailable(type(e).__name__) from e
    if response.status_code != 200:
        raise TrackerUnavailable(f"tracker returned {response.status_code}")
    try:
        return response.json()
    except ValueError as e:
        raise TrackerUnavailable("tracker answer is not JSON") from e


def health() -> dict:
    """GET /health: {"status", "model", "rules_check"}. Raises TrackerUnavailable."""
    try:
        response = httpx.get(f"{TRACKER_URL}/health", timeout=HEALTH_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except (httpx.HTTPError, ValueError) as e:
        raise TrackerUnavailable(type(e).__name__) from e
