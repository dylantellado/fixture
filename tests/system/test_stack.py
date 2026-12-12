"""System tests: the running stack, checked over HTTP the way a browser or another service sees it.

Start the stack first (from the repo root), then run `uv run pytest` here:

    docker compose up --build --detach --wait --no-deps chromadb api classifier drafter tracker chat frontend

CI does exactly this (.github/workflows/ci.yml). These tests need no Google login and never call
Gemini or Vertex AI, so they only use paths that don't reach a model: health checks, the
container-to-container links, sign-in protection, the drafter's rules checks and the chat's
request validation.
Set FRONTEND_URL, API_URL, CLASSIFIER_URL, DRAFTER_URL, TRACKER_URL, CHAT_URL or CHROMA_URL to test another host.

The api's own integration tests (its HTTP contract against a real ChromaDB) are in test_api.py.
"""

import os
import time

import httpx
import pytest

FRONTEND = os.environ.get("FRONTEND_URL", "http://localhost:8501")
API = os.environ.get("API_URL", "http://localhost:8000")
CLASSIFIER = os.environ.get("CLASSIFIER_URL", "http://localhost:8002")
DRAFTER = os.environ.get("DRAFTER_URL", "http://localhost:8003")
TRACKER = os.environ.get("TRACKER_URL", "http://localhost:8004")
CHAT = os.environ.get("CHAT_URL", "http://localhost:8005")
CHROMA = os.environ.get("CHROMA_URL", "http://localhost:8001")


def get(url: str, **kwargs) -> httpx.Response:
    """GET, retrying a dropped connection twice: a container that just turned healthy can still
    reset its first connection. A wrong answer is never retried."""
    for attempt in range(3):
        try:
            return httpx.get(url, timeout=10, **kwargs)
        except httpx.TransportError:
            if attempt == 2:
                raise
            time.sleep(2)


# --- Every service is up -------------------------------------------------------------------

@pytest.mark.parametrize("base", [FRONTEND, API, CLASSIFIER, DRAFTER, TRACKER, CHAT],
                         ids=["frontend", "api", "classifier", "drafter", "tracker", "chat"])
def test_service_health(base):
    response = get(f"{base}/health")
    assert response.status_code == 200
    assert response.json()  # a JSON body, not an error page


def test_chromadb_heartbeat():
    assert get(f"{CHROMA}/api/v2/heartbeat").status_code == 200


# --- Services reach each other inside Docker -------------------------------------------------

def test_api_reaches_chromadb():
    # /users lists ChromaDB collections, so a 200 means api -> chromadb works.
    # CI doesn't run the rag job, so the list may be empty there.
    response = get(f"{API}/users")
    assert response.status_code == 200
    assert isinstance(response.json(), (list, dict))


def test_about_page_shows_api_and_database_up():
    # The frontend calls the api, which calls ChromaDB: one page checks the whole chain.
    response = get(f"{FRONTEND}/about")
    assert response.status_code == 200
    assert "API and database up" in response.text


def test_chat_page_loads_without_sign_in():
    # The demo chat lists the api's mailboxes (frontend -> api -> ChromaDB); empty in CI.
    response = get(f"{FRONTEND}/chat")
    assert response.status_code == 200
    assert "Traceback" not in response.text  # errors are shown as friendly messages


def test_old_search_page_opens_the_chat():
    response = get(f"{FRONTEND}/search", follow_redirects=False)
    assert response.status_code == 308 and response.headers["location"] == "/chat"


# --- Signed-out users see no one's data ------------------------------------------------------

def test_dashboard_asks_signed_out_user_to_sign_in():
    response = get(f"{FRONTEND}/")
    assert response.status_code == 200
    assert "Sign in" in response.text


def test_settings_redirect_signed_out_user():
    response = get(f"{FRONTEND}/settings", follow_redirects=False)
    assert response.status_code in (302, 303, 307)
    assert response.headers["location"] == "/"


def test_draft_reply_refuses_signed_out_user():
    response = httpx.post(f"{FRONTEND}/api/draft-reply", json={"message_id": "abc123", "thread_id": "abc123"},
                          timeout=10)
    assert response.status_code == 401


def test_calendar_routes_refuse_signed_out_user():
    # Review and approve are the only path to a calendar write: no sign-in, no event.
    thread = {"thread_id": "abc123"}
    review = httpx.post(f"{FRONTEND}/api/tracking/review", json=thread, timeout=10)
    approve = httpx.post(f"{FRONTEND}/api/tracking/approve", json={**thread, "fingerprint": "0" * 64}, timeout=10)
    assert review.status_code == 401
    assert approve.status_code == 401


# --- The drafter's rules checks (what the settings page relies on) ---------------------------

def test_default_rules_are_valid():
    defaults = get(f"{DRAFTER}/rules/defaults").json()
    rules = {key: value for key, value in defaults["rules"].items() if key != "version"}
    result = httpx.post(f"{DRAFTER}/rules/validate", json={"rules": rules}, timeout=10).json()
    assert result["valid"] is True, result["errors"]


@pytest.mark.parametrize("field", ["buffer_minutes", "min_notice_hours", "horizon_days"])
def test_out_of_range_rules_are_rejected(field):
    result = httpx.post(f"{DRAFTER}/rules/validate", json={"rules": {field: 100_000}}, timeout=10).json()
    assert result["valid"] is False
    assert any(field in error["field"] for error in result["errors"])


# --- The chat refuses bad input before any model call ----------------------------------------

def test_chat_rejects_an_invalid_request():
    # No messages and an unknown mode: 422 from validation, so Gemini is never called (CI has no credentials).
    response = httpx.post(f"{CHAT}/chat", json={"mode": "chat", "messages": []}, timeout=10)
    assert response.status_code == 422
