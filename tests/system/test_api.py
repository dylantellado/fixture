"""Integration tests for the api's HTTP contract, against the running container and a real ChromaDB.

These run in CI on every pull request (the system-test job), against the stack Docker Compose
exposes on localhost. They follow the README's Data contract ("API"): GET /health, GET /users and
POST /search. CI has no Google Cloud credentials, so no test embeds a query: every /search request
here is refused (bad input, or a user with no collection) before Vertex AI would be called.

To show that /users really reads ChromaDB, one test creates a collection the way the rag job names
them (messages_<user_id>, with the user's name in its metadata) straight through ChromaDB's HTTP
API, checks the api lists it, and deletes it again.
"""

import os
import uuid

import httpx
import pytest

API = os.environ.get("API_URL", "http://localhost:8000")
CHROMA = os.environ.get("CHROMA_URL", "http://localhost:8001")
COLLECTIONS = f"{CHROMA}/api/v2/tenants/default_tenant/databases/default_database/collections"


def search(body) -> httpx.Response:
    return httpx.post(f"{API}/search", json=body, timeout=10)


# --- The contract: exactly these endpoints ----------------------------------------------------

def test_openapi_lists_the_contract_endpoints():
    paths = httpx.get(f"{API}/openapi.json", timeout=10).json()["paths"]
    assert set(paths) == {"/health", "/users", "/search"}
    assert "get" in paths["/health"] and "get" in paths["/users"] and "post" in paths["/search"]


def test_health_is_exactly_ok():
    response = httpx.get(f"{API}/health", timeout=10)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_users_is_a_list_of_user_objects():
    users = httpx.get(f"{API}/users", timeout=10).json()
    assert isinstance(users, list)
    for user in users:  # empty in CI (no rag job); the indexed demo users elsewhere
        assert set(user) == {"user_id", "name", "indexed_at"}


# --- api -> ChromaDB, for real -----------------------------------------------------------------

@pytest.fixture
def seeded_collections():
    """A messages_<id> collection like rag makes, and one that isn't the api's; deleted afterwards."""
    suffix = uuid.uuid4().hex[:8]
    ours, other = f"messages_systest_{suffix}", f"notes_systest_{suffix}"
    for name, metadata in ((ours, {"user_name": "System Test", "indexed_at": "2026-12-11T00:00:00+00:00"}),
                           (other, {"user_name": "Not A Mailbox"})):
        response = httpx.post(COLLECTIONS, json={"name": name, "metadata": metadata}, timeout=10)
        assert response.status_code == 200, response.text
    yield ours.removeprefix("messages_")
    for name in (ours, other):
        httpx.delete(f"{COLLECTIONS}/{name}", timeout=10)


def test_users_lists_a_collection_rag_would_make(seeded_collections):
    users = {u["user_id"]: u for u in httpx.get(f"{API}/users", timeout=10).json()}
    assert users[seeded_collections] == {"user_id": seeded_collections, "name": "System Test",
                                         "indexed_at": "2026-12-11T00:00:00+00:00"}
    assert not any(u["name"] == "Not A Mailbox" for u in users.values())  # only messages_* collections


def test_users_list_is_sorted_by_user_id(seeded_collections):
    ids = [u["user_id"] for u in httpx.get(f"{API}/users", timeout=10).json()]
    assert ids == sorted(ids)


# --- POST /search refuses bad requests before any model call -----------------------------------

def test_search_for_a_user_with_no_collection_is_400():
    response = search({"user_id": f"nobody_{uuid.uuid4().hex[:8]}", "query": "when do we meet?"})
    assert response.status_code == 400
    assert response.json() == {"detail": "unknown user"}


@pytest.mark.parametrize("user_id", ["../user_01", "USER_01", "user 01", ""])
def test_search_with_a_malformed_user_id_is_the_same_400(user_id):
    # A malformed id must look exactly like an unknown one: no hint about which mailboxes exist.
    response = search({"user_id": user_id, "query": "when do we meet?"})
    assert response.status_code == 400
    assert response.json() == {"detail": "unknown user"}


@pytest.mark.parametrize("body", [
    {"user_id": "user_01", "query": "   "},                      # blank query
    {"user_id": "user_01", "query": "meet", "k": 0},             # k below 1
    {"user_id": "user_01", "query": "meet", "k": 21},            # k above 20
    {"user_id": "user_01", "query": "meet", "label": "urgent"},  # not one of the six labels
    {"query": "meet"},                                           # no user_id
    {"user_id": "user_01"},                                      # no query
], ids=["blank-query", "k-0", "k-21", "unknown-label", "no-user", "no-query"])
def test_search_rejects_invalid_requests_with_422(body):
    assert search(body).status_code == 422


def test_search_rejects_a_non_json_body():
    response = httpx.post(f"{API}/search", content=b"user_id=user_01", timeout=10,
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 422
