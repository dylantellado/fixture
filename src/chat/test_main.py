"""The HTTP interface (main.py): validation, health, status codes. Gemini and the api are faked."""

import pytest
from fastapi.testclient import TestClient

import main
from api_client import ApiUnavailable
from conftest import FakeSearchApi, account_request, call, demo_request, text
from gemini import GeminiError

client = TestClient(main.app)


@pytest.fixture
def use(make_deps):
    """use(*script, api=None): POST /chat with these fakes. Returns the deps for inspection."""
    def install(*script, api=None):
        deps = make_deps(*script, api=api)
        main.app.dependency_overrides[main.get_deps] = lambda: deps
        return deps
    yield install
    main.app.dependency_overrides.clear()


def test_health_never_calls_a_model():
    response = client.get("/health")
    assert response.status_code == 200 and response.json() == {"status": "ok", "model": main.MODEL}


def test_a_valid_request_gets_the_contracts_shape(use):
    use(call("scheduling_threads"), text("Your Northbridge interview is Mon, Dec 7, 11:00–11:30 AM EST."))
    response = client.post("/chat", json=account_request("when is my interview?"))
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"reply", "sources", "tools_used", "grounded", "gemini_calls"}
    assert body["grounded"] is True and body["tools_used"] == ["scheduling_threads"]
    assert body["gemini_calls"] == 2  # pick the tool, then answer (the web app counts these for the demo)
    assert body["sources"][0] == {"kind": "thread", "id": "t-north", "thread_id": "t-north",
                                  "title": "Northbridge first-round interview",
                                  "detail": "With Jordan Lee · time agreed · Mon, Dec 7, 11:00–11:30 AM EST"}


def test_the_contract_example_request_is_valid(use):
    use(text("Let me check."))
    example = {"mode": "demo", "messages": [{"role": "user", "content": "when is my Northbridge interview?"}],
               "now": "2026-12-02T16:00:00-05:00",
               "user": {"name": "Priya Shah", "email": "priya.shah@example.com", "timezone": "America/New_York"},
               "mailbox": "user_01", "schedule": None, "emails": None}
    assert client.post("/chat", json=example).status_code == 200


def many(n):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": "hi"} for i in range(n)]


@pytest.mark.parametrize("change", [
    {"mode": "chat"},
    {"messages": []},
    {"messages": many(21) + [{"role": "user", "content": "hi"}]},
    {"messages": [{"role": "user", "content": ""}]},
    {"messages": [{"role": "user", "content": "x" * 2001}]},
    {"messages": [{"role": "system", "content": "hi"}]},
    {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]},  # last not user
    {"now": "2026-12-02T16:00:00"},              # no UTC offset
    {"now": "yesterday"},
    {"user": {"name": "P", "email": "p@example.com", "timezone": "Mars/Base"}},
    {"mailbox": "user_01"},                      # account mode takes no mailbox
    {"schedule": None},                          # account mode needs a schedule
    {"emails": [{"id": f"m{i}", "from": "a@example.com"} for i in range(51)]},
    {"schedule": {"events": [{"start": "2026-12-03T14:00:00", "end": "2026-12-03T15:00:00-05:00"}]}},
])
def test_invalid_account_requests_get_422_without_any_call(use, change):
    deps = use(text("never"))
    response = client.post("/chat", json=account_request() | change)
    assert response.status_code == 422
    assert deps.gemini.calls == []


@pytest.mark.parametrize("change", [
    {"mailbox": None},
    {"mailbox": "../user_02"},
    {"mailbox": "User 1"},
    {"schedule": {"events": []}},     # demo mode takes no schedule
    {"emails": []},                   # or emails
])
def test_invalid_demo_requests_get_422(use, change):
    deps = use(text("never"))
    assert client.post("/chat", json=demo_request() | change).status_code == 422
    assert deps.gemini.calls == []


def test_account_emails_may_be_null(use):
    use(text("Hello!"))
    assert client.post("/chat", json=account_request(emails=None)).status_code == 200


@pytest.mark.parametrize("error", [GeminiError("down", kind="unreachable"),
                                   GeminiError("busy", kind="rate_limited", code=429)])
def test_gemini_down_is_503(use, error):
    use(error)
    response = client.post("/chat", json=account_request())
    assert response.status_code == 503 and "chat model" in response.json()["detail"]
    # Only a rate limit says when to try again, so the web app can show "busy" instead of "down".
    assert ("retry-after" in response.headers) == (error.kind == "rate_limited")


def test_the_api_down_is_503_in_demo_mode(use):
    use(call("search_emails", query="interview"), api=FakeSearchApi(error=ApiUnavailable("down")))
    response = client.post("/chat", json=demo_request())
    assert response.status_code == 503 and "search api" in response.json()["detail"]


def test_a_bug_is_500_with_no_details(use):
    use(RuntimeError("secret text in the error"))
    response = client.post("/chat", json=account_request())
    assert response.status_code == 500 and response.json() == {"detail": "chat failed: internal error"}
